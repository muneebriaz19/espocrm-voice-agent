"""Session trace: one JSONL file per run plus a readable console timeline.

When an interaction goes wrong, the trace answers three questions:
did the agent mishear (user transcript), choose the wrong action (tool call and args),
or misread the screen (tool result and what was on screen)?
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any


class Tracer:
    def __init__(self, directory: str, prefix: str = "session"):
        Path(directory).mkdir(parents=True, exist_ok=True)
        self.path = Path(directory) / f"{prefix}-{datetime.now():%Y%m%d-%H%M%S}.jsonl"
        self._f = self.path.open("a", encoding="utf-8")
        self._t0 = time.monotonic()

    def _t(self) -> float:
        return round(time.monotonic() - self._t0, 2)

    def log(self, kind: str, **data: Any) -> None:
        self._f.write(json.dumps({"t": self._t(), "kind": kind, **data}, ensure_ascii=False, default=str) + "\n")
        self._f.flush()

    def say(self, tag: str, text: str) -> None:
        """Console line + trace record."""
        print(f"[{self._t():7.2f}s] {tag:<10} {text}", flush=True)
        self.log("console", tag=tag, text=text)

    def close(self) -> None:
        self._f.close()
