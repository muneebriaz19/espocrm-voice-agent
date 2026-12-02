from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv


PROVIDERS = ("openai", "gemini")


@dataclass
class Config:
    openai_api_key: str
    provider: str = "openai"  # "openai" (Realtime) or "gemini" (Gemini Live, which has a free tier)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.8-live"
    gemini_voice: str = ""  # empty: the model's default voice
    model: str = "gpt-realtime-2.1"
    voice: str = "marin"
    reasoning_effort: str = "low"
    transcribe_model: str = "gpt-4o-mini-transcribe"
    vad: str = "semantic"  # "semantic" or "server"
    espo_url: str = "https://demo.us.espocrm.com/"
    type_delay_ms: int = 35
    browser_channel: str | None = None  # e.g. "chrome" or "msedge"; default is Playwright's Chromium
    trace_dir: str = "traces"
    # Hosted mode (python -m voice_agent --serve)
    port: int = 8000
    headless: bool = True
    access_code: str = ""
    session_minutes: float = 10  # longest call; the time runs from Start

    @property
    def is_reasoning_model(self) -> bool:
        return self.model.startswith("gpt-realtime-2")

    @property
    def key_name(self) -> str:
        return "GEMINI_API_KEY" if self.provider == "gemini" else "OPENAI_API_KEY"

    @property
    def voice_key(self) -> str:
        """The API key the chosen voice provider needs. Empty: voice is off."""
        return self.gemini_api_key if self.provider == "gemini" else self.openai_api_key

    @classmethod
    def from_env(cls) -> "Config":
        load_dotenv(override=True)  # .env wins over stale system-wide variables
        e = os.environ.get
        provider = e("VOICE_PROVIDER", "openai").strip().lower()
        if provider not in PROVIDERS:
            raise ValueError(f"VOICE_PROVIDER must be one of {', '.join(PROVIDERS)}, not {provider!r}.")
        return cls(
            openai_api_key=e("OPENAI_API_KEY", ""),
            provider=provider,
            gemini_api_key=e("GEMINI_API_KEY", "").strip(),
            gemini_model=e("GEMINI_MODEL", cls.gemini_model),
            gemini_voice=e("GEMINI_VOICE", cls.gemini_voice),
            model=e("REALTIME_MODEL", cls.model),
            voice=e("REALTIME_VOICE", cls.voice),
            reasoning_effort=e("REASONING_EFFORT", cls.reasoning_effort),
            transcribe_model=e("TRANSCRIBE_MODEL", cls.transcribe_model),
            vad=e("VAD", cls.vad),
            espo_url=e("ESPO_URL", cls.espo_url),
            type_delay_ms=int(e("TYPE_DELAY_MS", str(cls.type_delay_ms))),
            browser_channel=e("BROWSER_CHANNEL") or None,
            trace_dir=e("TRACE_DIR", cls.trace_dir),
            port=int(e("PORT", str(cls.port))),
            headless=e("HEADLESS", "true").strip().lower() not in ("0", "false", "no", "off"),
            access_code=e("ACCESS_CODE", "").strip(),
            session_minutes=float(e("SESSION_MINUTES", str(cls.session_minutes))),
        )
