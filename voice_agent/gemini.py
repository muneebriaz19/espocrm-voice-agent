"""Voice session on Google's Gemini Live API, which has a free tier. Same interface as realtime.VoiceSession.

Gemini Live has no WebRTC call that a server can join from the side, so audio goes through this
server: the browser streams 16 kHz microphone audio to us, we pass it to Gemini over one
WebSocket, and send the guide's 24 kHz voice back to the browser. The browser plays it and
reports when each turn has finished playing, so clicks still wait for the sentence before them.

Turn-taking differs from the OpenAI version in one way: Gemini decides interruptions itself. As
soon as it hears the user, it stops talking and cancels any tool call it hasn't had an answer for
(tool_call_cancellation). So user speech always cancels a pending screen action; there is no
"hold, then decide". The model hears the words and chooses what to do next, which after "okay, go
ahead" means calling the tool again. Three cases need help from us:
- The action had already run, or run part-way, when Gemini cancelled it. The model thinks nothing
  happened, so it gets a note with what the tool really did.
- Gemini took background noise for speech and that cut off an action. If the transcript is empty
  or filler and the model hasn't moved on by itself, it is told to carry on.
- Gemini sometimes asks "Shall I save it?" and calls save_contact in the same turn. An action
  announced with a question waits, unanswered, until the user replies; then Gemini cancels it.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import re
import time
from typing import Any

from google import genai
from google.genai import types

from . import tools
from .config import Config
from .espo import Espo
from .overlay import Overlay
from .prompt import GREETING, INSTRUCTIONS, TOOLS
from .realtime import NOT_EXECUTED, _detail, classify_utterance, fold
from .trace import Tracer

NOTE = "[system note] "
APP_NOTES = """
# Questions
When you ask the user something, such as "Shall I save it?", end your turn there and wait for the
answer. Don't call a screen action in the same turn as a question: the app holds it until the user
answers, and it does not run.

