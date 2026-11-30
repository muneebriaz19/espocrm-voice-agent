"""Hosted mode: the agent's browser runs headless on a server and visitors watch it on a web page.

`python -m voice_agent --serve` starts this. The visitor opens index.html?code=..., which shows a
live, view-only stream of the headless browser next to the voice controls, captions and steps.
Local mode (`python -m voice_agent`) is unchanged and still opens a visible browser window.

The agent code (espo.py, tools.py, realtime.py) doesn't know which mode it runs in. It talks to
a UI object, and hosted mode passes HostedUI, which sends captions and steps over the WebSocket.

Safety and cost: an access code guards every endpoint except /health, only one visitor is let in
at a time, a visit lasts at most SESSION_MINUTES, and when a visit ends the call is hung up and
the CRM page is reset so the next visitor starts clean.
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

from .app import open_browser
from .config import Config
from .espo import Espo
from .overlay import HostedUI
from .realtime import VoiceSession
from .screencast import Screencast
from .trace import Tracer

INDEX_HTML = Path(__file__).parent / "static" / "index.html"
VIEWPORT = {"width": 1440, "height": 900}  # same layout the selftest verifies headless

# WebSocket close codes the page understands (4000-4999 are free for applications to use).
CLOSE_BAD_CODE = 4401  # access code missing or wrong
CLOSE_TIME_UP = 4408   # the visit reached its time limit
CLOSE_BUSY = 4409      # someone else is using the demo

DENIED_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Access code needed</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0d1016;color:#e7e9ee;
font:15px/1.5 Inter,"Segoe UI",system-ui,sans-serif;padding:16px}</style></head>
<body><p>This demo needs an access code. Please use the full link you were given.</p></body></html>"""


class Viewer:
    """One visitor's WebSocket connection.

    A single writer task does all the sending, so messages never interleave. JSON messages are
    queued in order, but only the newest screen frame is kept: a slow connection skips frames
    instead of falling further and further behind the live page.
    """

    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.token = secrets.token_urlsafe(16)  # proves to /session that a call request comes from this tab
        self.ending = False
        self._msgs: deque[str] = deque()
        self._frame: bytes | None = None
        self._close: tuple[int, str] | None = None
        self._wake = asyncio.Event()

    def send_json(self, msg: dict) -> None:
        self._msgs.append(json.dumps(msg, ensure_ascii=False))
        self._wake.set()

    def send_frame(self, jpeg: bytes) -> None:
        self._frame = jpeg  # replaces an unsent older frame
        self._wake.set()

    def close(self, code: int, reason: str) -> None:
        """Close the connection after everything already queued has been sent."""
        self._close = (code, reason)
        self._wake.set()

    async def run_writer(self) -> None:
        try:
            while True:
                await self._wake.wait()
                self._wake.clear()
                while self._msgs:
                    await self.ws.send_text(self._msgs.popleft())
                if self._close:
                    await self.ws.close(*self._close)
                    return
                if self._frame is not None:
                    frame, self._frame = self._frame, None
                    await self.ws.send_bytes(frame)
        except (RuntimeError, OSError):
            pass  # the visitor's connection is already gone


