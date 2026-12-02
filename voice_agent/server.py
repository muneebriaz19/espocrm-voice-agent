"""Hosted mode: the agent's browser runs headless on a server and visitors watch it on a web page.

`python -m voice_agent --serve` starts this. The visitor opens index.html?code=..., which shows a
live, view-only stream of the headless browser next to the voice controls, captions and steps.
Local mode (`python -m voice_agent`) is unchanged and still opens a visible browser window.

The agent code (espo.py, tools.py, realtime.py) doesn't know which mode it runs in. It talks to
a UI object, and hosted mode passes HostedUI, which sends captions and steps over the WebSocket.

Safety and cost: an access code guards every endpoint except /health. Anyone with the code can
watch the live view, but there is one browser and one agent, so only one voice call runs at a
time. Pressing Start takes that lock. It is released when the call ends: End, the tab closes,
SESSION_MINUTES pass, or IDLE_SECONDS go by without audio or messages. After each call the CRM
page is reset so the next caller starts clean.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import openai
import uvicorn
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse, Response
from playwright.async_api import Page

from .app import make_session, open_browser
from .config import Config
from .espo import Espo
from .overlay import PCM_JS, HostedUI
from .screencast import Screencast
from .trace import Tracer

INDEX_HTML = Path(__file__).parent / "static" / "index.html"
VIEWPORT = {"width": 1440, "height": 900}  # same layout the selftest verifies headless
IDLE_SECONDS = 60  # a call with no audio or messages for this long is ended, freeing the lock

# WebSocket close code the page understands (4000-4999 are free for applications to use).
CLOSE_BAD_CODE = 4401  # access code missing or wrong

IN_USE = "Someone else is in a call right now. You can watch, and press Start when they finish."
NO_VOICE = "Voice isn't available on this demo right now. You can still watch the live view."

DENIED_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Access code needed</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0d1016;color:#e7e9ee;
font:15px/1.5 Inter,"Segoe UI",system-ui,sans-serif;padding:16px}</style></head>
<body><p>This demo needs an access code. Please use the full link you were given.</p></body></html>"""


