"""Logging configuration.

Console logging goes through ``rich`` so it lines up visually with the report,
and a plain rotating-ish file log is kept for unattended/cron runs.
"""

from __future__ import annotations

import logging
from pathlib import Path

from rich.console import Console
from rich.logging import RichHandler

_CONSOLE = Console(stderr=True)


def get_console() -> Console:
    """Shared stderr console, so logs never corrupt piped report output."""
    return _CONSOLE


def setup_logging(level: str = "INFO", log_file: Path | None = None) -> logging.Logger:
    """Configure root logging once and return the package logger.

    Args:
        level: log level name, e.g. ``"DEBUG"``.
        log_file: optional path for a persistent plain-text log.
    """
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    # Reconfiguring (e.g. in tests) should not stack duplicate handlers.
    for handler in list(root.handlers):
        root.removeHandler(handler)

    console_handler = RichHandler(
        console=_CONSOLE,
        rich_tracebacks=True,
        show_path=False,
        markup=False,
        log_time_format="%H:%M:%S",
    )
    console_handler.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(console_handler)

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
        )
        root.addHandler(file_handler)

    # Third-party HTTP chatter at DEBUG is overwhelming and rarely useful.
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("charset_normalizer").setLevel(logging.WARNING)

    return logging.getLogger("pdradar")
