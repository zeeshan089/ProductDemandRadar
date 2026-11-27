"""Core data structures shared by fetchers, storage, ranking and reporting.

Everything that crosses a module boundary is one of these dataclasses, which
keeps the sources decoupled from both the database schema and the charts.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

# --- metric vocabulary -------------------------------------------------------
# Open-ended by design: a new source may introduce a new metric name without
# touching the ranking code, which treats metrics generically.
METRIC_SEARCH_INTEREST = "search_interest"  # Google Trends 0-100 index
METRIC_VIEW_VELOCITY = "view_velocity"      # YouTube views/day on fresh uploads
METRIC_MENTION_VOLUME = "mention_volume"    # Reddit engagement-weighted mentions
METRIC_SALES_RANK_DELTA = "sales_rank_delta"  # Amazon Movers & Shakers jump

# --- trend direction buckets -------------------------------------------------
DIRECTION_SURGING = "surging"
DIRECTION_RISING = "rising"
DIRECTION_STEADY = "steady"
DIRECTION_COOLING = "cooling"
DIRECTION_FALLING = "falling"

DIRECTION_ICONS: dict[str, str] = {
    DIRECTION_SURGING: "^^",
    DIRECTION_RISING: "^",
    DIRECTION_STEADY: "=",
    DIRECTION_COOLING: "v",
    DIRECTION_FALLING: "vv",
}

DIRECTION_COLORS: dict[str, str] = {
    DIRECTION_SURGING: "#00e58a",
    DIRECTION_RISING: "#7ddf9a",
    DIRECTION_STEADY: "#9aa4b2",
    DIRECTION_COOLING: "#ffa45c",
    DIRECTION_FALLING: "#ff5c7a",
}


def utcnow() -> datetime:
    """Timezone-aware UTC now (naive datetimes cause subtle storage bugs)."""
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class Signal:
    """One observation about one topic from one source.

    A signal is deliberately small and flat so any source can emit it, and so
    it maps 1:1 onto a row in the ``signals`` table.
    """

    topic: str                      # display name as the source reported it
    topic_key: str                  # canonical key, filled by the normalizer
    source: str
    metric: str
    value: float                    # comparable-ish number within this source
    raw_value: float | None = None  # pre-transform value, for auditing
    seed: str | None = None         # seed keyword that produced this signal
    captured_at: datetime = field(default_factory=utcnow)
    series: list[TimePoint] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def extra_json(self) -> str:
        """Serialize :attr:`extra` for storage, never raising on odd types."""
        return json.dumps(self.extra, default=str, ensure_ascii=False)


@dataclass(slots=True)
class TimePoint:
    """A single point on a topic's trend curve."""

    point_date: date
    value: float


@dataclass(slots=True)
class SourceStatus:
    """Outcome of one source during a run, surfaced in both reports."""

    source: str
    state: str          # "ok" | "degraded" | "failed" | "skipped"
    detail: str = ""
    signals: int = 0
    requests: int = 0
    elapsed_seconds: float = 0.0

    @property
    def is_usable(self) -> bool:
        return self.state in {"ok", "degraded"}


@dataclass(slots=True)
class TopicScore:
    """Final ranked verdict for a topic in a given run."""

    topic_key: str
    display_name: str
    composite: float                                   # 0-100
    momentum: float                                    # fractional change, 0.35 == +35%
    direction: str
    rank: int = 0
    rank_delta: int | None = None                      # vs previous run; None == new
    confidence: float = 0.0                            # 0-1, cross-source agreement
    source_scores: dict[str, float] = field(default_factory=dict)
    source_breakdown: dict[str, float] = field(default_factory=dict)  # weighted parts
    sparkline: list[float] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    related_queries: list[str] = field(default_factory=list)

    @property
    def momentum_pct(self) -> float:
        return self.momentum * 100.0

    @property
    def is_new(self) -> bool:
        return self.rank_delta is None


@dataclass(slots=True)
class Evidence:
    """A human-readable receipt behind a score (a post, video or listing)."""

    source: str
    title: str
    url: str = ""
    detail: str = ""


@dataclass(slots=True)
class RunResult:
    """Everything produced by one pipeline execution."""

    run_id: str
    mode: str                                          # "keywords" | "discover"
    seeds: list[str]
    days: int
    started_at: datetime
    finished_at: datetime | None = None
    #: Google Trends geo scope this run was fetched for. "" == worldwide.
    #: Either a 2-letter country code ("US") or an ISO 3166-2 subdivision
    #: ("US-CA"); see :mod:`pdradar.geo` for which subdivisions are usable.
    geo: str = ""
    statuses: list[SourceStatus] = field(default_factory=list)
    signals: list[Signal] = field(default_factory=list)
    scores: list[TopicScore] = field(default_factory=list)

    @property
    def duration_seconds(self) -> float:
        end = self.finished_at or utcnow()
        return (end - self.started_at).total_seconds()

    def status_for(self, source: str) -> SourceStatus | None:
        return next((s for s in self.statuses if s.source == source), None)

    def usable_sources(self) -> list[str]:
        return [s.source for s in self.statuses if s.is_usable and s.signals > 0]