class Refused(Exception):
    """A call can't start now; the message is shown to the visitor."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


BUSY = "The voice service is busy right now. Please try again in a minute."
UNREACHABLE = "Couldn't reach the voice service. Please try again in a moment."
NOT_AVAILABLE = "Voice isn't available on this demo right now. Please tell the person who shared the link."


def call_error_text(e: BaseException) -> str:
    """What a visitor sees when a call can't start. Never the exception's own text: provider
    messages can name the project, the quota or part of the API key. The server log has the details."""
    if isinstance(e, openai.RateLimitError):
        return BUSY
    if isinstance(e, openai.APIConnectionError):  # includes timeouts
        return UNREACHABLE
    if isinstance(e, (openai.AuthenticationError, openai.PermissionDeniedError)):
        return NOT_AVAILABLE
    if type(e).__module__.startswith("google.genai"):  # Gemini: the WebSocket close code and reason
        code, text = getattr(e, "code", None), str(e).lower()
        if code == 429 or any(w in text for w in ("quota", "resource_exhausted", "rate limit")):
            return BUSY
        if code in (401, 403, 1008) or "api key" in text or "permission" in text:
            return NOT_AVAILABLE
    if isinstance(e, OSError):  # includes timeouts and refused connections
        return UNREACHABLE
    return "The call couldn't start. Please try again in a moment."


class Viewer:
    """One visitor's WebSocket connection.

    A single writer task does all the sending, so messages never interleave. JSON messages are
    queued in order, but only the newest screen frame is kept: a slow connection skips frames
    instead of falling further and further behind the live page.
    """

    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.token = secrets.token_urlsafe(16)  # proves to /session that a call request comes from this tab
        self._msgs: deque[str] = deque()
        self._frame: bytes | None = None
        self._wake = asyncio.Event()

    def send_json(self, msg: dict) -> None:
        self._msgs.append(json.dumps(msg, ensure_ascii=False))
        self._wake.set()

    def send_frame(self, jpeg: bytes) -> None:
        self._frame = jpeg  # replaces an unsent older frame
        self._wake.set()

    async def run_writer(self) -> None:
        try:
            while True:
                await self._wake.wait()
                self._wake.clear()
                while self._msgs:
                    await self.ws.send_text(self._msgs.popleft())
                if self._frame is not None:
                    frame, self._frame = self._frame, None
                    await self.ws.send_bytes(frame)
        except (RuntimeError, OSError):
            pass  # the visitor's connection is already gone


class Hosted:
    """Server-wide state: the one browser page, the CRM driver, the voice session and the visitors.

    Every visitor with the access code is a viewer and gets the live view. At most one of them,
    the caller, is in a voice call; captions, steps and status go only to the caller.
    """

    def __init__(self, cfg: Config, page: Page, tracer: Tracer, access_code: str):
        self.cfg = cfg
        self.page = page
        self.tr = tracer
        self.access_code = access_code
        self.ui = HostedUI(page, self._to_caller)
        self.espo = Espo(page, self.ui, cfg.espo_url, cfg.type_delay_ms)
        self.session = make_session(cfg, self.espo, self.ui, tracer)
        self.screencast = Screencast(page, self._on_frame, size=(VIEWPORT["width"], VIEWPORT["height"]))
        self.ready = False
        self.viewers: set[Viewer] = set()
        self.caller: Viewer | None = None  # holds the lock: the one voice call
        self._call_lock = asyncio.Lock()  # starting and ending a call never overlap
        self._watch: list[asyncio.Task] = []  # the call's time limit and idle check
        self._last_activity = 0.0
        self._call_tracer: Tracer | None = None
        self._boot_task: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()

    # ---------------------------------------------------------------- access

    def code_ok(self, code: str | None) -> bool:
        # compare_digest takes the same time however much of the guess is right, so response
        # timing doesn't reveal the code bit by bit.
        return bool(code) and secrets.compare_digest(code.encode(), self.access_code.encode())

    def viewer_for(self, token: str | None) -> Viewer | None:
        if not token:
            return None
        return next((v for v in self.viewers if secrets.compare_digest(token.encode(), v.token.encode())), None)

    # ---------------------------------------------------------------- viewers

    async def add_viewer(self, v: Viewer) -> None:
        self.viewers.add(v)
        self.tr.say("VIEWER", f"joined ({len(self.viewers)} watching)")
        v.send_json({"kind": "hello", "ready": self.ready, "voice": bool(self.cfg.voice_key),
                     "provider": self.cfg.provider, "token": v.token, "minutes": self.cfg.session_minutes,
                     **self._busy(v)})
        if self.screencast.last_frame:
            v.send_frame(self.screencast.last_frame)  # a page that isn't changing sends no new frames
        await self.screencast.start()  # stream only while someone is watching; no-op if running

    async def remove_viewer(self, v: Viewer) -> None:
        self.viewers.discard(v)
        self.tr.say("VIEWER", f"left ({len(self.viewers)} watching)")
        await self.end_call(v, "window closed")
        if not self.viewers:
            await self.screencast.stop()

    def _busy(self, v: Viewer) -> dict:
        return {"busy": self.caller is not None, "mine": self.caller is v}

    def _send_busy(self) -> None:
        for v in self.viewers:
            v.send_json({"kind": "busy", **self._busy(v)})

    # ---------------------------------------------------------------- the call

    async def start_call(self, v: Viewer, offer_sdp: str | None) -> str:
        """Take the lock for `v` and start its call; return the SDP answer ("" for Gemini). Raises Refused."""
        async with self._call_lock:
            if v not in self.viewers:
                raise Refused(409, "This tab lost its connection to the demo. Reload the page.")
            if self.caller is v:
                raise Refused(409, "Your previous call is still ending. Try again in a moment.")
            if self.caller is not None:
                raise Refused(409, IN_USE)
            self.caller = v
            self._call_tracer = Tracer(self.cfg.trace_dir)
            self.session.tr = self._call_tracer
            self.tr.say("CALL", f"lock taken (limit {self.cfg.session_minutes:g} min, "
                                f"trace: {self._call_tracer.path})")
            self._send_busy()
            try:
                answer = await self.session.start(offer_sdp)
            except BaseException:
                await self._release(reset=False)  # nothing happened in the CRM yet
                raise
            self._last_activity = time.monotonic()
            self._watch = [asyncio.create_task(self._time_limit(v)), asyncio.create_task(self._idle_check(v))]
            v.send_json({"kind": "clock", "seconds_left": round(self.cfg.session_minutes * 60)})
            return answer

    async def end_call(self, v: Viewer, reason: str) -> None:
        """Hang up, reset the CRM for the next caller and release the lock. Safe to call twice.

        The caller sees "Call ended: <reason>", except for "user ended" and "window closed".
        """
        if self.caller is not v:
            return
        async with self._call_lock:  # waits for a call that is still starting
            if self.caller is not v:
                return
            self.tr.say("CALL", f"ending ({reason})")
            self._cancel_watch()
            tool = self.session.tool_task
            try:
                await self.session.stop(reason)
                if tool and not tool.done():
                    await asyncio.wait([tool], timeout=5)  # let an interrupted CRM action unwind first
            finally:
                await self._release(reset=True)

    async def _release(self, reset: bool) -> None:
        """Free the lock. Runs with _call_lock held, so no new call starts before the reset is done."""
        self._cancel_watch()
        try:
            if reset:
                await self._reset_browser()
        finally:
            if self._call_tracer:
                self._call_tracer.close()
                self._call_tracer = None
            self.session.tr = self.tr
            self.caller = None
            self.tr.say("CALL", "lock released")
            self._send_busy()

    def _cancel_watch(self) -> None:
        me = asyncio.current_task()
        for t in self._watch:
            if t is not me:  # end_call may be running inside one of them
                t.cancel()
        self._watch = []

    async def _time_limit(self, v: Viewer) -> None:
        await asyncio.sleep(self.cfg.session_minutes * 60)
        await self.end_call(v, f"the {self.cfg.session_minutes:g}-minute limit was reached")

    async def _idle_check(self, v: Viewer) -> None:
        """End a call nobody is using, so an open tab can't hold the lock forever."""
        while True:
            await asyncio.sleep(2)
            if self.session.busy:  # someone is talking, or the agent is working
                self._last_activity = time.monotonic()
            elif time.monotonic() - self._last_activity >= IDLE_SECONDS:
                await self.end_call(v, f"no audio or messages for {IDLE_SECONDS} seconds")
                return

    async def _reset_browser(self) -> None:
        """Leave the CRM the way a new caller should find it: no open form or dialog, Home page."""
        try:
            r = await self.espo.cancel_form()  # discards unsaved input through the CRM's own Cancel
            self.tr.say("RESET", r.get("note") or "discarded the open form")
        except Exception as e:
            self.tr.say("ERROR", f"reset: cancel_form failed: {e!r}")
        try:
            await self.page.goto(self.cfg.espo_url, wait_until="domcontentloaded")
            await self.espo.ensure_logged_in()
            self.tr.say("RESET", "browser back on the CRM home page")
        except Exception as e:
            self.tr.say("ERROR", f"reset: reload failed, logging in again: {e!r}")
            self.ready = False
            self._boot_task = asyncio.create_task(self.boot())

    # ---------------------------------------------------------------- to and from the page

    def _to_caller(self, msg: dict) -> None:
        """UI events from the agent (captions, steps, status) go only to the caller."""
        if msg.get("kind") in ("line", "step"):
            self._last_activity = time.monotonic()
        if self.caller:
            self.caller.send_json(msg)

    def _to_all(self, msg: dict) -> None:
        for v in self.viewers:
            v.send_json(msg)

    def _on_frame(self, jpeg: bytes) -> None:
        for v in self.viewers:
            v.send_frame(jpeg)

    async def on_client_message(self, v: Viewer, msg: dict) -> None:
        """Messages from index.html. They replace the vaBridge calls of local mode."""
        kind = msg.get("type")
        if v is not self.caller:
            # A viewer without the call has nothing to control. Late messages from a call that
            # just ended land here too.
            if kind == "text":
                v.send_json({"kind": "error", "text": IN_USE if self.caller else
                             "Press Start first. Typed messages go through the same live session."})
            return
        if kind in ("audio_event", "text"):
            self._last_activity = time.monotonic()
        if kind == "audio_event":
            # Handled right here, in arrival order: these playback events decide when a click may
            # happen, so they must never wait behind a slow message.
            self.session.on_audio_event(msg.get("event") or {})
        elif kind == "rtc_state":
            self._spawn(self.session.on_rtc_state(str(msg.get("state", ""))))
        elif kind == "end_call":
            self._spawn(self.end_call(v, "user ended"))
        elif kind == "text":
            self._spawn(self._send_text(v, str(msg.get("text", ""))[:2000]))

    def on_client_audio(self, v: Viewer, pcm: bytes) -> None:
        """Microphone audio from the caller's page (Gemini only; with OpenAI it goes over WebRTC).
        It doesn't count as activity: it streams all the time, silence included."""
        if v is self.caller and len(pcm) <= 64_000 and hasattr(self.session, "on_mic_audio"):
            self.session.on_mic_audio(pcm)

    async def _send_text(self, v: Viewer, text: str) -> None:
        r = await self.session.send_text(text)  # may wait for a running tool to finish
        if r.get("error"):
            v.send_json({"kind": "error", "text": r["error"]})

    def _spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._task_done)

    def _task_done(self, t: asyncio.Task) -> None:
        self._tasks.discard(t)
        if not t.cancelled() and t.exception():
            self.tr.say("ERROR", f"{t.exception()!r}")

    async def boot(self) -> None:
        """Log into EspoCRM, retrying until the demo answers. /health reports 503 until then."""
        while True:
            try:
                await self.espo.login()
                self.ready = True
                self.tr.say("SERVER", "browser ready (logged into EspoCRM)")
                self._to_all({"kind": "ready"})
                return
            except Exception as e:
                self.tr.say("ERROR", f"EspoCRM login failed, retrying in 10 s: {e!r}")
                await asyncio.sleep(10)


