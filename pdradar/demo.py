"""Synthetic demo run.

Purpose: let anyone verify the install, the ranking maths and both reports
without a single API key or network call -- and give the README reproducible
example output.

The data is fabricated but shaped like the real thing: plausible daily curves
per source, a surging product, a cooling one, partial source coverage, and one
deliberately failed source so the degraded-state rendering is exercised too.

Demo data is written to ``data/demo.db`` so it never contaminates real history.
"""

from __future__ import annotations

import logging
import math
import random
import uuid
from datetime import date, timedelta

from .config import (
    SOURCE_AMAZON,
    SOURCE_GOOGLE_TRENDS,
    SOURCE_REDDIT,
    SOURCE_YOUTUBE,
    Settings,
)
from .models import (
    METRIC_MENTION_VOLUME,
    METRIC_SALES_RANK_DELTA,
    METRIC_SEARCH_INTEREST,
    METRIC_VIEW_VELOCITY,
    RunResult,
    Signal,
    SourceStatus,
    TimePoint,
    utcnow,
)
from .normalize import display_name, topic_key
from .ranking import rank_topics
from .storage import Storage

log = logging.getLogger(__name__)

# (topic, base level 0-1, trend slope, sources it appears in)
_DEMO_TOPICS: list[tuple[str, float, float, tuple[str, ...]]] = [
    ("smart ring", 0.62, 0.9, (SOURCE_GOOGLE_TRENDS, SOURCE_YOUTUBE, SOURCE_REDDIT, SOURCE_AMAZON)),
    ("air fryer", 0.80, 0.1, (SOURCE_GOOGLE_TRENDS, SOURCE_YOUTUBE, SOURCE_AMAZON)),
    ("wireless earbuds", 0.74, -0.05, (SOURCE_GOOGLE_TRENDS, SOURCE_YOUTUBE, SOURCE_REDDIT, SOURCE_AMAZON)),
    ("portable projector", 0.45, 0.55, (SOURCE_GOOGLE_TRENDS, SOURCE_YOUTUBE, SOURCE_REDDIT)),
    ("standing desk", 0.52, -0.3, (SOURCE_GOOGLE_TRENDS, SOURCE_REDDIT, SOURCE_AMAZON)),
    ("robot vacuum", 0.58, 0.2, (SOURCE_GOOGLE_TRENDS, SOURCE_YOUTUBE, SOURCE_AMAZON)),
    ("mechanical keyboard", 0.40, 0.05, (SOURCE_GOOGLE_TRENDS, SOURCE_REDDIT)),
    ("electric toothbrush", 0.33, -0.45, (SOURCE_GOOGLE_TRENDS, SOURCE_AMAZON)),
    ("espresso machine", 0.49, 0.35, (SOURCE_GOOGLE_TRENDS, SOURCE_YOUTUBE, SOURCE_REDDIT)),
    ("blackout curtains", 0.28, 0.75, (SOURCE_GOOGLE_TRENDS, SOURCE_AMAZON)),
]

# Roughly the magnitude each source reports in, so scaling is exercised
# across genuinely different units.
_SOURCE_SCALE: dict[str, float] = {
    SOURCE_GOOGLE_TRENDS: 100.0,      # 0-100 index
    SOURCE_YOUTUBE: 180_000.0,        # views/day
    SOURCE_REDDIT: 900.0,             # engagement points
    SOURCE_AMAZON: 60.0,              # placement score
}

_EVIDENCE_TEMPLATES: dict[str, list[tuple[str, str, str]]] = {
    SOURCE_REDDIT: [
        ("Finally tried a {topic} after months of lurking - honest thoughts",
         "https://reddit.com/r/gadgets", "r/gadgets - 2,140 upvotes, 318 comments"),
        ("Is the hype around {topic} justified in 2025?",
         "https://reddit.com/r/BuyItForLife", "r/BuyItForLife - 870 upvotes, 245 comments"),
    ],
    SOURCE_YOUTUBE: [
        ("{topic} - 30 days later, what nobody tells you",
         "https://www.youtube.com/watch?v=demo1", "412,880 views - 58,983/day"),
        ("I tested 7 {topic} models so you don't have to",
         "https://www.youtube.com/watch?v=demo2", "188,204 views - 26,886/day"),
    ],
    SOURCE_AMAZON: [
        ("{topic} - Movers & Shakers pick",
         "https://www.amazon.com/gp/movers-and-shakers/electronics",
         "Movers & Shakers #4 - +312% rank jump"),
    ],
}

_RELATED_TEMPLATES = [
    "best {topic} 2025",
    "{topic} review",
    "cheap {topic}",
    "{topic} vs alternatives",
    "is {topic} worth it",
]


def _curve(
    days: int,
    base: float,
    slope: float,
    scale: float,
    rng: random.Random,
    cap: float | None = None,
) -> list[TimePoint]:
    """Build a plausible daily series: trend + weekly seasonality + noise.

    Args:
        cap: hard ceiling on the value. Google Trends never exceeds 100, so
            its synthetic curve must not either.
    """
    today = date.today()
    points: list[TimePoint] = []
    for offset in range(days, 0, -1):
        progress = 1.0 - offset / days
        trend = base * (1.0 + slope * progress)
        weekly = 1.0 + 0.09 * math.sin(offset / 7.0 * 2 * math.pi)  # weekend bumps
        noise = rng.uniform(0.92, 1.08)
        value = max(0.0, trend * weekly * noise * scale)
        if cap is not None:
            value = min(value, cap)
        points.append(TimePoint(point_date=today - timedelta(days=offset), value=round(value, 2)))
    return points


