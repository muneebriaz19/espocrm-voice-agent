"""Gemini turn-taking tests: feed simulated Gemini Live messages into GeminiSession.

No network, browser or API key needed:  python tests/test_gemini_turns.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from google.genai import types  # noqa: E402
from test_turn_taking import FakeEspo, FakeUI  # noqa: E402

from voice_agent.config import Config  # noqa: E402
from voice_agent.gemini import GeminiSession  # noqa: E402
from voice_agent.trace import Tracer  # noqa: E402


class FakeLive:
    """Records what the session sends to Gemini."""

    def __init__(self):
        self.sent: list[tuple[str, dict]] = []

    async def send_tool_response(self, **kw):
        self.sent.append(("tool_response", kw))

    async def send_client_content(self, **kw):
        self.sent.append(("client_content", kw))

    async def send_realtime_input(self, **kw):
        self.sent.append(("realtime_input", kw))

    def responses(self) -> list[dict]:
        return [r.response for kind, kw in self.sent if kind == "tool_response" for r in kw["function_responses"]]

    def texts(self, kind: str) -> list[str]:
        out = []
        for k, kw in self.sent:
            if k == kind == "realtime_input" and kw.get("text"):
                out.append(kw["text"])
            elif k == kind == "client_content":
                out.append(kw["turns"].parts[0].text)
        return out


def make_session() -> tuple[GeminiSession, FakeLive, FakeEspo, FakeUI]:
    cfg = Config(openai_api_key="", provider="gemini", gemini_api_key="test")
    espo, ui = FakeEspo(), FakeUI()
    s = GeminiSession(cfg, espo, ui, Tracer(tempfile.mkdtemp()))  # type: ignore[arg-type]
    live = FakeLive()
    s.conn, s.call_id = live, "gemini-test"
    return s, live, espo, ui


def sc(**kw) -> types.LiveServerMessage:
    return types.LiveServerMessage(server_content=types.LiveServerContent(**kw))


async def agent_says(s: GeminiSession, text: str, calls: list[tuple[str, str, dict]], audio_s: float = 1.0) -> str:
    """One agent turn: speech (transcript and audio), then tool calls, then generation_complete."""
    await s._on_message(sc(output_transcription=types.Transcription(text=text)))
    pcm = b"\0" * int(48000 * audio_s)
    await s._on_message(sc(model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(
        data=pcm, mime_type="audio/pcm;rate=24000"))])))
    turn = s.turn
    if calls:
        await s._on_message(types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[
            types.FunctionCall(id=cid, name=name, args=args) for cid, name, args in calls])))
    await s._on_message(sc(generation_complete=True))
    assert turn
    return turn


async def user_speaks(s: GeminiSession, cancels: list[str], transcript: str):
    """What Gemini sends when it hears the user: activity start, cancellation, interruption."""
    await s._on_message(types.LiveServerMessage(voice_activity=types.VoiceActivity(voice_activity_type="ACTIVITY_START")))
    if cancels:
        await s._on_message(types.LiveServerMessage(tool_call_cancellation=types.LiveServerToolCallCancellation(ids=cancels)))
    await s._on_message(sc(interrupted=True))
    await s._on_message(sc(input_transcription=types.Transcription(text=transcript)))
    await s._on_message(types.LiveServerMessage(voice_activity=types.VoiceActivity(voice_activity_type="ACTIVITY_END")))


def test_click_waits_for_the_browser_to_finish_the_sentence():
    async def go():
        s, live, espo, ui = make_session()
        turn = await agent_says(s, "Contacts is in the left sidebar. I'll open it.", [("c1", "open_new_contact_form", {})])
        s.on_audio_event({"type": "output_audio_buffer.started", "response_id": turn})
        await asyncio.sleep(0.4)
        assert espo.calls == [], "must not click while the sentence is still playing"
        s.on_audio_event({"type": "output_audio_buffer.stopped", "response_id": turn})
        await s.tool_task
        assert espo.calls == ["open_new_contact_form"]
        assert live.responses() == [{"ok": True}]
        assert any(k == "audio" and d["id"] == turn for k, d in ui.msgs), "the voice goes to the page"
        assert ("audio_done", {"id": turn}) in ui.msgs
    asyncio.run(go())


def test_without_playback_events_the_audio_length_decides():
    async def go():
        s, live, espo, _ = make_session()
        await agent_says(s, "I'll open the form.", [("c1", "open_new_contact_form", {})], audio_s=0.3)
        await asyncio.sleep(0.3)
        assert espo.calls == [], "0.3 s of audio plus a margin hasn't passed yet"
        await asyncio.wait_for(s.tool_task, 3)
        assert espo.calls == ["open_new_contact_form"]
    asyncio.run(go())


def test_user_speaks_before_the_click():
    async def go():
        s, live, espo, ui = make_session()
        await agent_says(s, "Great, saving it now.", [("c1", "save_contact", {})])
        await user_speaks(s, ["c1"], "Wait, don't save yet.")
        await s.tool_task
        assert espo.calls == [], "Gemini cancelled the call: the save must not run"
        assert live.responses() == [], "a cancelled call gets no answer"
        assert ("audio_clear", {}) in ui.msgs, "the guide stops talking at once"
        notes = live.texts("client_content")
        assert notes and "did NOT run" in notes[-1], "the model must know the save didn't happen"
    asyncio.run(go())


def test_okay_over_a_pending_fill_lets_it_run():
    async def go():
        s, live, espo, _ = make_session()
        fill = {"fields": {"last_name": "Müller"}}
        turn = await agent_says(s, "I'll change it to Müller. Shall I save it?", [("c1", "fill_contact_form", fill)])
        s.on_audio_event({"type": "output_audio_buffer.started", "response_id": turn})
        await user_speaks(s, ["c1"], "Okay.")
        await s.tool_task
        assert espo.form.get("last_name") == "Müller", "a plain okay is agreement, not a change of mind"
        assert "ran anyway" in live.texts("client_content")[-1]
        # Gemini asks for the same fill again, then saves: the fill doesn't run twice.
        await agent_says(s, "", [("c2", "fill_contact_form", fill)])
        await s.tool_task
        assert espo.calls.count("fill:last_name") == 1
        assert live.responses()[-1].get("already_done") is True
    asyncio.run(go())


def test_held_action_runs_on_a_plain_yes():
    async def go():
        s, live, espo, _ = make_session()
        turn = await agent_says(s, "Would you like to save it now?", [("c1", "save_contact", {})])
        s.on_audio_event({"type": "output_audio_buffer.started", "response_id": turn})
        s.on_audio_event({"type": "output_audio_buffer.stopped", "response_id": turn})
        await asyncio.sleep(0.3)
        assert espo.calls == []
        await user_speaks(s, ["c1"], "Yes.")
        await s.tool_task
        assert espo.calls == ["save_contact"]
    asyncio.run(go())


def test_action_that_ran_before_the_cancellation_is_reported_as_a_note():
    async def go():
        s, live, espo, _ = make_session()
        await agent_says(s, "", [("c1", "save_contact", {})])  # no sentence: runs at once
        await s.tool_task
        assert espo.calls == ["save_contact"]
        # The save already happened; now say a slow tool was still running when the user spoke.
        live.sent.clear()
        espo.calls.clear()

        async def slow_open():
            await asyncio.sleep(0.3)
            espo.calls.append("open_new_contact_form")
            return {"ok": True, "screen": "new contact form"}
        espo.open_new_contact_form = slow_open
        await agent_says(s, "", [("c2", "open_new_contact_form", {})])
        await asyncio.sleep(0.05)
        await user_speaks(s, ["c2"], "What's an account?")
        await s.tool_task
        assert espo.calls == ["open_new_contact_form"], "it was already running"
        assert live.responses() == [], "the call was cancelled, so no function response"
        notes = live.texts("client_content")
        assert notes and "open_new_contact_form" in notes[-1] and "ran anyway" in notes[-1]
        assert live.sent[-1][1]["turn_complete"] is False, "a note must not start a reply"
    asyncio.run(go())


def test_typed_text_while_a_click_is_pending():
    async def go():
        s, live, espo, _ = make_session()
        turn = await agent_says(s, "I'll click Save now.", [("c1", "save_contact", {})])
        s.on_audio_event({"type": "output_audio_buffer.started", "response_id": turn})
        await asyncio.sleep(0.1)
        await s.send_text("wait, what is an account?")
        assert espo.calls == [], "typing interrupts like speech"
        assert live.responses()[0]["status"] == "not_executed", "Gemini still waits for this call's answer"
        kinds = [k for k, _ in live.sent]
        assert kinds.index("tool_response") < kinds.index("realtime_input"), "the answer lands before the text"
        assert live.texts("realtime_input") == ["[typed] wait, what is an account?"]
    asyncio.run(go())


def test_noise_that_cut_off_an_action_lets_the_agent_carry_on():
    async def go():
        s, live, espo, _ = make_session()
        turn = await agent_says(s, "I'll click Save now.", [("c1", "save_contact", {})])
        s.on_audio_event({"type": "output_audio_buffer.started", "response_id": turn})
        await user_speaks(s, ["c1"], "")  # Gemini heard a cough
        await s.tool_task
        assert espo.calls == []
        await s._noise_task
        assert live.texts("realtime_input") and "background noise" in live.texts("realtime_input")[-1]
    asyncio.run(go())


def test_noise_nudge_is_skipped_when_the_agent_already_answered():
    async def go():
        s, live, _, _ = make_session()
        turn = await agent_says(s, "I'll click Save now.", [("c1", "save_contact", {})])
        s.on_audio_event({"type": "output_audio_buffer.started", "response_id": turn})
        await user_speaks(s, ["c1"], "Hmm.")
        await agent_says(s, "Sorry, did you say something?", [])
        await s._noise_task
        assert not live.texts("realtime_input"), "the model moved on by itself"
    asyncio.run(go())


def test_interrupt_mid_fill_stops_typing_and_reports_what_was_set():
    async def go():
        s, live, espo, _ = make_session()
        fields = {"first_name": "Jon", "last_name": "Smith", "email": "jon@acme.com"}
        await agent_says(s, "", [("c1", "fill_contact_form", {"fields": fields})])
        await asyncio.sleep(0.06)  # a few letters typed
        await user_speaks(s, ["c1"], "No wait, the last name is Smyth.")
        await s.tool_task
        assert live.responses() == []
        note = live.texts("client_content")[-1]
        assert "fill_contact_form" in note and "not_applied_user_interrupted" in note, note
        assert all(espo.form.get(k, "") in ("", v) for k, v in fields.items()), "no half-typed field is left"
    asyncio.run(go())


def test_action_announced_with_a_question_waits_for_the_answer():
    async def go():
        s, live, espo, _ = make_session()
        turn = await agent_says(s, "I've filled it in. Would you like to save it now?", [("c1", "save_contact", {})])
        s.on_audio_event({"type": "output_audio_buffer.started", "response_id": turn})
        s.on_audio_event({"type": "output_audio_buffer.stopped", "response_id": turn})
        await asyncio.sleep(0.5)
        assert espo.calls == [], "no save without the user's yes"
        assert live.responses() == [], "the call stays unanswered, so the model doesn't talk on"
        assert not s.busy, "waiting for the user counts as idle"
        await user_speaks(s, ["c1"], "Yes, save it.")
        await s.tool_task
        assert espo.calls == [] and live.responses() == [], "Gemini cancelled it; the model calls it again"
    asyncio.run(go())


def test_interrupted_reply_is_marked_cut_off():
    async def go():
        s, _, _, ui = make_session()
        await s._on_message(sc(output_transcription=types.Transcription(text="Contacts is in the")))
        turn = s.turn
        await s._on_message(sc(interrupted=True))
        assert ("line", {"id": f"agent-{turn}", "who": "agent", "cut": True}) in ui.msgs
        assert s.turn is None
    asyncio.run(go())


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("PASS", name)
