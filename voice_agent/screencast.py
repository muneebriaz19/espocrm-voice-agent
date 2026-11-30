"""Live view of the headless browser, using Chrome's DevTools screencast.

Chrome sends a JPEG frame only when the page actually changes, and it doesn't send the next
one until the previous frame is acknowledged. Delaying that acknowledgement caps the frame
rate, so a busy page costs at most `fps` JPEG encodes a second and a still page costs nothing.
"""

from __future__ import annotations

import asyncio
import base64
import time
from typing import Any, Callable

from playwright.async_api import CDPSession, Page


class Screencast:
    def __init__(self, page: Page, on_frame: Callable[[bytes], None], *, fps: float = 8,
                 quality: int = 60, size: tuple[int, int] = (1440, 900)):
        self.page = page
        self.on_frame = on_frame
        self.interval = 1 / fps
        self.quality = quality
        self.size = size
        self.last_frame: bytes | None = None  # shown immediately to a visitor who just joined
        self._cdp: CDPSession | None = None
        self._next_ack = 0.0

    @property
    def running(self) -> bool:
        return self._cdp is not None

    async def start(self) -> None:
        if self._cdp:
            return
        cdp = await self.page.context.new_cdp_session(self.page)
        cdp.on("Page.screencastFrame", self._on_frame)
        self._cdp = cdp
        await cdp.send("Page.startScreencast", {
            "format": "jpeg", "quality": self.quality,
            "maxWidth": self.size[0], "maxHeight": self.size[1], "everyNthFrame": 1,
        })

    async def stop(self) -> None:
        cdp, self._cdp = self._cdp, None
        self.last_frame = None  # it would be stale by the time anyone watches again
        if not cdp:
            return
        try:
            await cdp.send("Page.stopScreencast")
            await cdp.detach()
        except Exception:
            pass  # page or browser already closing

    async def _on_frame(self, params: dict[str, Any]) -> None:
        cdp = self._cdp
        if not cdp:
            return
        frame = base64.b64decode(params["data"])
        self.last_frame = frame
        self.on_frame(frame)
        # Space the acks `interval` apart; Chrome waits for them before sending more. Chrome keeps
        # up to two frames in flight, so each frame reserves its ack slot before sleeping.
        now = time.monotonic()
        ack_at = max(now, self._next_ack)
        self._next_ack = ack_at + self.interval
        await asyncio.sleep(ack_at - now)
        try:
            await cdp.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
        except Exception:
            pass