def build_demo_signals(days: int = 45, seed: int = 7, drift: float = 0.0) -> list[Signal]:
    """Generate a deterministic set of synthetic signals across all sources.

    Args:
        days: length of each generated curve.
        seed: RNG seed; changing it changes the noise.
        drift: how much each topic's level may wander (0 = none). Used to make
            successive demo runs reorder, so rank deltas are non-trivial.
    """
    rng = random.Random(seed)
    signals: list[Signal] = []

    for topic, base, slope, sources in _DEMO_TOPICS:
        # Per-topic drift, drawn once so every source moves together -- the
        # same way a genuinely rising product rises everywhere at once.
        if drift:
            shift = rng.uniform(-drift, drift)
            base = max(0.08, base * (1.0 + shift))
            slope = slope + shift * 1.5

        for source in sources:
            scale = _SOURCE_SCALE[source]
            series = _curve(
                days,
                base,
                slope,
                scale,
                rng,
                cap=100.0 if source == SOURCE_GOOGLE_TRENDS else None,
            )
            recent = [p.value for p in series[-7:]]
            level = sum(recent) / len(recent)

            extra: dict[str, object] = {"demo": True}
            if source == SOURCE_GOOGLE_TRENDS:
                extra["related_queries"] = [t.format(topic=topic) for t in _RELATED_TEMPLATES]
                extra["top_rising_growth_pct"] = round(max(slope, 0.0) * 400, 0) or None
                extra["geo"] = "US"
            if source in _EVIDENCE_TEMPLATES:
                extra["evidence"] = [
                    {
                        "title": title.format(topic=topic),
                        "url": url,
                        "detail": detail,
                    }
                    for title, url, detail in _EVIDENCE_TEMPLATES[source]
                ]

            metric = {
                SOURCE_GOOGLE_TRENDS: METRIC_SEARCH_INTEREST,
                SOURCE_YOUTUBE: METRIC_VIEW_VELOCITY,
                SOURCE_REDDIT: METRIC_MENTION_VOLUME,
                SOURCE_AMAZON: METRIC_SALES_RANK_DELTA,
            }[source]

            signals.append(
                Signal(
                    topic=display_name(topic),
                    topic_key=topic_key(topic),
                    source=source,
                    metric=metric,
                    value=level,
                    raw_value=series[-1].value,
                    seed=topic,
                    series=series,
                    extra=extra,
                )
            )
    return signals


def run_demo(
    settings: Settings, *, days: int = 45, runs: int = 3
) -> tuple[RunResult, Storage]:
    """Populate ``data/demo.db`` with ``runs`` synthetic runs and return the last.

    Multiple runs are simulated so rank deltas and the score-history chart have
    something real to show -- exactly what a user sees after a few days of
    scheduled runs.
    """
    settings.ensure_dirs()
    storage = Storage(settings.data_dir / "demo.db")

    run: RunResult | None = None
    for index in range(runs):
        # Earlier runs drift further from the final state, so the leaderboard
        # genuinely reorders between runs.
        remaining = runs - index - 1
        signals = build_demo_signals(
            days=days, seed=7 + index * 13, drift=0.22 * remaining
        )
        started = utcnow() - timedelta(days=(runs - index - 1))

        run = RunResult(
            run_id=f"demo{uuid.uuid4().hex[:8]}",
            mode="demo",
            seeds=[topic for topic, _, _, _ in _DEMO_TOPICS],
            days=days,
            started_at=started,
            statuses=[
                SourceStatus(SOURCE_GOOGLE_TRENDS, "ok", "", 10, 12, 8.4),
                SourceStatus(SOURCE_YOUTUBE, "ok", "", 6, 14, 3.1),
                SourceStatus(
                    SOURCE_REDDIT, "degraded",
                    "search failed for 'blackout curtains': rate limited after retries",
                    6, 9, 5.6,
                ),
                SourceStatus(
                    SOURCE_AMAZON, "degraded",
                    "anti-bot page returned for movers-and-shakers/beauty", 6, 7, 21.0,
                ),
            ],
        )
        storage.start_run(run)
        storage.save_signals(run.run_id, signals)

        history = {
            key: [value for _, value in storage.composite_history(key, limit=30)]
            for key in {s.topic_key for s in signals}
        }
        run.signals = signals
        run.scores = rank_topics(
            signals,
            settings,
            history=history,
            previous_ranks=storage.previous_ranks(run.run_id),
        )
        storage.save_scores(run.run_id, run.scores)
        run.finished_at = started + timedelta(seconds=38)
        storage.finish_run(run)

    assert run is not None  # runs >= 1 guaranteed by the caller
    log.info("demo: generated %d runs in %s", runs, storage.db_path)
    return run, storage
