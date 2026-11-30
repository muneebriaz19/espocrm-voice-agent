import argparse
import asyncio
import sys

from .config import Config


def main() -> None:
    ap = argparse.ArgumentParser(prog="voice_agent", description="Voice guide that operates the EspoCRM demo.")
    ap.add_argument("--serve", action="store_true",
                    help="hosted mode: web server with a headless browser (settings from env vars)")
    ap.add_argument("--selftest", action="store_true", help="drive the contact workflow without voice/LLM")
    ap.add_argument("--headless", action="store_true", help="selftest only: run without a window")
    ap.add_argument("--model", help="realtime model (default from REALTIME_MODEL or gpt-realtime-2.1)")
    ap.add_argument("--voice", help="voice name, e.g. marin, cedar")
    ap.add_argument("--url", help="EspoCRM base URL")
    a = ap.parse_args()

    cfg = Config.from_env()
    cfg.model = a.model or cfg.model
    cfg.voice = a.voice or cfg.voice
    cfg.espo_url = a.url or cfg.espo_url

    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    try:
        if a.serve:
            if not cfg.openai_api_key:
                print("Warning: OPENAI_API_KEY is not set. The live view works, voice will not.")
            from .server import serve
            serve()
            return
        if a.selftest:
            from .selftest import run_selftest
            sys.exit(asyncio.run(run_selftest(cfg, headless=a.headless)))
        if not cfg.openai_api_key:
            print("OPENAI_API_KEY is not set. Copy .env.example to .env and add your key.")
            sys.exit(1)
        from .app import run
        asyncio.run(run(cfg))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