class _HideAccessCode(logging.Filter):
    """Uvicorn logs every URL, including ?code=...; mask it so the code never lands in logs."""

    PATTERN = re.compile(r"(code=)[^&\s\"]*")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self.PATTERN.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = self.PATTERN.sub(r"\1***", record.msg)
        return True


hosted: Hosted | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Start the browser when the server starts and close it when the server stops."""
    global hosted
    for name in ("uvicorn.access", "uvicorn.error"):
        logging.getLogger(name).addFilter(_HideAccessCode())
    cfg = Config.from_env()
    tracer = Tracer(cfg.trace_dir, prefix="server")
    code = cfg.access_code
    if code:
        print(f"Open http://localhost:{cfg.port}/?code=<ACCESS_CODE>", flush=True)
    else:
        # Fail closed: without a configured code, make one up rather than run an open demo.
        code = secrets.token_urlsafe(9)
        print(f"ACCESS_CODE is not set, so this run uses a random code.\n"
              f"Open http://localhost:{cfg.port}/?code={code}", flush=True)
    async with open_browser(cfg, headless=cfg.headless, viewport=VIEWPORT, hosted=True) as (_ctx, page):
        hosted = Hosted(cfg, page, tracer, code)
        hosted._boot_task = asyncio.create_task(hosted.boot())
        tracer.say("SERVER", f"port {cfg.port}, headless={cfg.headless}, voice={cfg.provider}, "
                             f"call limit {cfg.session_minutes:g} min, trace: {tracer.path}")
        try:
            yield
        finally:
            if hosted._boot_task:
                hosted._boot_task.cancel()
            await hosted.session.stop("server stopping")
            await hosted.screencast.stop()
            hosted.ui.close()
            hosted = None


# No /docs or /openapi.json: this is a public demo, not an API for others to explore.
app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/health")
async def health() -> JSONResponse:
    """For the hosting platform's health checks, so no access code. Reveals nothing."""
    h = hosted
    if h and h.ready and not h.page.is_closed():
        return JSONResponse({"status": "ok"})
    return JSONResponse({"status": "starting"}, status_code=503)