class Hosted:
    """Server-wide state: the one browser page, the CRM driver, the voice session and the visitor.

    Only one visitor (the "owner") is let in at a time, because there is one browser and one
    agent. A visit ends when the visitor leaves, when the time limit is reached, or when the
    server stops.
    """

    def __init__(self, cfg: Config, page: Page, tracer: Tracer, access_code: str):
        self.cfg = cfg
        self.page = page
        self.tr = tracer
        self.access_code = access_code
        self.ui = HostedUI(page, self.broadcast)
        self.espo = Espo(page, self.ui, cfg.espo_url, cfg.type_delay_ms)
        self.session = VoiceSession(cfg, self.espo, self.ui, tracer)
        self.screencast = Screencast(page, self._on_frame, size=(VIEWPORT["width"], VIEWPORT["height"]))
        self.ready = False
        self.owner: Viewer | None = None
        self._join_lock = asyncio.Lock()
        self._timer: asyncio.Task | None = None
        self._boot_task: asyncio.Task | None = None
        self._visit_tracer: Tracer | None = None
        self._tasks: set[asyncio.Task] = set()

    # ---------------------------------------------------------------- access

    def code_ok(self, code: str | None) -> bool:
        # compare_digest takes the same time however much of the guess is right, so response
        # timing doesn't reveal the code bit by bit.
        return bool(code) and secrets.compare_digest(code.encode(), self.access_code.encode())

    def token_ok(self, token: str | None) -> bool:
        v = self.owner
        return bool(v and not v.ending and token) and secrets.compare_digest(token.encode(), v.token.encode())

    # ---------------------------------------------------------------- the visit

    async def join(self, v: Viewer) -> bool:
        """Give the visitor the slot if it is free. Returns False if someone else holds it."""
        async with self._join_lock:
            if not await self._wait_for_free_slot():
                return False
            self.owner = v
        self._visit_tracer = Tracer(self.cfg.trace_dir)
        self.session.tr = self._visit_tracer
        self.tr.say("VISIT", f"started (limit {self.cfg.session_minutes:g} min, trace: {self._visit_tracer.path})")
        self._timer = asyncio.create_task(self._time_limit(v))
        v.send_json({"kind": "hello", "ready": self.ready, "voice": bool(self.cfg.openai_api_key),
                     "token": v.token, "seconds_left": round(self.cfg.session_minutes * 60)})
        await self.screencast.start()  # stream only while someone is watching
        return True

    async def _wait_for_free_slot(self) -> bool:
        # A visitor who reloads the page arrives while their old visit is still closing:
        # wait a little for the old connection to drop, and longer while it is being cleaned up.
        grace_end = time.monotonic() + 3
        while self.owner is not None:
            limit = grace_end + 30 if self.owner.ending else grace_end
            if time.monotonic() > limit:
                return False
            await asyncio.sleep(0.2)
        return True

    async def _time_limit(self, v: Viewer) -> None:
        await asyncio.sleep(self.cfg.session_minutes * 60)
        await self.end_visit(v, "time limit", close=(
            CLOSE_TIME_UP, f"The {self.cfg.session_minutes:g}-minute demo session has ended. Thanks for trying it!"))

    async def end_visit(self, v: Viewer, reason: str, close: tuple[int, str] | None = None) -> None:
        """Hang up, reset the CRM for the next visitor and free the slot. Safe to call twice."""
        if self.owner is not v or v.ending:
            return
        v.ending = True
        if close:
            v.close(*close)  # tell the visitor first; the cleanup below takes a few seconds
        if self._timer and self._timer is not asyncio.current_task():
            self._timer.cancel()
        self.tr.say("VISIT", f"ended ({reason})")
        try:
            await self.screencast.stop()
            tool = self.session.tool_task
            await self.session.stop(reason)
            if tool and not tool.done():
                await asyncio.wait([tool], timeout=5)  # let an interrupted CRM action unwind first
            await self._reset_browser()
        finally:
            if self._visit_tracer:
                self._visit_tracer.close()
                self._visit_tracer = None
            self.session.tr = self.tr
            self.owner = None

    async def _reset_browser(self) -> None:
        """Leave the CRM the way a new visitor should find it: no open form or dialog, Home page."""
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

    def broadcast(self, msg: dict) -> None:
        if self.owner:
            self.owner.send_json(msg)

    def _on_frame(self, jpeg: bytes) -> None:
        if self.owner:
            self.owner.send_frame(jpeg)

    async def on_client_message(self, msg: dict) -> None:
        """Messages from index.html. They replace the vaBridge calls of local mode."""
        kind = msg.get("type")
        if kind == "audio_event":
            # Handled right here, in arrival order: these playback events decide when a click may
            # happen, so they must never wait behind a slow message.
            self.session.on_audio_event(msg.get("event") or {})
        elif kind == "rtc_state":
            self._spawn(self.session.on_rtc_state(str(msg.get("state", ""))))
        elif kind == "end_call":
            self._spawn(self.session.stop("user ended"))
        elif kind == "text":
            self._spawn(self._send_text(str(msg.get("text", ""))[:2000]))

    async def _send_text(self, text: str) -> None:
        r = await self.session.send_text(text)  # may wait for a running tool to finish
        if r.get("error"):
            self.broadcast({"kind": "error", "text": r["error"]})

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
                self.broadcast({"kind": "ready"})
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
        tracer.say("SERVER", f"port {cfg.port}, headless={cfg.headless}, "
                             f"visit limit {cfg.session_minutes:g} min, trace: {tracer.path}")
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
    return HTMLResponse(INDEX_HTML.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@app.post("/session")
async def create_session(request: Request) -> Response:
    """Start a voice call. Body: the browser's WebRTC SDP offer. Returns OpenAI's SDP answer.

    The server creates the call with its API key and joins it over the sideband, so the key
    never reaches the browser. Audio then flows directly between the browser and OpenAI.
    """
    h = hosted
    if not h or not h.code_ok(request.query_params.get("code")):
        return JSONResponse({"error": "Access code missing or wrong."}, 403)
    owner = h.owner
    if not h.token_ok(request.headers.get("x-session-token")):
        return JSONResponse({"error": "This tab does not hold the demo session. Reload the page."}, 409)
    if not h.ready:
        return JSONResponse({"error": "The demo browser is still starting. Try again in a moment."}, 503)
    if not h.cfg.openai_api_key:
        return JSONResponse({"error": "The server has no OPENAI_API_KEY, so voice is off."}, 503)
    body = await request.body()
    if len(body) > 50_000 or not body.startswith(b"v=0"):
        return JSONResponse({"error": "Expected a WebRTC SDP offer."}, 400)
    try:
        answer = await h.session.start(body.decode())
    except openai.AuthenticationError:
        return JSONResponse({"error": "OpenAI rejected the server's API key."}, 502)
    except openai.APIError as e:
        h.tr.say("ERROR", f"start call: {e!r}")
        return JSONResponse({"error": f"OpenAI error: {e}"}, 502)
    if h.owner is not owner or owner is None or owner.ending:  # the visit ended while we waited
        await h.session.stop("visit ended")
        return JSONResponse({"error": "The demo session has ended."}, 409)
    return Response(answer, media_type="application/sdp")


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    """One connection per visit. Server to browser: binary = JPEG frame, text = JSON UI event."""
    await ws.accept()  # accept first, so the page can read the close code and reason
    h = hosted
    if h is None:
        await ws.close(code=1013)  # server is shutting down; try again later
        return
    if not h.code_ok(ws.query_params.get("code")):
        await ws.close(CLOSE_BAD_CODE, "This demo needs an access code. Please use the full link you were given.")
        return
    viewer = Viewer(ws)
    if not await h.join(viewer):
        await ws.close(CLOSE_BUSY, "The demo is in use by someone else. Please try again in a few minutes.")
        return
    writer = asyncio.create_task(viewer.run_writer())
    try:
        while True:
            m = await ws.receive()
            if m["type"] == "websocket.disconnect":
                break
            if m.get("text") and not viewer.ending:
                try:
                    msg = json.loads(m["text"])
                except ValueError:
                    continue
                await h.on_client_message(msg)
    except Exception as e:
        if not isinstance(e, RuntimeError):  # RuntimeError = socket already closed
            h.tr.say("ERROR", f"websocket: {e!r}")
    finally:
        await h.end_visit(viewer, "visitor left")
        writer.cancel()  # no-op if it already closed the socket itself


def serve() -> None:
    cfg = Config.from_env()
    # 0.0.0.0 = accept connections from other machines too (needed inside a container).
    uvicorn.run(app, host="0.0.0.0", port=cfg.port, log_level="info")
