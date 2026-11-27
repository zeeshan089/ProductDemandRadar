"""Source registry.

To add a source (including a paid one later): implement a
:class:`~pdradar.sources.base.SourceAdapter` subclass, import it here and add
it to :data:`SOURCE_REGISTRY`. Give it a weight in ``.env`` and it immediately
participates in ranking and both reports.
"""

from __future__ import annotations

from ..config import (
    SOURCE_AMAZON,
    SOURCE_GOOGLE_TRENDS,
    SOURCE_REDDIT,
    SOURCE_YOUTUBE,
    Settings,
)
from .amazon import AmazonSource
from .base import SourceAdapter
from .google_trends import GoogleTrendsSource
from .reddit import RedditSource
from .youtube import YouTubeSource

SOURCE_REGISTRY: dict[str, type[SourceAdapter]] = {
    SOURCE_GOOGLE_TRENDS: GoogleTrendsSource,
    SOURCE_YOUTUBE: YouTubeSource,
    SOURCE_REDDIT: RedditSource,
    SOURCE_AMAZON: AmazonSource,
}


def build_sources(
    settings: Settings,
    storage=None,
    only: list[str] | None = None,
    geo: str | None = None,
) -> list[SourceAdapter]:
    """Instantiate the requested adapters in registry (priority) order.

    Args:
        settings: runtime configuration.
        storage: optional :class:`~pdradar.storage.Storage` for quota tracking.
        only: restrict to these source names (``--sources`` on the CLI).
        geo: per-call geo override ("" == worldwide). ``None`` leaves each
            adapter on the configured default.
    """
    wanted = set(only) if only else set(SOURCE_REGISTRY)
    return [
        cls(settings, storage, geo=geo)
        for name, cls in SOURCE_REGISTRY.items()
        if name in wanted
    ]


__all__ = [
    "SOURCE_REGISTRY",
    "SourceAdapter",
    "build_sources",
    "GoogleTrendsSource",
    "YouTubeSource",
    "RedditSource",
    "AmazonSource",
]
