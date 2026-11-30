"""Turn-taking tests: feed simulated Realtime events into VoiceSession and check what it sends back.

No network, browser or API key needed:  python -m pytest tests  (or run this file directly).
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from voice_agent.config import Config  # noqa: E402
from voice_agent.realtime import VoiceSession, classify_utterance  # noqa: E402
from voice_agent.trace import Tracer  # noqa: E402


class FakeConn:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, ev: dict) -> None:
        self.sent.append(ev)

    def types(self) -> list[str]:
        return [e["type"] for e in self.sent]

    def outputs(self) -> list[dict]:
        return [json.loads(e["item"]["output"]) for e in self.sent
                if e["type"] == "conversation.item.create" and e["item"]["type"] == "function_call_output"]


class FakeUI:
    def __init__(self):
        self.msgs: list[tuple] = []

    def post(self, kind, **d):
        self.msgs.append((kind, d))

    def status(self, *a):
        self.msgs.append(("status", a))

    def clear_point(self):
        pass


async def _check(should_abort) -> bool:
    r = should_abort()
    return bool(await r) if asyncio.iscoroutine(r) else bool(r)


class FakeEspo:
    def __init__(self):
        self.calls: list[str] = []
        self.form: dict[str, str] = {}  # what each field shows, keystroke by keystroke

    async def preview(self, name, args):
        pass

    async def open_new_contact_form(self):
        self.calls.append("open_new_contact_form")
        return {"ok": True}

    async def save_contact(self, dup=False):
        self.calls.append("save_contact")
        return {"ok": True, "status": "saved"}

    async def fill_contact_form(self, fields, should_abort):
        """Same contract as espo.fill_contact_form: check before each field and each keystroke;
        an interrupted field gets its old value back."""
        applied, skipped = {}, []
        for k, v in fields.items():
            if await _check(should_abort):
                skipped.append(k)
                continue
            self.calls.append(f"fill:{k}")
            before = self.form.get(k, "")
            for i in range(len(v)):
                if await _check(should_abort):
                    self.form[k] = before
                    skipped.append(k)
                    break
                self.form[k] = v[:i + 1]
                await asyncio.sleep(0.01)
            else:
                applied[k] = v
        out = {"ok": not skipped, "set_on_screen": applied}
        if skipped:
            out["not_applied_user_interrupted"] = skipped
        return out


def make_session() -> tuple[VoiceSession, FakeConn, FakeEspo]:
    cfg = Config(openai_api_key="test")
    espo = FakeEspo()
    s = VoiceSession(cfg, espo, FakeUI(), Tracer(tempfile.mkdtemp()))  # type: ignore[arg-type]
    conn = FakeConn()
    s.conn, s.call_id = conn, "rtc_test"
    return s, conn, espo


def call(name: str, args: dict | None = None, cid: str = "c1") -> dict:
    return {"type": "function_call", "name": name, "call_id": cid, "arguments": json.dumps(args or {})}


async def agent_says(s: VoiceSession, rid: str, text: str, calls: list[dict], status: str = "completed"):
    await s._on_event({"type": "response.created", "response": {"id": rid}})
    await s._on_event({"type": "response.output_audio_transcript.delta", "response_id": rid,
                       "item_id": "i_" + rid, "delta": text})
    await s._on_event({"type": "output_audio_buffer.started", "response_id": rid})
    await s._on_event({"type": "response.done", "response": {"id": rid, "status": status, "output": calls}})


def test_action_waits_for_sentence_then_continues():
    async def go():
        s, conn, espo = make_session()
        await agent_says(s, "r1", "Contacts is in the left sidebar, I'll open it.", [call("open_new_contact_form")])
        await asyncio.sleep(0.3)
        assert espo.calls == [], "must not click while the sentence is still playing"
        await s._on_event({"type": "output_audio_buffer.stopped", "response_id": "r1"})
        await s.tool_task
        assert espo.calls == ["open_new_contact_form"]
        assert conn.outputs()[0]["ok"] is True
        assert conn.types()[-1] == "response.create", "agent continues after a successful step"
    asyncio.run(go())


async def user_says(s: VoiceSession, item: str, transcript: str, *, pause: float = 0.0):
    """Speech start (the server cuts the agent's audio), then the transcript after `pause`."""
    await s._on_event({"type": "input_audio_buffer.speech_started", "item_id": item})
    for rid in list(s._audio_started - s._audio_finished):
        await s._on_event({"type": "output_audio_buffer.cleared", "response_id": rid})
    await asyncio.sleep(pause)
    await s._on_event({"type": "input_audio_buffer.speech_stopped", "item_id": item})
    await s._on_event({"type": "input_audio_buffer.committed", "item_id": item})
    await s._on_event({"type": "conversation.item.input_audio_transcription.completed",
                       "item_id": item, "transcript": transcript})


def test_user_speaks_before_save_runs():
    async def go():
        s, conn, espo = make_session()
        await agent_says(s, "r2", "Great, saving it now.", [call("save_contact")])
        await asyncio.sleep(0.1)
        await s._on_event({"type": "input_audio_buffer.speech_started", "item_id": "u1"})
        await s._on_event({"type": "output_audio_buffer.cleared", "response_id": "r2"})
        await asyncio.sleep(0.3)
        assert "save_contact" not in espo.calls, "while the user is talking, the save is held"
        assert not conn.outputs(), "held, not cancelled yet: we don't know what they're saying"
        await s._on_event({"type": "input_audio_buffer.speech_stopped", "item_id": "u1"})
        await s._on_event({"type": "input_audio_buffer.committed", "item_id": "u1"})
        await s._on_event({"type": "conversation.item.input_audio_transcription.completed",
                           "item_id": "u1", "transcript": "Wait, don't save yet."})
        await s.tool_task
        assert "save_contact" not in espo.calls, "save must not run after the user interrupted"
        assert conn.outputs()[0]["status"] == "not_executed"
        await s._respond_task
        assert conn.types()[-1] == "response.create"
    asyncio.run(go())


def test_noise_does_not_cancel_the_pending_action():
    async def go():
        s, conn, espo = make_session()
        await agent_says(s, "r6", "I'll click Save now.", [call("save_contact")])
        await asyncio.sleep(0.1)
        await user_says(s, "u6", "Şimdi.")
        await s.tool_task
        assert espo.calls == ["save_contact"], "noise must not cancel the action"
        assert {"type": "conversation.item.delete", "item_id": "u6"}.items() <= next(
            e for e in conn.sent if e["type"] == "conversation.item.delete").items()
        assert conn.types()[-1] == "response.create", "the agent reports the result as usual"
    asyncio.run(go())


def test_empty_transcript_is_ignored_while_idle():
    async def go():
        s, conn, _ = make_session()
        await user_says(s, "u7", "")
        await asyncio.sleep(0.05)
        assert "response.create" not in conn.types(), "no answer to silence or a cough"
        assert s.epoch == 0
    asyncio.run(go())


def test_agreement_lets_the_pending_action_go_ahead():
    async def go():
        s, conn, espo = make_session()
        await agent_says(s, "r8", "I'll type the phone number now.", [call("open_new_contact_form")])
        await asyncio.sleep(0.1)
        await user_says(s, "u8", "Okay, that's good.")
        await s.tool_task
        assert espo.calls == ["open_new_contact_form"], "'okay' is agreement, not an interruption"
        assert conn.outputs()[0]["ok"] is True
    asyncio.run(go())


def test_classify_utterance():
    busy = dict(busy=True, action_pending=True)
    assert classify_utterance("", **busy) == "noise"
    assert classify_utterance("Hmm.", **busy) == "noise"
    assert classify_utterance("Şimdi.", **busy) == "noise"
    assert classify_utterance("Müller.", **busy) == "noise", "unknown short foreign word while busy"
    assert classify_utterance("Müller.", **busy, names=frozenset({"muller"})) == "turn", \
        "a special-letter correction of a name in the form is a real turn"
    assert classify_utterance("Okay, go ahead.", **busy) == "ack"
    assert classify_utterance("Stop.", **busy) == "turn"
    assert classify_utterance("No, the last name is Smyth.", **busy) == "turn"
    assert classify_utterance("Is that right?", **busy) == "turn"
    assert classify_utterance(None, **busy) == "turn", "failed transcription: assume the user meant it"
    assert classify_utterance("Yes.", busy=False, action_pending=False) == "turn", "answering a question"
    assert classify_utterance("José", busy=False, action_pending=False) == "turn", "a name given as an answer"


def test_cancelled_response_reports_calls_as_not_executed():
    async def go():
        s, conn, espo = make_session()
        await agent_says(s, "r3", "I'll fill", [call("fill_contact_form", {"fields": {"first_name": "A"}})],
                         status="cancelled")
        await s.tool_task
        assert espo.calls == []
        assert conn.outputs()[0]["status"] == "not_executed"
    asyncio.run(go())


def test_interrupt_mid_fill_reports_partial_result():
    async def go():
        s, conn, espo = make_session()
        fields = {"first_name": "Jon", "last_name": "Smith", "email": "jon@acme.com", "phone": "555"}
        await agent_says(s, "r4", "", [call("fill_contact_form", {"fields": fields, "phone_confirmed_by_user": True})])
        await asyncio.sleep(0.08)  # one or two fields typed
        await user_says(s, "u2", "No wait, the last name is Smyth.", pause=0.2)  # typing pauses meanwhile
        await s.tool_task
        out = conn.outputs()[0]
        assert out["not_applied_user_interrupted"], out
        assert out["user_interrupted_during_this_step"] is True
        assert set(out["set_on_screen"]) | set(out["not_applied_user_interrupted"]) == set(fields)
        await s._respond_task
        assert conn.types().count("response.create") == 1, "one answer, to the user's correction"
    asyncio.run(go())


def test_typed_message_interrupts_speech():
    async def go():
        s, conn, _ = make_session()
        await s._on_event({"type": "response.created", "response": {"id": "r5"}})
        await s._on_event({"type": "output_audio_buffer.started", "response_id": "r5"})
        res = await s.send_text("wait, what is an account?")
        assert res == {"ok": True}
        t = conn.types()
        assert t[:2] == ["response.cancel", "output_audio_buffer.clear"]
        assert t[2] == "conversation.item.create"
        await s._on_event({"type": "response.done", "response": {"id": "r5", "status": "cancelled", "output": []}})
        await s._respond_task
        assert conn.types()[-1] == "response.create"
    asyncio.run(go())


def test_typing_holds_until_the_users_turn_is_decided():
    """Trace 155942: the fill kept typing "Muller" while the user was saying "The last name is Müller"."""
    async def go():
        s, conn, espo = make_session()
        await agent_says(s, "r10", "", [call("fill_contact_form", {"fields": {"last_name": "Muller"}})])
        await asyncio.sleep(0.025)  # a few letters typed
        await s._on_event({"type": "input_audio_buffer.speech_started", "item_id": "u10"})
        await asyncio.sleep(0.03)
        held = espo.form.get("last_name", "")
        await asyncio.sleep(0.4)  # the user is still talking
        assert espo.form.get("last_name", "") == held and len(held) < len("Muller"), "typing holds mid-field"
        assert not conn.outputs() and not s.tool_task.done(), "nothing runs or finishes while held"
        await s._on_event({"type": "input_audio_buffer.speech_stopped", "item_id": "u10"})
        await s._on_event({"type": "input_audio_buffer.committed", "item_id": "u10"})
        await s._on_event({"type": "conversation.item.input_audio_transcription.completed",
                           "item_id": "u10", "transcript": "The last name is Müller."})
        await s.tool_task
        out = conn.outputs()[0]
        assert out["not_applied_user_interrupted"] == ["last_name"] and not out["set_on_screen"], out
        assert espo.form["last_name"] == "", "the half-typed field gets its old value back"
        await s._respond_task
        notes = [e["item"]["content"][0]["text"] for e in conn.sent
                 if e["type"] == "conversation.item.create" and e["item"].get("role") == "system"]
        assert notes and "Müller" in notes[-1], "the model gets the transcript's spelling"
        assert conn.types()[-1] == "response.create", "then the model answers the user's turn"
    asyncio.run(go())


def test_typed_values_are_used_as_typed():
    async def go():
        s, conn, espo = make_session()
        await s.send_text("Jane Doe, phone 020 7946 0958")
        msg = next(e for e in conn.sent if e["type"] == "conversation.item.create")
        assert msg["item"]["content"][0]["text"] == "[typed] Jane Doe, phone 020 7946 0958", "model sees it was typed"
        await s._respond_task
        await agent_says(s, "r9", "", [call("fill_contact_form", {"fields": {"phone": "020 7946 0958"}})])
        await s.tool_task
        assert espo.calls == ["fill:phone"], "a typed phone number is filled without a spoken read-back"
    asyncio.run(go())


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("PASS", name)
