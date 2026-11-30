"""Launches the browser, logs into EspoCRM, injects the overlay and wires up the voice session."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator

import openai
from playwright.async_api import BrowserContext, Page, async_playwright

from .config import Config
from .espo import Espo
from .overlay import OVERLAY_JS, Overlay
from .realtime import VoiceSession
from .trace import Tracer


@asynccontextmanager
async def open_browser(cfg: Config, headless: bool = False, fake_media: bool = False,
                       viewport: dict | None = None,
                       hosted: bool = False) -> AsyncIterator[tuple[BrowserContext, Page]]:
    """Launch Chromium with the overlay injected into every page.

    hosted=True draws only the cursor and highlight in the page. The voice panel lives in the
    visitor's index.html instead. A fixed viewport keeps the streamed picture a stable size.
    """
    args = ["--start-maximized", "--autoplay-policy=no-user-gesture-required"]
    if fake_media:  # tests only: a synthetic microphone so getUserMedia works headless
        args += ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"]
    if viewport is None and headless:
        viewport = {"width": 1440, "height": 900}
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=headless, channel=cfg.browser_channel, args=args, ignore_default_args=["--mute-audio"],
        )
        context = await browser.new_context(
            no_viewport=viewport is None,
            viewport=viewport,
            bypass_csp=True,
            permissions=["microphone"],
        )
        if hosted:
            await context.add_init_script("window.__VA_HOSTED = true;")  # must run before OVERLAY_JS
        await context.add_init_script(OVERLAY_JS)
        page = await context.new_page()
        page.set_default_timeout(10_000)
        try:
            yield context, page
        finally:
            await browser.close()


def _refresh_key(cfg: Config, session: VoiceSession) -> None:
    """Pick up a key added to .env while the app is running."""
    key = Config.from_env().openai_api_key
    if key and key != cfg.openai_api_key:
        cfg.openai_api_key = key
        session.client = openai.AsyncOpenAI(api_key=key)


async def start_app(cfg: Config, context: BrowserContext, page: Page, tracer: Tracer) -> VoiceSession:
    ui = Overlay(page)
    espo = Espo(page, ui, cfg.espo_url, cfg.type_delay_ms)
    session = VoiceSession(cfg, espo, ui, tracer)

    async def bridge(_source: dict, msg: dict) -> dict:
        kind = msg.get("type")
        try:
            if kind == "start_call":
                _refresh_key(cfg, session)
                if not cfg.openai_api_key:
                    return {"error": "OPENAI_API_KEY is not set. Add it to .env and restart."}
                return {"sdp": await session.start(msg["sdp"])}
            if kind == "audio_event":
                session.on_audio_event(msg.get("event") or {})
            elif kind == "rtc_state":
                await session.on_rtc_state(msg.get("state", ""))
            elif kind == "end_call":
                await session.stop("user ended")
            elif kind == "text":
                return await session.send_text(msg.get("text", ""))
            elif kind == "overlay_ready" and session.call_id:
                await session.stop("page reloaded")  # the old WebRTC connection died with the page
            return {"ok": True}
        except openai.AuthenticationError:
            return {"error": "OpenAI rejected the API key (expired or invalid). Update OPENAI_API_KEY in .env."}
        except openai.APIError as e:
            tracer.say("ERROR", f"{kind}: {e!r}")
            return {"error": f"OpenAI error: {e}"}
        except Exception as e:
            tracer.say("ERROR", f"{kind}: {e!r}")
            return {"error": f"{type(e).__name__}: {e}"}

    await context.expose_binding("vaBridge", bridge)
    tracer.say("APP", f"opening {cfg.espo_url}")
    await espo.login()
    return session


async def run(cfg: Config) -> None:
    tracer = Tracer(cfg.trace_dir)
    async with open_browser(cfg) as (context, page):
        session = await start_app(cfg, context, page, tracer)
        tracer.say("APP", "ready. Press Start in the panel (bottom right) and talk. Close the window to quit.")
        tracer.say("APP", f"trace: {tracer.path}")
        closed = asyncio.Event()
        page.on("close", lambda _: closed.set())
        context.on("close", lambda _: closed.set())
        await closed.wait()
        await session.stop("window closed")
        session.ui.close()
