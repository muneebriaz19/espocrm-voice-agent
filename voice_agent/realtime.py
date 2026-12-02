"""Voice session: OpenAI Realtime over WebRTC for audio, plus a server-side sideband WebSocket.

Audio never passes through Python. The browser sends microphone audio to OpenAI and plays the
reply directly over WebRTC, which gives it the browser's echo cancellation. Python creates the
call with the API key, then joins the same call over a WebSocket (the "sideband") to receive
events and run tools. The key never reaches the page, and all agent logic, timing and
interruption handling lives in this file.

Turn-taking rules:
- Every real user turn (typed text, or speech once its transcript is in) bumps `epoch`.
- The model's screen actions run only after the sentence before them has finished playing, so
  speech and screen stay in step. If the user interrupts first, the action is skipped and
  reported as not_executed. The model can't then claim it happened.
- Hold, then decide: when the user starts talking, the agent's audio stops at once (server-side
  barge-in), but screen actions are only *held*. When the transcript arrives it is classified:
  noise (empty, filler sounds, a short non-English fragment that isn't a name in the form) is
  dropped and the actions go on. Typing pauses between keystrokes while the words are pending;
  agreement ("okay", "go ahead") while an action is pending lets it go on; anything else is a
  real interruption and cancels them. A cut-off sentence is cheap; a lost or doubled action isn't.
- Responses are created by us (VAD `create_response` is off). That way a response to the user's
  words only starts after the results of interrupted actions are in the conversation.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import time
import unicodedata
from typing import Any

from openai import AsyncOpenAI

from . import tools
from .config import Config
from .espo import Espo
from .overlay import Overlay
from .prompt import GREETING, INSTRUCTIONS, TOOLS
from .trace import Tracer

NOT_EXECUTED = {
    "ok": False,
    "status": "not_executed",
    "reason": "The user started talking before this action ran, so it was NOT performed. "
              "Nothing on screen changed for this step.",
}
BENIGN_ERRORS = {"response_cancel_not_active", "conversation_already_has_active_response"}
DELETE_EVENT_PREFIX = "va_del_"  # our deletes of noise items; an error for one of them is harmless

_FILLERS = {"uh", "um", "umm", "uhm", "er", "erm", "ah", "eh", "hm", "hmm", "mm", "mmm", "mhm",
            "huh", "oh", "ooh", "shh"}
_ACK_LEAD = {"ok", "okay", "yes", "yeah", "yep", "yup", "sure", "alright", "right", "oh", "so", "well"}
_ACK_PHRASES = {
    "ok", "okay", "yes", "yeah", "yep", "yup", "sure", "right", "alright", "all right", "fine", "good",
    "great", "perfect", "cool", "nice", "correct", "exactly", "go ahead", "go on", "do it", "please do",
    "yes please", "please", "sounds good", "looks good", "that's good", "that's fine", "that's right",
    "that's correct", "uh huh", "mhm", "mm hmm", "continue", "proceed", "thanks", "thank you",
}


def _is_agreement(text: str) -> bool:
    parts = [p for p in re.split(r"[,.!;]+", text.lower().replace("’", "'")) if p.strip()]
    for p in parts:
        words = re.sub(r"[^a-z' ]", " ", p).split()
        while len(words) > 1 and words[0] in _ACK_LEAD:  # "okay go ahead" -> "go ahead"
            words.pop(0)
        if " ".join(words) not in _ACK_PHRASES:
            return False
    return bool(parts)


def fold(word: str) -> str:
    """Compare-only form of a word: lower case, accents removed ("Müller" -> "muller")."""
    return "".join(c for c in unicodedata.normalize("NFKD", word.casefold()) if not unicodedata.combining(c))


def classify_utterance(text: str | None, *, busy: bool, action_pending: bool,
                       names: frozenset[str] = frozenset()) -> str:
    """What a finished user utterance was: "noise", "ack" (agreement) or "turn" (a real turn).

    text is None when transcription failed or timed out; then assume the user meant it.
    busy: the agent was speaking or acting when the user started, so this would interrupt it.
    names: folded words of values in the form, so "Müller" correcting "Muller" is never noise.
    """
    if text is None:
        return "turn"
    words = re.findall(r"[^\W\d_]+|\d+", text.lower())
    if not words or all(w in _FILLERS for w in words):
        return "noise"
    if (busy and len(words) <= 2 and any(not w.isascii() for w in words)
            and not any(fold(w) in names for w in words)):
        return "noise"  # e.g. "Şimdi." from background talk; the conversation is in English
    if action_pending and "?" not in text and _is_agreement(text):
        return "ack"
    return "turn"


class VoiceSession:
    def __init__(self, cfg: Config, espo: Espo, ui: Overlay, tracer: Tracer):
        self.cfg = cfg
        self.espo = espo
        self.ui = ui
        self.tr = tracer
        self.client = AsyncOpenAI(api_key=cfg.openai_api_key or None)
        self._steps = itertools.count(1)
        self._send_lock = asyncio.Lock()
        self._reset()

    def _reset(self) -> None:
        self.call_id: str | None = None
        self.conn: Any = None
        self._sideband_task: asyncio.Task | None = None
        self._rtc_connected = False
        self._greeted = False
        self.epoch = 0
        self.active_response: str | None = None
        self._response_idle = asyncio.Event()
        self._response_idle.set()
        # Playback state per response. It can arrive from the sideband and from the browser's
        # data channel, in any order, so "playing" is derived from both sets.
        self._audio_started: set[str] = set()
        self._audio_finished: set[str] = set()
        self._resp_first_audio: dict[str, float] = {}
        self._resp_text: dict[str, str] = {}
        self._resp_items: dict[str, set[str]] = {}
        self.tool_task: asyncio.Task | None = None
        self._respond_task: asyncio.Task | None = None
        self._tools_active = False  # a screen action is queued, held or running
        # Speech whose transcript isn't in yet: item_id -> what the agent was doing when it began.
        self._undecided: dict[str, str | None] = {}
        self._transcript_timers: dict[str, asyncio.Task] = {}
        self._typed: list[str] = []  # typed messages: exact text, so their values need no read-back
        self._names: set[str] = set()  # folded words of values the agent filled in this call
        self.user_speaking = False
        self.acting = False
        self._last_status: tuple[str, str] | None = None

    @property
    def audio_playing(self) -> bool:
        return bool(self._audio_started - self._audio_finished)

    @property
    def busy(self) -> bool:
        """Someone is talking or the agent is working, so the call isn't idle."""
        return self.user_speaking or self._agent_doing() is not None

    # ---------------------------------------------------------------- lifecycle

    def _session_config(self) -> dict:
        if self.cfg.vad == "server":
            vad: dict[str, Any] = {"type": "server_vad", "threshold": 0.6, "prefix_padding_ms": 300,
                                   "silence_duration_ms": 650}
        else:
            # Low eagerness waits longer before deciding the user has finished, so one sentence
            # with a pause in it isn't split into two turns.
            vad = {"type": "semantic_vad", "eagerness": "low"}
        vad.update(create_response=False, interrupt_response=True)
        cfg: dict[str, Any] = {
            "type": "realtime",
            "model": self.cfg.model,
            "instructions": INSTRUCTIONS,
            "output_modalities": ["audio"],
            "audio": {
                "input": {
                    "noise_reduction": {"type": "near_field"},
                    "transcription": {"model": self.cfg.transcribe_model, "language": "en"},
                    "turn_detection": vad,
                },
                "output": {"voice": self.cfg.voice},
            },
            "tools": TOOLS,
            "tool_choice": "auto",
        }
        if self.cfg.is_reasoning_model:
            cfg["reasoning"] = {"effort": self.cfg.reasoning_effort}
            cfg["parallel_tool_calls"] = False
        return cfg

    async def start(self, offer_sdp: str) -> str:
        """Create the WebRTC call from the browser's SDP offer; return the SDP answer."""
        if self.call_id:
            await self.stop("restarted")
        self._reset()
        raw = await self.client.realtime.calls.with_raw_response.create(
            sdp=offer_sdp, session=self._session_config()  # type: ignore[arg-type]
        )
        answer = raw.text
        location = raw.headers.get("location") or ""
        self.call_id = location.rstrip("/").split("/")[-1] or None
        if not self.call_id:
            raise RuntimeError("OpenAI did not return a call id (no Location header).")
        self.tr.say("CALL", f"started {self.call_id} model={self.cfg.model} voice={self.cfg.voice}")
        self.tr.log("session_config", config=self._session_config())
        self._sideband_task = asyncio.create_task(self._sideband(self.call_id))
        return answer

    async def stop(self, reason: str) -> None:
        if not self.call_id:
            return
        call_id = self.call_id
        for t in (self._sideband_task, self.tool_task, self._respond_task, *self._transcript_timers.values()):
            if t and not t.done():
                t.cancel()
        try:
            await self.client.realtime.calls.hangup(call_id)
        except Exception:
            pass
        self.tr.say("CALL", f"ended ({reason})")
        self._reset()
        self.ui.post("call_ended", text="" if reason in ("user ended", "window closed") else f"Call ended: {reason}")

    async def on_rtc_state(self, state: str) -> None:
        self.tr.log("rtc_state", state=state)
        if state == "connected":
            self._rtc_connected = True
            await self._maybe_greet()

    async def _sideband(self, call_id: str) -> None:
        mine = None
        try:
            async with self.client.realtime.connect(call_id=call_id) as conn:
                conn.parse_event = json.loads  # raw dicts: we only read a few fields per event
                self.conn = mine = conn
                self.tr.say("CALL", "sideband connected")
                await self._maybe_greet()
                async for ev in conn:
                    try:
                        await self._on_event(ev)
                    except Exception as e:
                        self.tr.say("ERROR", f"while handling {ev.get('type')}: {e!r}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.tr.say("ERROR", f"sideband connection: {e!r}")
            # The details stay in the trace; provider messages are not meant for visitors.
            self.ui.post("error", text="Lost the connection to the voice service. Press End, then Start to try again.")
        finally:
            if self.conn is mine:  # don't clear a newer call's connection
                self.conn = None

    async def _maybe_greet(self) -> None:
        if self._greeted or not self.conn or not self._rtc_connected:
            return
        self._greeted = True
        await self._send({"type": "conversation.item.create", "item": {
            "type": "message", "role": "system", "content": [{"type": "input_text", "text": GREETING}]}})
        await self._send({"type": "response.create"})

    async def _send(self, event: dict) -> None:
        if not self.conn:
            return
        async with self._send_lock:
            await self.conn.send(event)

    # ---------------------------------------------------------------- user input

    def _agent_doing(self) -> str | None:
        if self.audio_playing:
            return "speaking"
        if self._tools_active:
            return "acting"
        return "thinking" if self.active_response else None

    def _user_turn_started(self, source: str, doing: str | None = None) -> None:
        doing = doing or self._agent_doing()
        self.epoch += 1  # cancels screen actions that haven't run yet
        if doing:
            self.tr.say("INTERRUPT", f"user {source} while agent was {doing}")
            self.tr.log("interrupt", source=source, agent_was=doing)

    async def _decide(self, item: str, text: str | None) -> None:
        """The user's words are in (or never came): was it noise, agreement, or a real turn?"""
        if item not in self._undecided:
            return
        doing = self._undecided.pop(item)
        timer = self._transcript_timers.pop(item, None)
        if timer and timer is not asyncio.current_task():
            timer.cancel()
        kind = classify_utterance(text, busy=doing is not None, action_pending=self._tools_active,
                                  names=frozenset(self._names))
        self.tr.log("user_turn", item=item, text=text, decided=kind, agent_was=doing)
        if kind == "noise":
            self.tr.say("IGNORED", f"{text!r}: noise, not a user turn")
            self.ui.post("line", id=item, who="user", text="(noise ignored)", pending=True)
            await self._send({"type": "conversation.item.delete", "item_id": item,
                              "event_id": f"{DELETE_EVENT_PREFIX}{item}"[:32]})
            if doing and not self._tools_active and not self._undecided:
                self._schedule_response()  # the noise cut the agent off mid-sentence: let it go on
        elif kind == "ack":
            self.tr.say("ACK", f"{text!r}: agreement, the pending action goes ahead")
        else:
            self._user_turn_started("speech", doing)
            if text and ("@" in text or any(c.isalpha() and not c.isascii() for c in text)):  # email; ü, é, ß
                await self._send_spelling_hint(text)
            self._schedule_response()
        self._refresh_status()

    async def _send_spelling_hint(self, text: str) -> None:
        """The model hears sound, not spelling: spoken "Müller" and "Muller" sound alike to it, and an
        email is easy to get wrong. The transcription model writes letters, so when it wrote special
        ones or an email address, pass them on as a hint."""
        self.tr.say("HINT", f"spelling from the transcript: {text}")
        await self._send({"type": "conversation.item.create", "item": {
            "type": "message", "role": "system", "content": [{"type": "input_text", "text":
                f'Speech-to-text of the user\'s last message: "{text}". If it gives a name or an email, use '
                "that spelling and keep special letters exactly (Müller is not Muller). If a field already has "
                "a different spelling, treat this as a correction. Spell back names with special letters, "
                "naming each mark."}]}})

    async def _transcript_timeout(self, item: str) -> None:
        await asyncio.sleep(5)
        self.tr.say("WARN", "no transcript after 5 s; treating the speech as a real turn")
        await self._decide(item, None)

    async def _wait_for_floor(self, limit: float = 30.0) -> None:
        """Hold while the user is talking or their words aren't transcribed yet."""
        end = time.monotonic() + limit
        while self._undecided and time.monotonic() < end:
            await asyncio.sleep(0.05)
        for item in list(self._undecided):  # stuck: count it as a real turn rather than wait forever
            await self._decide(item, None)

    async def send_text(self, text: str) -> dict:
        text = text.strip()
        if not text:
            return {"ok": True}
        if not self.conn:
            return {"error": "Press Start first. Typed messages go through the same live session."}
        self._user_turn_started("text")
        if self.active_response:
            await self._send({"type": "response.cancel"})
        if self.audio_playing:
            await self._send({"type": "output_audio_buffer.clear"})
        self.ui.post("line", id=f"typed-{time.monotonic_ns()}", who="user", text=text)
        self.tr.say("USER", f"(typed) {text}")
        self._typed.append(text)
        await self._await_tools_flushed()  # tool results land before the user's message
        # The marker tells the model this is exact text, not a transcript (see "Typed messages" in the prompt).
        await self._send({"type": "conversation.item.create", "item": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": f"[typed] {text}"}]}})
        self._schedule_response()
        return {"ok": True}

    def _schedule_response(self) -> None:
        if self._respond_task and not self._respond_task.done():
            self._respond_task.cancel()
        self._respond_task = asyncio.create_task(self._respond_when_ready(self.epoch))

    async def _respond_when_ready(self, epoch: int) -> None:
        await self._await_tools_flushed()
        await self._wait_for_floor()  # the user may have said more; don't answer half of it
        if self.active_response:
            try:
                await asyncio.wait_for(self._response_idle.wait(), 4)
            except asyncio.TimeoutError:
                pass
        if epoch != self.epoch:
            return  # newer user input will trigger its own response
        await self._send({"type": "response.create"})

    async def _await_tools_flushed(self) -> None:
        t = self.tool_task
        if t and not t.done():
            try:
                await asyncio.wait_for(asyncio.shield(t), 12)
            except Exception:
                pass

    # ---------------------------------------------------------------- events

    async def _on_event(self, ev: dict) -> None:
        t = ev.get("type", "")
        if not t.endswith(".delta"):
            self.tr.log("event", type=t, **{k: ev[k] for k in ("item_id", "response_id") if k in ev})

        if t == "error":
            err = ev.get("error") or {}
            if err.get("code") in BENIGN_ERRORS or str(err.get("event_id") or "").startswith(DELETE_EVENT_PREFIX):
                return
            self.tr.say("ERROR", f"{err.get('code')}: {err.get('message')}")
            self.ui.post("error", text="The voice service had a problem. If the guide stops responding, "
                                       "press End, then Start.")

        elif t == "input_audio_buffer.speech_started":
            # Hold, don't cancel: the server already stopped the agent's audio, but whether this
            # is a real interruption is decided when the transcript arrives (see _decide).
            item = ev.get("item_id") or f"speech-{time.monotonic_ns()}"
            self.user_speaking = True
            doing = self._agent_doing()
            self._undecided[item] = doing
            if doing:
                self.tr.say("HOLD", f"user started speaking while agent was {doing}; holding screen actions")
            self.ui.post("line", id=item, who="user", text="…", pending=True)
        elif t == "input_audio_buffer.speech_stopped":
            self.user_speaking = False
        elif t == "input_audio_buffer.committed":
            item = ev.get("item_id", "")
            if item in self._undecided and item not in self._transcript_timers:
                self._transcript_timers[item] = asyncio.create_task(self._transcript_timeout(item))
        elif t == "conversation.item.input_audio_transcription.delta":
            self.ui.post("line", id=ev["item_id"], who="user", text=ev.get("delta", ""), append=True)
        elif t == "conversation.item.input_audio_transcription.completed":
            text = (ev.get("transcript") or "").strip()
            self.ui.post("line", id=ev["item_id"], who="user", text=text or "(unclear)")
            self.tr.say("USER", text or "(empty transcript)")
            await self._decide(ev["item_id"], text)
        elif t == "conversation.item.input_audio_transcription.failed":
            self.ui.post("line", id=ev["item_id"], who="user", text="(couldn't transcribe)")
            await self._decide(ev["item_id"], None)

        elif t == "response.created":
            self.active_response = ev["response"]["id"]
            self._response_idle.clear()
        elif t == "response.output_audio_transcript.delta":
            rid, item = ev.get("response_id", ""), ev.get("item_id", "")
            self._resp_first_audio.setdefault(rid, time.monotonic())
            self._resp_text[rid] = self._resp_text.get(rid, "") + ev.get("delta", "")
            self._resp_items.setdefault(rid, set()).add(item)
            self.ui.post("line", id=item, who="agent", text=ev.get("delta", ""), append=True)
        elif t.startswith("output_audio_buffer."):
            self.on_audio_event(ev)
            return
        elif t == "response.done":
            self._on_response_done(ev.get("response") or {})

        self._refresh_status()

    def on_audio_event(self, ev: dict) -> None:
        """Playback events, from the sideband or forwarded by the browser. Safe to receive twice."""
        t, rid = ev.get("type", ""), ev.get("response_id", "")
        if t == "output_audio_buffer.started":
            self._audio_started.add(rid)
        elif t in ("output_audio_buffer.stopped", "output_audio_buffer.cleared"):
            self._audio_finished.add(rid)
        self._refresh_status()

    def _on_response_done(self, resp: dict) -> None:
        rid, status = resp.get("id", ""), resp.get("status")
        if self.active_response == rid:
            self.active_response = None
        self._response_idle.set()
        spoken = self._resp_text.pop(rid, "").strip()
        calls = [o for o in resp.get("output") or [] if o.get("type") == "function_call"]
        if spoken:
            self.tr.say("AGENT", spoken + (" [cut off]" if status == "cancelled" else ""))
        if status == "cancelled":
            for item in self._resp_items.get(rid, ()):
                self.ui.post("line", id=item, who="agent", cut=True)
        elif status in ("failed", "incomplete"):
            self.tr.say("ERROR", f"response {status}: {json.dumps(resp.get('status_details'))}")
        self.tr.log("response", id=rid, status=status, spoken=spoken, usage=resp.get("usage"),
                    calls=[{"name": c.get("name"), "arguments": c.get("arguments")} for c in calls])
        if not calls:
            return
        if status != "completed":
            # The model chose actions but was interrupted before we ran any of them.
            for c in calls:
                self.tr.say("CANCELLED", f"{c.get('name')} (interrupted before it ran)")
            self.tool_task = asyncio.create_task(self._send_outputs([(c, dict(NOT_EXECUTED)) for c in calls]))
            return
        self.tool_task = asyncio.create_task(self._run_tools(rid, calls, self.epoch, spoken))

    # ---------------------------------------------------------------- tools

    async def _run_tools(self, rid: str, calls: list[dict], epoch: int, spoken: str) -> None:
        self._tools_active = True
        try:
            await self._run_tools_inner(rid, calls, epoch, spoken)
        finally:
            self._tools_active = False

    async def _run_tools_inner(self, rid: str, calls: list[dict], epoch: int, spoken: str) -> None:
        results: list[tuple[dict, dict]] = []
        interrupted = False

        async def aborted() -> bool:  # checked between form fields: pause while the user talks
            await self._wait_for_floor()
            return self.epoch != epoch

        for c in calls:
            name = c.get("name", "")
            step = next(self._steps)
            try:
                args = json.loads(c.get("arguments") or "{}")
            except json.JSONDecodeError:
                results.append((c, {"ok": False, "error": "Tool arguments were not valid JSON."}))
                continue
            lbl = tools.label(name, args)
            if name == "fill_contact_form" and isinstance(args.get("fields"), dict):
                self._names.update(fold(w) for v in args["fields"].values()
                                   for w in re.findall(r"[^\W\d_]+", str(v)))
            if self.epoch != epoch:
                interrupted = True
                results.append((c, dict(NOT_EXECUTED)))
                self.ui.post("step", id=step, label=lbl, state="cancelled", detail="you interrupted")
                continue
            rejected = tools.validate(name, args, self._typed)  # before pointing at anything
            if rejected:
                results.append((c, rejected))
                self.ui.post("step", id=step, label=lbl, state="failed", detail="not typed: needs a real value")
                self.tr.say("REJECTED", f"{name} {json.dumps(args, ensure_ascii=False)}: "
                                        f"{json.dumps(rejected['invalid_fields'], ensure_ascii=False)}")
                self.tr.log("tool", name=name, args=args, result=rejected, ms=0)
                continue
            self.ui.post("step", id=step, label=lbl, state="running")
            if name not in tools.IMMEDIATE:
                await self.espo.preview(name, args)  # point at the target while the sentence plays
                await self._wait_for_speech_end(rid, epoch, spoken)
                await self._wait_for_floor()  # the user is talking: hold until we know what they said
                if self.epoch != epoch:
                    interrupted = True
                    results.append((c, dict(NOT_EXECUTED)))
                    self.ui.post("step", id=step, label=lbl, state="cancelled", detail="you interrupted before it ran")
                    self.ui.clear_point()
                    self.tr.say("CANCELLED", f"{lbl} (user spoke first)")
                    continue
            self.acting = True
            self._refresh_status()
            t0 = time.monotonic()
            try:
                result = await tools.execute(self.espo, name, args, aborted, self._typed)
            except Exception as e:
                result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            finally:
                self.acting = False
                self._refresh_status()
            ms = int((time.monotonic() - t0) * 1000)
            ok = bool(result.get("ok"))
            state = "done" if ok else ("cancelled" if result.get("not_applied_user_interrupted") else "failed")
            self.ui.post("step", id=step, label=lbl, state=state, detail=_detail(result))
            self.tr.say("TOOL", f"{name} {json.dumps(args, ensure_ascii=False)} -> "
                                f"{'ok' if ok else 'FAILED'} {_detail(result)} ({ms} ms)")
            self.tr.log("tool", name=name, args=args, result=result, ms=ms)
            if self.epoch != epoch:
                interrupted = True
                result["user_interrupted_during_this_step"] = True
            results.append((c, result))
        await self._send_outputs(results)
        await self._wait_for_floor()  # don't answer over words that haven't been understood yet
        if not interrupted and self.epoch == epoch:
            await self._send({"type": "response.create"})

    async def _wait_for_speech_end(self, rid: str, epoch: int, spoken: str) -> None:
        """Hold a screen action until the sentence announcing it has finished playing."""
        if not spoken:
            return
        # If playback events never arrive, fall back to an estimate: about 2.5 words a second
        # from the first audio.
        start = self._resp_first_audio.get(rid, time.monotonic())
        estimated_end = start + 0.4 + len(spoken.split()) / 2.5
        hard_limit = time.monotonic() + 20.0
        while time.monotonic() < hard_limit:
            if self.epoch != epoch or rid in self._audio_finished:
                break
            if rid not in self._audio_started and time.monotonic() > estimated_end:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.15)  # small beat so the click lands just after the sentence

    async def _send_outputs(self, results: list[tuple[dict, dict]]) -> None:
        for c, result in results:
            await self._send({"type": "conversation.item.create", "item": {
                "type": "function_call_output", "call_id": c.get("call_id"),
                "output": json.dumps(result, ensure_ascii=False)}})

    # ---------------------------------------------------------------- status

    def _refresh_status(self) -> None:
        if not self.conn:
            return
        if self.user_speaking:
            s = ("user", "Hearing you…")
        elif self.acting:
            s = ("acting", "Working on screen…")
        elif self.audio_playing:
            s = ("speaking", "Speaking")
        elif self.active_response or (self.tool_task and not self.tool_task.done()):
            s = ("thinking", "Thinking…")
        else:
            s = ("listening", "Listening")
        if s != self._last_status:
            self._last_status = s
            self.ui.status(*s)


_EXCEPTION_TEXT = re.compile(r"^\w*(Error|Exception)\b")  # "TimeoutError: ...", from an exception


def _detail(result: dict) -> str:
    """The short note next to a step in the UI. The model still gets the full result."""
    if result.get("status") in ("saved", "changes_saved", "duplicate_warning", "not_executed", "not_saved"):
        return result["status"].replace("_", " ")
    if result.get("error"):
        err = str(result["error"])
        if _EXCEPTION_TEXT.match(err):
            return "something went wrong on screen"  # the exception itself is in the trace
        return err[:90]
    if result.get("not_applied_user_interrupted"):
        return "stopped early: you interrupted"
    if result.get("failed"):
        return "some fields failed: " + ", ".join(result["failed"])
    return ""
