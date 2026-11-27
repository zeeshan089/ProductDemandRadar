"""Source adapter contract.

Adding a new source (free or paid) means writing one subclass of
:class:`SourceAdapter` and registering it in :mod:`pdradar.sources`. Nothing
else in the pipeline needs to change: ranking, storage and the reports all
work off the generic :class:`~pdradar.models.Signal`.
"""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from ..config import Settings
from ..models import Signal, SourceStatus, utcnow
from ..net import (
    BlockedError,
    HttpClient,
    RateLimitedError,
    ResponseCache,
    SourceUnavailableError,
)

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from ..storage import Storage

log = logging.getLogger(__name__)


class SourceAdapter(ABC):
    """Base class handling status bookkeeping and error containment."""

    #: Stable source id; must match a key in :data:`pdradar.config.ALL_SOURCES`.
    name: str = "unknown"
    #: Minimum seconds between requests for this source.
    min_interval: float = 1.0

    def __init__(
        self,
        settings: Settings,
        storage: "Storage | None" = None,
        geo: str | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        #: Per-run geo override. ``None`` means "use whatever the settings
        #: say", which is what the CLI does; the web app passes an explicit
        #: scope ("" for worldwide, "US", "US-CA", ...) so one process can
        #: serve several regions without mutating shared settings.
        self.geo = geo
        self.client = HttpClient(
            self.name,
            min_interval=self.min_interval,
            cache=ResponseCache(settings.cache_dir, settings.cache_ttl_minutes),
            headers=self.default_headers(),
        )
        self._notes: list[str] = []

    # -- hooks subclasses may override --------------------------------------
    def default_headers(self) -> dict[str, str]:
        """Extra headers merged into the session (auth, Accept, ...)."""
        return {}

    @property
    def is_configured(self) -> bool:
        """Whether this source has the credentials/toggles it needs."""
        return self.settings.source_settings(self.name).is_configured

    def missing_config_hint(self) -> str:
        """Message shown when the source is skipped for lack of config."""
        return "not configured"

    def note(self, message: str) -> None:
        """Record a non-fatal problem, surfaced as a 'degraded' detail."""
        log.warning("%s: %s", self.name, message)
        self._notes.append(message)

    # -- geo ----------------------------------------------------------------
    @property
    def effective_geo(self) -> str:
        """Geo scope for this run: the override if set, else the settings."""
        if self.geo is not None:
            return self.geo
        return self.settings.google_trends.geo

    @property
    def country_code(self) -> str:
        """Two-letter country of :attr:`effective_geo` ("" when worldwide).

        ``"US-CA"`` and ``"US"`` both yield ``"US"``, which is the granularity
        sources other than Google Trends can actually work with.
        """
        return self.effective_geo.split("-", 1)[0].upper()

    # -- required ----------------------------------------------------------
    @abstractmethod
    def fetch(self, topics: list[str], days: int) -> list[Signal]:
        """Fetch signals for ``topics`` over the trailing ``days`` window."""

    def discover(self, days: int) -> list[str]:
        """Propose trending candidate topics. Override where supported."""
        return []

    # -- orchestration ------------------------------------------------------
    def run(self, topics: list[str], days: int) -> tuple[list[Signal], SourceStatus]:
        """Execute :meth:`fetch` with full error containment.

        A source can fail, be blocked, be rate limited or return nothing, and
        the run still completes -- the failure is reported as a status instead
        of an exception.
        """
        started = time.monotonic()

        if not self.is_configured:
            return [], SourceStatus(
                source=self.name, state="skipped", detail=self.missing_config_hint()
            )

        signals: list[Signal] = []
        state = "ok"
        detail = ""
        try:
            signals = self.fetch(topics, days) or []
        except (RateLimitedError, BlockedError) as exc:
            state = "degraded" if signals else "failed"
            detail = str(exc)
            log.warning("%s: throttled/blocked: %s", self.name, exc)
        except SourceUnavailableError as exc:
            state = "failed"
            detail = str(exc)
            log.error("%s: unavailable: %s", self.name, exc)
        except Exception as exc:  # unexpected: log loudly, keep the run alive
            state = "failed"
            detail = f"{type(exc).__name__}: {exc}"
            log.exception("%s: unexpected error", self.name)

        if state == "ok" and self._notes:
            state = "degraded"
            detail = "; ".join(self._notes[:3])
        if state == "ok" and not signals:
            state = "degraded"
            detail = detail or "no data returned"

        return signals, SourceStatus(
            source=self.name,
            state=state,
            detail=detail,
            signals=len(signals),
            requests=self.client.request_count,
            elapsed_seconds=time.monotonic() - started,
        )

    def close(self) -> None:
        self.client.close()

    # -- helpers for subclasses --------------------------------------------
    @staticmethod
    def now() -> "object":
        return utcnow()
