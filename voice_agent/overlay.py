"""Python side of the in-page overlay (voice panel, captions, cursor, highlights)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Callable

from playwright.async_api import Page

_STATIC = Path(__file__).parent / "static"
PCM_JS = (_STATIC / "pcm_audio.js").read_text(encoding="utf-8")  # browser audio for the Gemini provider
OVERLAY_JS = PCM_JS + "\n" + (_STATIC / "overlay.js").read_text(encoding="utf-8")

_UI = "m => window.__va && window.__va.ui(m)"


class Overlay:
    """Sends UI updates to the page.

    Fire-and-forget updates (captions, status, steps) go through a queue so they
    keep their order and never block the agent. Pointer moves are awaited
    because the click has to wait for the cursor to arrive.
    """

    def __init__(self, page: Page):
        self.page = page
        self._q: asyncio.Queue[dict] = asyncio.Queue()
        self._pump_task = asyncio.create_task(self._pump())

    def post(self, kind: str, **data: Any) -> None:
        self._q.put_nowait({"kind": kind, **data})

    async def _pump(self) -> None:
        while True:
            msg = await self._q.get()
            try:
                await self.page.evaluate(_UI, msg)
            except Exception:
                pass  # page navigating / closed; UI updates are best effort

    async def _call(self, msg: dict) -> None:
        try:
            await self.page.evaluate(_UI, msg)
        except Exception:
            pass

    async def point(self, box: dict, label: str, *, hold: bool = False) -> None:
        await self._call({"kind": "point", "box": box, "label": label, "hold": hold})
        await asyncio.sleep(0.4)  # let the cursor travel so viewers can follow

    async def click_fx(self) -> None:
        await self._call({"kind": "click_fx"})

    async def pass_through(self, on: bool) -> None:
        """Let clicks pass through the panel while the agent is clicking."""
        await self._call({"kind": "pass_through", "on": on})

    def clear_point(self) -> None:
        self.post("clear_point")

    def status(self, state: str, text: str | None = None) -> None:
        self.post("status", state=state, text=text)

    def close(self) -> None:
        self._pump_task.cancel()


class HostedUI(Overlay):
    """Overlay for hosted mode, with the same interface so espo.py and realtime.py don't change.

    The cursor, highlight and click ripple are still drawn inside the CRM page, because that
    page is what the visitor sees in the stream. Captions, steps and status go to the visitor's
    index.html through `send` (the WebSocket) instead of an in-page panel.
    """

    PAGE_KINDS = {"clear_point"}  # post() kinds that belong to the in-page cursor layer

    def __init__(self, page: Page, send: Callable[[dict], None]):
        super().__init__(page)
        self.send = send

    def post(self, kind: str, **data: Any) -> None:
        if kind in self.PAGE_KINDS:
            super().post(kind, **data)
        else:
            self.send({"kind": kind, **data})

    async def pass_through(self, on: bool) -> None:
        pass  # no panel in the page to click through