@app.get("/")
async def index(request: Request) -> HTMLResponse:
    h = hosted
    if not h or not h.code_ok(request.query_params.get("code")):
        return HTMLResponse(DENIED_HTML, status_code=403)
    page = INDEX_HTML.read_text(encoding="utf-8").replace("<!--PCM_AUDIO-->", f"<script>{PCM_JS}</script>", 1)
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


@app.post("/session")
async def create_session(request: Request) -> Response:
    """Start a voice call; the API key never reaches the browser.

    OpenAI: the body is the browser's WebRTC SDP offer and the reply is OpenAI's SDP answer. The
    server creates the call and joins it over the sideband; audio flows between browser and OpenAI.
    Gemini: no body. The server connects to Gemini, and audio flows over the page's WebSocket.
    """
    h = hosted
    if not h or not h.code_ok(request.query_params.get("code")):
        return JSONResponse({"error": "Access code missing or wrong."}, 403)
    viewer = h.viewer_for(request.headers.get("x-session-token"))
    if viewer is None:
        return JSONResponse({"error": "This tab lost its connection to the demo. Reload the page."}, 409)
    if not h.ready:
        return JSONResponse({"error": "The demo browser is still starting. Try again in a moment."}, 503)
    if not h.cfg.voice_key:
        return JSONResponse({"error": NO_VOICE}, 503)  # the provider's API key is not set
    body = await request.body()
    gemini = h.cfg.provider == "gemini"
    if len(body) > 50_000 or (not gemini and not body.startswith(b"v=0")):
        return JSONResponse({"error": "The browser sent an unexpected call request. Reload the page and try again."}, 400)
    try:
        answer = await h.start_call(viewer, None if gemini else body.decode())  # takes the one-call lock
    except Refused as e:
        return JSONResponse({"error": str(e)}, e.status)
    except Exception as e:
        h.tr.say("ERROR", f"start call: {e!r}")  # e.g. an AuthenticationError means the API key is bad
        return JSONResponse({"error": call_error_text(e)}, 502)
    if gemini:
        return JSONResponse({"ok": True})
    return Response(answer, media_type="application/sdp")


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    """One connection per open tab. Server to browser: binary = JPEG frame, text = JSON UI event.
    Browser to server: text = JSON message, binary = microphone audio (Gemini calls)."""
    await ws.accept()  # accept first, so the page can read the close code and reason
    h = hosted
    if h is None:
        await ws.close(code=1013)  # server is shutting down; try again later
        return
    if not h.code_ok(ws.query_params.get("code")):
        await ws.close(CLOSE_BAD_CODE, "This demo needs an access code. Please use the full link you were given.")
        return
    viewer = Viewer(ws)
    await h.add_viewer(viewer)
    writer = asyncio.create_task(viewer.run_writer())
    try:
        while True:
            m = await ws.receive()
            if m["type"] == "websocket.disconnect":
                break
            if m.get("bytes"):
                h.on_client_audio(viewer, m["bytes"])
            elif m.get("text"):
                try:
                    msg = json.loads(m["text"])
                except ValueError:
                    continue
                await h.on_client_message(viewer, msg)
    except Exception as e:
        if not isinstance(e, RuntimeError):  # RuntimeError = socket already closed
            h.tr.say("ERROR", f"websocket: {e!r}")
    finally:
        await h.remove_viewer(viewer)  # ends their call, if they had it
        writer.cancel()


def serve() -> None:
    cfg = Config.from_env()
    # 0.0.0.0 = accept connections from other machines too (needed inside a container).
    uvicorn.run(app, host="0.0.0.0", port=cfg.port, log_level="info")
