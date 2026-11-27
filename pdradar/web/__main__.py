"""``python -m pdradar.web`` -- start the server with uvicorn.

A thin wrapper so the app can be launched without remembering the uvicorn
incantation. ``uvicorn webapp:app`` remains equivalent.
"""

from __future__ import annotations

import argparse

import uvicorn

from ..config import load_settings


def main(argv: list[str] | None = None) -> int:
    settings = load_settings()
    parser = argparse.ArgumentParser(
        prog="python -m pdradar.web",
        description="Serve the Product Demand Radar dashboard.",
    )
    parser.add_argument("--host", default=settings.web.host, help="bind address")
    parser.add_argument("--port", type=int, default=settings.web.port, help="bind port")
    parser.add_argument(
        "--reload", action="store_true", help="auto-reload on code changes (development)"
    )
    args = parser.parse_args(argv)

    uvicorn.run(
        "webapp:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level=settings.log_level.lower(),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
