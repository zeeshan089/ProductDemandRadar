"""Shared test fixtures.

:func:`make_settings` builds a :class:`~pdradar.config.Settings` by hand
rather than calling ``load_settings()``. That matters: ``load_settings()``
reads the process environment, so on a developer machine with real API keys
exported, a test could quietly make live requests. Nothing here is
configured, so every source reports "skipped" and no socket is opened.
"""

from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path

from pdradar.config import (
    SOURCE_AMAZON,
    SOURCE_GOOGLE_TRENDS,
    SOURCE_REDDIT,
    SOURCE_YOUTUBE,
    AmazonSettings,
    GoogleTrendsSettings,
    RedditSettings,
    Settings,
    WebSettings,
    YouTubeSettings,
)


def make_settings(data_dir: Path | None = None, **web: object) -> Settings:
    """Fully offline settings rooted at a temporary directory."""
    root = data_dir or Path(tempfile.mkdtemp(prefix="pdr-test-"))
    return Settings(
        data_dir=root,
        log_level="CRITICAL",
        cache_ttl_minutes=0,
        weights={
            SOURCE_GOOGLE_TRENDS: 0.40,
            SOURCE_YOUTUBE: 0.20,
            SOURCE_REDDIT: 0.25,
            SOURCE_AMAZON: 0.15,
        },
        google_trends=GoogleTrendsSettings(enabled=False),
        youtube=YouTubeSettings(api_key=""),
        reddit=RedditSettings(client_id="", client_secret=""),
        amazon=AmazonSettings(enabled=False),
        web=WebSettings(**web),  # type: ignore[arg-type]
    )


def silence_logging(case: unittest.TestCase) -> None:
    """Mute library logging for one test.

    Skipped sources log warnings by design, and a run with nothing
    configured produces several. They are correct in production and pure
    noise in a test report.
    """
    logging.disable(logging.CRITICAL)
    case.addCleanup(logging.disable, logging.NOTSET)