# Notes from the app
Messages that start with [system note] come from the app, not from the user. Follow them, but don't
read them out or mention them.
""".strip()
NOISE_NOTE = (NOTE + "That sound was background noise, not the user. Carry on from where you were, and redo "
              "the step that was cut off if it still makes sense.")
LOST = "Lost the connection to the voice service. Press End, then Start to try again."
OUT_RATE = 24000  # Gemini's voice: 16-bit mono PCM at 24 kHz
MIC_MIME = "audio/pcm;rate=16000"


def _ends_with_question(text: str) -> bool:
    # The transcript sometimes ends in stray marks, e.g. "...last name?---".
    return re.sub(r"[\s\-—–.…\"')\]]+$", "", text).endswith("?")


def make_client(api_key: str) -> genai.Client:
    # The Live API for API-key clients is served under v1alpha.
    return genai.Client(api_key=api_key, http_options={"api_version": "v1alpha"})


def gemini_tools() -> list[dict]:
    """The same tools as the OpenAI version, as Gemini function declarations."""
    return [{"function_declarations": [
        {"name": t["name"], "description": t["description"], "parameters_json_schema": t["parameters"]}
        for t in TOOLS]}]


class GeminiSession:
    def __init__(self, cfg: Config, espo: Espo, ui: Overlay, tracer: Tracer):
        self.cfg = cfg
        self.espo = espo
        self.ui = ui
        self.tr = tracer
        self.client: genai.Client | None = make_client(cfg.gemini_api_key) if cfg.gemini_api_key else None
        self._steps = itertools.count(1)
        self._send_lock = asyncio.Lock()
        self._reset()

    def _reset(self) -> None:
        self.call_id: str | None = None
        self.conn: Any = None
        self._run_task: asyncio.Task | None = None
        self._mic_task: asyncio.Task | None = None
        self._mic: asyncio.Queue[bytes] = asyncio.Queue(maxsize=50)  # 5 s; more means the link is stuck
        self._resume: str | None = None  # handle for reconnecting to the same conversation
        self.epoch = 0  # bumped by every user turn; screen actions from an older epoch don't run
        self._voice_epoch = 0  # the epoch of the latest speech, which Gemini itself cancels tools for
        # Agent turns ("a1", "a2"...): text, audio length, when the first audio went out.
        self._turn_no = 0
        self._batch_no = 0  # tool call messages so far
        self.turn: str | None = None
        self._last_turn: str | None = None
        self._text: dict[str, str] = {}
        self._audio_s: dict[str, float] = {}
        self._first_audio: dict[str, float] = {}
        self._gen_done: set[str] = set()
        # Playback as the browser reports it.
        self._audio_started: set[str] = set()
        self._audio_finished: set[str] = set()
        self._thinking_until = 0.0  # an answer is expected until then
        self.tool_task: asyncio.Task | None = None
        self._tools_active = False
        self._awaiting_answer = False  # an action announced with a question waits for the user
        self._cancelled: set[str] = set()  # tool call ids Gemini cancelled
        self._typed: list[str] = []
        self._names: set[str] = set()
        self.user_speaking = False
        self._user_no = 0
        self._user_line: str | None = None
        self._user_text = ""
        self._user_cut: tuple[str | None, bool] = (None, False)  # agent doing / action pending when they began
        self._verdicts: dict[str, str] = {}  # user line -> "noise" / "ack" / "turn"
        self._agreed_runs: dict[str, tuple[float, dict]] = {}  # actions run on an "okay", by name+args
        self._noise_task: asyncio.Task | None = None
        self.acting = False
        self._last_status: tuple[str, str] | None = None

    # ---------------------------------------------------------------- state

    def _playing(self, turn: str) -> bool:
        if turn in self._audio_finished or turn not in self._first_audio:
            return False
        if turn not in self._gen_done:
            return True
        # Past its length (plus a margin) it has finished, even if the browser never said so.
        return time.monotonic() < self._first_audio[turn] + self._audio_s[turn] + 1.0

    @property
    def audio_playing(self) -> bool:
        return any(self._playing(t) for t in self._first_audio)

    @property
    def thinking(self) -> bool:
        return time.monotonic() < self._thinking_until

    def _think(self, on: bool = True) -> None:
        self._thinking_until = time.monotonic() + 10 if on else 0.0

    @property
    def busy(self) -> bool:
        """Someone is talking or the agent is working, so the call isn't idle."""
        return self.user_speaking or self._agent_doing() is not None

    def _agent_doing(self) -> str | None:
        if self.audio_playing:
            return "speaking"
        if self._awaiting_answer:
            return None  # the agent is waiting for the user, like when it's listening
        if self._tools_active:
            return "acting"
        return "thinking" if self.thinking else None

    # ---------------------------------------------------------------- lifecycle

    def _config(self) -> types.LiveConnectConfig:
        voice = None
        if self.cfg.gemini_voice:
            voice = types.SpeechConfig(voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.cfg.gemini_voice)))
        return types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            system_instruction=INSTRUCTIONS + "\n\n" + APP_NOTES,
            tools=gemini_tools(),  # type: ignore[arg-type]
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            speech_config=voice,
            session_resumption=types.SessionResumptionConfig(handle=self._resume),
        )

    async def start(self, _offer_sdp: str | None = None) -> str:
        """Connect to Gemini and have the guide greet the user. Returns "" (there is no SDP answer)."""
        if self.call_id:
            await self.stop("restarted")
        self._reset()
        if not self.client:
            raise RuntimeError("GEMINI_API_KEY is not set")
        self.call_id = f"gemini-{int(time.time())}"
        first: asyncio.Future = asyncio.get_running_loop().create_future()
        self._run_task = asyncio.create_task(self._run(first))
        try:
            # A bad key or model only shows up as the first message, so wait for it.
            await asyncio.wait_for(asyncio.shield(first), 15)
        except BaseException:
            self._run_task.cancel()
            self.call_id = self.conn = None
            raise
        self._mic_task = asyncio.create_task(self._pump_mic())
        self.tr.say("CALL", f"started {self.call_id} model={self.cfg.gemini_model} "
                            f"voice={self.cfg.gemini_voice or 'default'}")
        return ""

    async def stop(self, reason: str) -> None:
        if not self.call_id:
            return
        for t in (self._run_task, self._mic_task, self.tool_task, self._noise_task):
            if t and not t.done():
                t.cancel()  # cancelling _run closes the connection
        self.tr.say("CALL", f"ended ({reason})")
        self.ui.post("audio_clear")
        self._reset()
        self.ui.post("call_ended", text="" if reason in ("user ended", "window closed") else f"Call ended: {reason}")

    async def on_rtc_state(self, state: str) -> None:
        pass  # no WebRTC with Gemini

    async def _run(self, first: asyncio.Future) -> None:
        """Hold the connection and handle what Gemini sends. Gemini closes long connections with a
        go_away first; then we reconnect to the same conversation with the resumption handle."""
        me = asyncio.current_task()
        failures = 0
        while self._run_task is me:
            conn = None
            try:
                assert self.client is not None
                async with self.client.aio.live.connect(model=self.cfg.gemini_model, config=self._config()) as conn:
                    self.conn = conn
                    if first.done():
                        self.tr.say("CALL", "reconnected to the same conversation")
                    else:
                        self._think()
                        await self._send("send_client_content", turns=types.Content(
                            role="user", parts=[types.Part(text=NOTE + GREETING)]), turn_complete=True)
                    while True:
                        async for msg in conn.receive():
                            failures = 0
                            if not first.done():
                                first.set_result(None)
                            try:
                                await self._on_message(msg)
                            except Exception as e:
                                self.tr.say("ERROR", f"while handling a message: {e!r}")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if not first.done():
                    first.set_exception(e)
                    return
                failures += 1
                if self._run_task is not me:
                    return
                if not self._resume or failures > 3:
                    # The details stay in the trace; provider messages are not meant for visitors.
                    self.tr.say("ERROR", f"voice connection: {e!r}")
                    self.ui.post("error", text=LOST)
                    return
                self.tr.say("WARN", f"voice connection closed ({e}); reconnecting")
                await asyncio.sleep(0.5 * failures)
            finally:
                if self.conn is conn:  # don't clear a newer call's connection
                    self.conn = None

    async def _send(self, method: str, **kw: Any) -> None:
        conn = self.conn
        if not conn:
            return
        async with self._send_lock:
            try:
                await getattr(conn, method)(**kw)
            except Exception as e:
                self.tr.say("ERROR", f"{method}: {e!r}")  # a broken connection is reported by _run

    def on_mic_audio(self, pcm: bytes) -> None:
        """16 kHz 16-bit mono PCM from the browser, about 100 ms at a time."""
        if self.conn and pcm:
            try:
                self._mic.put_nowait(pcm)
            except asyncio.QueueFull:
                pass  # the connection is stalled: drop audio rather than fall behind

    async def _pump_mic(self) -> None:
        while True:
            pcm = await self._mic.get()
            await self._send("send_realtime_input", audio=types.Blob(data=pcm, mime_type=MIC_MIME))

    # ---------------------------------------------------------------- what Gemini sends

    async def _on_message(self, m: types.LiveServerMessage) -> None:
        va = m.voice_activity.voice_activity_type if m.voice_activity else None
        if va == types.VoiceActivityType.ACTIVITY_START:
            self._user_started()
        elif va == types.VoiceActivityType.ACTIVITY_END:
            self._user_stopped()
        if m.tool_call_cancellation and m.tool_call_cancellation.ids:
            self._cancelled.update(m.tool_call_cancellation.ids)
            self.tr.log("tool_call_cancellation", ids=m.tool_call_cancellation.ids)
        sc = m.server_content
        if sc:
            if sc.interrupted:
                self._cut_off()
            for p in (sc.model_turn.parts or []) if sc.model_turn else []:
                if p.inline_data and p.inline_data.data:
                    self._voice(p.inline_data.data)
            if sc.output_transcription and sc.output_transcription.text:
                self._agent_words(sc.output_transcription.text)
            if sc.input_transcription and sc.input_transcription.text:
                self._user_words(sc.input_transcription.text)
            if sc.generation_complete:
                self._turn_generated()
            if sc.turn_complete:
                self._turn_generated()
                self._think(False)
        if m.tool_call and m.tool_call.function_calls:
            self._on_tool_calls(list(m.tool_call.function_calls))
        if m.session_resumption_update and m.session_resumption_update.resumable:
            self._resume = m.session_resumption_update.new_handle or self._resume
        if m.go_away:
            self.tr.say("WARN", f"the voice service will close the connection in {m.go_away.time_left}")
        if m.usage_metadata:
            self.tr.log("usage", total=m.usage_metadata.total_token_count)
        self._refresh_status()

    def _new_turn(self) -> str:
        if self.turn is None:
            self._turn_no += 1
            self.turn = f"a{self._turn_no}"
            self._text[self.turn] = ""
            self._audio_s[self.turn] = 0.0
            self._think(False)
        return self.turn

    def _voice(self, pcm: bytes) -> None:
        turn = self._new_turn()
        self._first_audio.setdefault(turn, time.monotonic())
        self._audio_s[turn] += len(pcm) / (2 * OUT_RATE)
        self.ui.post("audio", id=turn, data=base64.b64encode(pcm).decode("ascii"))

    def _agent_words(self, text: str) -> None:
        turn = self._new_turn()
        self._text[turn] += text
        self.ui.post("line", id=f"agent-{turn}", who="agent", text=text, append=True)

    def _turn_generated(self) -> None:
        """All of the turn's audio has arrived (it may still be playing)."""
        turn = self.turn
        if turn is None:
            return
        self._gen_done.add(turn)
        self.ui.post("audio_done", id=turn)
        if self._text[turn].strip():
            self.tr.say("AGENT", self._text[turn].strip())
        self._last_turn, self.turn = turn, None

    def _cut_off(self) -> None:
        """Gemini stopped the guide because the user spoke or typed."""
        self.ui.post("audio_clear")
        turn = self.turn or self._last_turn
        if turn and turn not in self._audio_finished:
            self._audio_finished.add(turn)
            if self._text.get(turn, "").strip():
                self.ui.post("line", id=f"agent-{turn}", who="agent", cut=True)
                if turn == self.turn:
                    self.tr.say("AGENT", self._text[turn].strip() + " [cut off]")
        if self.turn:
            self._gen_done.add(self.turn)
            self._last_turn, self.turn = self.turn, None
        self._think(False)

    def on_audio_event(self, ev: dict) -> None:
        """Playback events from the browser: output_audio_buffer.started / stopped / cleared."""
        t, turn = ev.get("type", ""), str(ev.get("response_id", ""))
        self.tr.log("playback", event=t.rsplit(".", 1)[-1], turn=turn)
        if t == "output_audio_buffer.started":
            self._audio_started.add(turn)
        elif t in ("output_audio_buffer.stopped", "output_audio_buffer.cleared"):
            self._audio_finished.add(turn)
        self._refresh_status()

    # ---------------------------------------------------------------- the user

    def _user_started(self) -> None:
        doing = self._agent_doing()
        self.user_speaking = True
        self.epoch += 1  # Gemini cancels unanswered tool calls when it hears the user
        self._voice_epoch = self.epoch
        if doing:
            self.tr.say("INTERRUPT", f"user started speaking while agent was {doing}")
            self.tr.log("interrupt", source="speech", agent_was=doing)
        if self.audio_playing:
            self._cut_off()  # Gemini sends `interrupted` too, but not for audio it thinks has played
        if self._noise_task and not self._noise_task.done():
            self._noise_task.cancel()
        self._user_no += 1
        self._user_line, self._user_text = f"user-{self._user_no}", ""
        self._user_cut = (doing, self._tools_active and not self._awaiting_answer)
        self.ui.post("line", id=self._user_line, who="user", text="…", pending=True)

    def _user_stopped(self) -> None:
        self.user_speaking = False
        self._think()
        doing, cut_action = self._user_cut
        self._noise_task = asyncio.create_task(self._check_noise(self._user_line, doing, cut_action,
                                                                 (self._turn_no, self._batch_no)))

    def _user_words(self, text: str) -> None:
        if not self._user_line:
            self._user_no += 1
            self._user_line = f"user-{self._user_no}"
        self._user_text += text
        self.ui.post("line", id=self._user_line, who="user", text=text, append=True)
        self.tr.say("USER", text.strip())

    async def _check_noise(self, line: str | None, doing: str | None, cut_action: bool,
                           seen: tuple[int, int]) -> None:
        """If what cut the agent off was noise and the model hasn't moved on, tell it to carry on."""
        await asyncio.sleep(1.0)  # the transcript comes with the end of speech, or soon after
        if line != self._user_line or self.user_speaking:
            return
        text = self._user_text.strip()
        kind = classify_utterance(text, busy=doing is not None, action_pending=True, names=frozenset(self._names))
        self.tr.log("user_turn", text=text, decided=kind, agent_was=doing)
        self._verdicts[line] = kind
        if kind != "noise":
            return
        self.ui.post("line", id=line, who="user", text="(noise ignored)", pending=True)
        if not (doing or cut_action) or (self._turn_no, self._batch_no) != seen:
            return  # nothing was cut off, or the model already answered (in words or with an action)
        self.tr.say("IGNORED", f"{text!r}: noise, telling the agent to carry on")
        self._think()
        await self._send("send_realtime_input", text=NOISE_NOTE)

    async def send_text(self, text: str) -> dict:
        text = text.strip()
        if not text:
            return {"ok": True}
        if not self.conn:
            return {"error": "Press Start first. Typed messages go through the same live session."}
        doing = self._agent_doing()
        self.epoch += 1  # screen actions that haven't run yet are skipped
        if doing:
            self.tr.say("INTERRUPT", f"user text while agent was {doing}")
            self.tr.log("interrupt", source="text", agent_was=doing)
        if self.audio_playing:
            self._cut_off()
        self.ui.post("line", id=f"typed-{time.monotonic_ns()}", who="user", text=text)
        self.tr.say("USER", f"(typed) {text}")
        self._typed.append(text)
        await self._await_tools_flushed()  # tool results reach the model before the message
        self._think()
        # The marker tells the model this is exact text, not a transcript (see "Typed messages" in the prompt).
        await self._send("send_realtime_input", text=f"[typed] {text}")
        return {"ok": True}

    async def _await_tools_flushed(self) -> None:
        t = self.tool_task
        if t and not t.done():
            try:
                await asyncio.wait_for(asyncio.shield(t), 12)
            except Exception:
                pass

    # ---------------------------------------------------------------- tools

    def _on_tool_calls(self, calls: list[types.FunctionCall]) -> None:
        turn = self.turn  # the turn whose sentence announced these calls (None: no speech before them)
        spoken = self._text.get(turn, "") if turn else ""
        self._batch_no += 1
        self.tr.log("tool_calls", calls=[{"id": c.id, "name": c.name, "args": c.args} for c in calls])
        self.tool_task = asyncio.create_task(self._run_tools(self.tool_task, turn, calls, self.epoch, spoken))

    async def _run_tools(self, before: asyncio.Task | None, turn: str | None, calls: list[types.FunctionCall],
                         epoch: int, spoken: str) -> None:
        if before and not before.done():
            await asyncio.wait([before])
        self._tools_active = True
        try:
            await self._run_tools_inner(turn, calls, epoch, spoken)
        finally:
            self._tools_active = False
            self._refresh_status()

    def _gone(self, c: types.FunctionCall, epoch: int) -> bool:
        return c.id in self._cancelled or self.epoch != epoch

    async def _user_agreed(self, epoch: int) -> bool:
        """The user spoke over a pending action (Gemini then cancels it). True if all they said
        was "okay", "yes" or "go ahead": then the action goes ahead, as with the OpenAI guide."""
        if self._voice_epoch <= epoch:
            return False  # stopped by typed text, not speech
        end = time.monotonic() + 6.0
        while time.monotonic() < end:
            line = self._user_line
            if not self.user_speaking and line in self._verdicts:
                return self._verdicts[line] == "ack"
            await asyncio.sleep(0.05)
        return False

    async def _run_tools_inner(self, turn: str | None, calls: list[types.FunctionCall], epoch: int,
                               spoken: str) -> None:
        results: list[tuple[types.FunctionCall, dict]] = []
        agreed = False  # the user said "okay" over these calls, so they run although Gemini cancelled them

        def gone(c: types.FunctionCall) -> bool:
            return self.epoch != epoch if agreed else self._gone(c, epoch)

        async def aborted() -> bool:  # checked between fields and keystrokes
            return any(gone(c) for c in calls)

        async def go_ahead_if_okay(c: types.FunctionCall, lbl: str) -> None:
            nonlocal agreed, epoch
            if not agreed and gone(c) and await self._user_agreed(epoch):
                agreed, epoch = True, self.epoch
                self.tr.say("ACK", f"{lbl}: the user agreed, so it goes ahead")

        for c in calls:
            name, args = c.name or "", dict(c.args or {})
            step = next(self._steps)
            lbl = tools.label(name, args)
            if name == "fill_contact_form" and isinstance(args.get("fields"), dict):
                self._names.update(fold(w) for v in args["fields"].values()
                                   for w in re.findall(r"[^\W\d_]+", str(v)))
            await go_ahead_if_okay(c, lbl)
            if gone(c):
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
            key = f"{name} {json.dumps(args, sort_keys=True, ensure_ascii=False)}"
            done = self._agreed_runs.get(key)
            if done and time.monotonic() - done[0] < 20:
                # Gemini asks again for an action that already ran on the user's "okay".
                results.append((c, dict(done[1], already_done=True)))
                self.ui.post("step", id=step, label=lbl, state="done", detail="already done")
                self.tr.say("SKIP", f"{lbl}: already done when the user agreed")
                continue
            self.ui.post("step", id=step, label=lbl, state="running")
            if name not in tools.IMMEDIATE:
                await self.espo.preview(name, args)  # point at the target while the sentence plays
                await self._wait_for_speech_end(turn, epoch, spoken)
                await go_ahead_if_okay(c, lbl)
                if gone(c):
                    results.append((c, dict(NOT_EXECUTED)))
                    self.ui.post("step", id=step, label=lbl, state="cancelled", detail="you interrupted before it ran")
                    self.ui.clear_point()
                    self.tr.say("CANCELLED", f"{lbl} (user spoke first)")
                    continue
                if not agreed and turn and _ends_with_question(self._text.get(turn, "")):
                    # "Shall I save it?" plus save_contact in one turn: Gemini sometimes acts
                    # without waiting for the answer. Hold the call until the user answers. A plain
                    # "yes" or "okay" lets it run; anything else cancels it, and the model calls it
                    # again if that's what they want.
                    self.ui.post("step", id=step, label=lbl, state="cancelled", detail="waiting for your answer")
                    self.ui.clear_point()
                    self.tr.say("WAIT", f"{lbl}: the agent asked a question first, so this waits for the answer")
                    await self._hold_for_answer(c, epoch)
                    await go_ahead_if_okay(c, lbl)
                    if not agreed:
                        results.append((c, dict(NOT_EXECUTED)))
                        continue
                    self.ui.post("step", id=step, label=lbl, state="running")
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
                result["user_interrupted_during_this_step"] = True
            if agreed:
                self._agreed_runs[key] = (time.monotonic(), dict(result))
            result["_ran"] = True
            results.append((c, result))
        await self._report(results, epoch)

    async def _hold_for_answer(self, c: types.FunctionCall, epoch: int) -> None:
        self._awaiting_answer = True
        self._refresh_status()
        try:
            while not self._gone(c, epoch):  # until the user speaks or types (the call ends otherwise)
                await asyncio.sleep(0.1)
        finally:
            self._awaiting_answer = False

    async def _report(self, results: list[tuple[types.FunctionCall, dict]], epoch: int) -> None:
        """Answer the calls Gemini still waits for; describe the cancelled ones that ran anyway."""
        if self._voice_epoch > epoch:
            await asyncio.sleep(0.3)  # the user spoke: Gemini's cancellation may still be on its way
        answers, ran_anyway, not_run = [], [], []
        for c, r in results:
            ran = r.pop("_ran", False)
            if c.id not in self._cancelled and self._voice_epoch <= epoch:
                answers.append(types.FunctionResponse(id=c.id, name=c.name, response=r))
            elif c.name in tools.IMMEDIATE:
                continue
            elif ran:
                ran_anyway.append((c.name, r))
            elif r.get("status") == "not_executed":
                not_run.append(tools.label(c.name or "", dict(c.args or {})))
        if answers:
            self._think()
            await self._send("send_tool_response", function_responses=answers)
        # Gemini doesn't learn what became of the calls it cancelled. Without this it may think a
        # cancelled fill happened and save the old value. turn_complete=False: no reply is started.
        parts = []
        if ran_anyway:
            parts.append("The user spoke while you were acting, so these calls were cancelled, but they ran "
                         "anyway (they had already started, or the user just said okay). This is what they did, "
                         "and it's what is on screen now: " +
                         json.dumps([{"tool": n, "result": r} for n, r in ran_anyway], ensure_ascii=False))
            self.tr.say("NOTE", f"told the agent what ran before the interruption: {[n for n, _ in ran_anyway]}")
        if not_run:
            parts.append("These actions did NOT run, because the user spoke first: " + "; ".join(not_run) +
                         ". The screen doesn't show them. Do them again only if the user still wants them.")
            self.tr.say("NOTE", f"told the agent what did not run: {not_run}")
        if parts:
            await self._send("send_client_content", turns=types.Content(
                role="user", parts=[types.Part(text=NOTE + " ".join(parts))]), turn_complete=False)

    async def _wait_for_speech_end(self, turn: str | None, epoch: int, spoken: str) -> None:
        """Hold a screen action until the sentence announcing it has finished playing."""
        if not turn or not spoken.strip():
            return
        hard_limit = time.monotonic() + 20.0
        while time.monotonic() < hard_limit:
            if self.epoch != epoch or turn in self._audio_finished:
                break
            if turn in self._gen_done:
                first = self._first_audio.get(turn)
                if first is None:
                    break  # no audio at all
                # If the browser never reports playback, go by the audio's length.
                margin = 3.0 if turn in self._audio_started else 0.4
                if time.monotonic() > first + self._audio_s[turn] + margin:
                    break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.15)  # small beat so the click lands just after the sentence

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
        elif self._awaiting_answer:
            s = ("listening", "Listening")
        elif self.thinking or (self.tool_task and not self.tool_task.done()):
            s = ("thinking", "Thinking…")
        else:
            s = ("listening", "Listening")
        if s != self._last_status:
            self._last_status = s
            self.ui.status(*s)
