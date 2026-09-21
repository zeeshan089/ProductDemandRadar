"""Ranking and aggregation.

The hard problem: Google Trends returns a 0-100 index, YouTube returns views
per day in the millions, Reddit returns engagement points, Amazon returns an
ad-hoc placement score. They cannot be added together as-is.

Approach:

1. **Level** -- within each source, scale values to 0-100 using a
   95th-percentile clamp (robust scaling). One viral outlier then cannot
   squash everything else into the bottom of the range.
2. **Momentum** -- compare the recent half of a topic's own curve against the
   preceding half. Self-relative, so it is unit-free and cross-source safe.
3. **Confidence** -- how many sources independently saw the topic. One source
   is an anecdote; three agreeing sources is a trend.
4. **Composite** -- weighted blend of levels, multiplied by a momentum factor
   and a confidence factor, then normalized so 100 is the hottest topic in the
   run. Weights of missing sources are renormalized away, so a run with three
   live sources is still internally consistent.

Scores are therefore *relative within a run* (the Google Trends convention).
Absolute movement over time is tracked separately via rank deltas and the
stored composite history.
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from statistics import fmean

from .config import Settings
from .models import (
    DIRECTION_COOLING,
    DIRECTION_FALLING,
    DIRECTION_RISING,
    DIRECTION_STEADY,
    DIRECTION_SURGING,
    Evidence,
    Signal,
    TopicScore,
)
from .normalize import display_name

log = logging.getLogger(__name__)

# Momentum thresholds (fractional change) mapped onto direction buckets.
SURGE_THRESHOLD = 0.60
RISE_THRESHOLD = 0.15
COOL_THRESHOLD = -0.15
FALL_THRESHOLD = -0.40

# Momentum multiplier bounds: momentum reshapes the ranking but never lets a
# tiny topic with a +900% blip outrank something genuinely large.
MOMENTUM_FLOOR = 0.70
MOMENTUM_CEILING = 1.60

# Multi-source agreement bonus, applied as 1 + (sources-1) * BONUS.
CONFIDENCE_BONUS = 0.12

# Outlier guard for robust scaling: the scale ceiling never exceeds this
# multiple of the median. Chosen so it only engages for genuinely extreme
# values and leaves normal, well-spread distributions untouched.
OUTLIER_MEDIAN_FACTOR = 5.0

# Shape of the rising-query growth curve (see :func:`growth_to_momentum`).
# Observed real values span roughly +100% to +25,000%, so the scale is set to
# spread that range out rather than saturate inside it. The asymptote is well
# below 1.0 on purpose: this measures a *related query's* growth, not the
# topic's own, so it should never on its own report a topic as surging.
GROWTH_SCALE = 12000.0
GROWTH_ASYMPTOTE = 0.50


def _percentile(values: list[float], fraction: float) -> float:
    """Linear-interpolated percentile of ``values`` (empty-safe)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = fraction * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    weight = position - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def scale_within_source(values: dict[str, float]) -> dict[str, float]:
    """Robust-scale one source's raw values onto 0-100.

    Zero -- not the observed minimum -- is the floor: anchoring to the minimum
    would force the weakest topic in every run to score exactly 0 even when it
    is genuinely popular.

    The ceiling is the *lower* of two bounds:

    * the 95th percentile, which handles the normal case, and
    * ``median * OUTLIER_MEDIAN_FACTOR``, which handles the case the
      percentile cannot.

    The second bound matters because we typically rank only ~10 topics. With
    a handful of values, one viral outlier is 10-25% of the sample, so every
    high percentile interpolates *into* the outlier and the clamp silently
    stops working -- a single video with 1M views/day would push every other
    topic to ~0. The median is immune to that.
    """
    if not values:
        return {}
    numbers = [v for v in values.values() if v is not None]
    ceiling = _percentile(numbers, 0.95)
    mid = _percentile(numbers, 0.50)
    if mid > 0:
        ceiling = min(ceiling, mid * OUTLIER_MEDIAN_FACTOR)
    if ceiling <= 0:
        # Degenerate spread (all zero/equal): everyone present scores the same.
        return {key: 50.0 for key in values}
    return {
        key: max(0.0, min(100.0, value / ceiling * 100.0))
        for key, value in values.items()
    }


def compute_momentum(series: list[float]) -> float:
    """Fractional change between the recent and preceding halves of a curve.

    Returns e.g. ``0.42`` for +42%, and ``0.0`` when momentum is not
    measurable.

    A zero baseline is treated as unmeasurable rather than as infinite growth.
    That case is common and misleading: Google Trends normalizes every term in
    a comparison batch against the batch *leader*, so a lower-volume term
    arrives as mostly zeros with a few 1s. Reporting "+100%" for those would
    fill the momentum column with identical fake surges. Topics in that
    situation get their momentum from Google's rising-related-query growth
    instead, which is a real measurement.
    """
    clean = [v for v in series if v is not None]
    if len(clean) < 4:
        return 0.0
    # Too sparse to say anything: a couple of 1s among zeros is not a trend.
    if sum(1 for v in clean if v > 0) < 4:
        return 0.0

    midpoint = len(clean) // 2
    earlier_mean = fmean(clean[:midpoint])
    recent_mean = fmean(clean[midpoint:])
    if earlier_mean <= 0:
        return 0.0
    return (recent_mean - earlier_mean) / earlier_mean


def classify_direction(momentum: float) -> str:
    """Bucket a momentum value into a human-readable trend direction."""
    if momentum >= SURGE_THRESHOLD:
        return DIRECTION_SURGING
    if momentum >= RISE_THRESHOLD:
        return DIRECTION_RISING
    if momentum <= FALL_THRESHOLD:
        return DIRECTION_FALLING
    if momentum <= COOL_THRESHOLD:
        return DIRECTION_COOLING
    return DIRECTION_STEADY


def _momentum_factor(momentum: float) -> float:
    """Convert momentum into a bounded multiplier on the composite score."""
    return max(MOMENTUM_FLOOR, min(MOMENTUM_CEILING, 1.0 + momentum * 0.5))


def growth_to_momentum(growth_pct: float) -> float:
    """Map a Google "rising query" growth percentage onto a momentum value.

    Google reports these as percentages that range from tens to tens of
    thousands (real observed values: +100%, +10,650%, +24,750%), plus a
    ``Breakout`` sentinel for anything above 5000%. Feeding that in raw, or
    clamping it, both fail: a hard clamp makes every strong riser report the
    *same* saturated momentum, which looks like a bug in the report.

    This saturating curve keeps the ordering intact across the observed range
    while asymptotically approaching -- never reaching --
    :data:`GROWTH_ASYMPTOTE`.
    """
    if growth_pct <= 0:
        return 0.0
    return GROWTH_ASYMPTOTE * (1.0 - math.exp(-growth_pct / GROWTH_SCALE))


def _effective_weights(
    weights: dict[str, float], present: set[str]
) -> dict[str, float]:
    """Renormalize configured weights over the sources that produced data."""
    active = {s: max(0.0, weights.get(s, 0.0)) for s in present}
    total = sum(active.values())
    if total <= 0:
        # No configured weight for these sources: weight them equally.
        return {s: 1.0 / len(present) for s in present} if present else {}
    return {s: w / total for s, w in active.items()}


def _extract_evidence(signals: list[Signal], limit: int = 6) -> list[Evidence]:
    """Pull human-readable receipts out of signal ``extra`` payloads."""
    out: list[Evidence] = []
    for signal in signals:
        for item in signal.extra.get("evidence", []) or []:
            if not isinstance(item, dict) or not item.get("title"):
                continue
            out.append(
                Evidence(
                    source=signal.source,
                    title=str(item.get("title", ""))[:180],
                    url=str(item.get("url", "")),
                    detail=str(item.get("detail", "")),
                )
            )
    # Round-robin across sources so one chatty source cannot own the list.
    by_source: dict[str, list[Evidence]] = defaultdict(list)
    for item in out:
        by_source[item.source].append(item)
    interleaved: list[Evidence] = []
    while len(interleaved) < limit and any(by_source.values()):
        for items in by_source.values():
            if items:
                interleaved.append(items.pop(0))
            if len(interleaved) >= limit:
                break
    return interleaved


def rank_topics(
    signals: list[Signal],
    settings: Settings,
    *,
    history: dict[str, list[float]] | None = None,
    previous_ranks: dict[str, int] | None = None,
) -> list[TopicScore]:
    """Aggregate signals into a ranked list of hot topics.

    Args:
        signals: all signals collected during the run.
        settings: provides the configured per-source weights.
        history: optional ``topic_key -> composite history`` from past runs,
            used as a momentum fallback when a topic has no intraday curve.
        previous_ranks: ``topic_key -> rank`` from the previous run, for deltas.

    Returns:
        Scores sorted best-first, with :attr:`TopicScore.rank` assigned.
    """
    if not signals:
        return []

    history = history or {}
    previous_ranks = previous_ranks or {}

    # Group signals by topic and by source.
    by_topic: dict[str, list[Signal]] = defaultdict(list)
    for signal in signals:
        by_topic[signal.topic_key].append(signal)

    # Robust-scale each source independently.
    raw_by_source: dict[str, dict[str, float]] = defaultdict(dict)
    for topic_key_value, topic_signals in by_topic.items():
        for signal in topic_signals:
            # Multiple signals from one source for one topic: keep the largest.
            current = raw_by_source[signal.source].get(topic_key_value)
            if current is None or signal.value > current:
                raw_by_source[signal.source][topic_key_value] = signal.value
    scaled_by_source = {
        source: scale_within_source(values) for source, values in raw_by_source.items()
    }

    present_sources = {s for s, values in scaled_by_source.items() if values}
    weights = _effective_weights(settings.weights, present_sources)
    log.debug("ranking: effective weights %s", {k: round(v, 3) for k, v in weights.items()})

    scores: list[TopicScore] = []
    for topic_key_value, topic_signals in by_topic.items():
        source_scores = {
            source: scaled_by_source[source][topic_key_value]
            for source in scaled_by_source
            if topic_key_value in scaled_by_source[source]
        }
        if not source_scores:
            continue

        # Weighted level, renormalized over the sources that saw *this* topic
        # so partial coverage is not silently penalized twice (confidence
        # already accounts for it).
        topic_weights = _effective_weights(
            {s: weights.get(s, 0.0) for s in source_scores}, set(source_scores)
        )
        breakdown = {
            source: source_scores[source] * topic_weights.get(source, 0.0)
            for source in source_scores
        }
        level = sum(breakdown.values())

        # Momentum: prefer the richest per-day curve available for this topic,
        # then fall back to cross-run composite history.
        best_series: list[float] = []
        for signal in topic_signals:
            series = [point.value for point in signal.series]
            if len(series) > len(best_series):
                best_series = series
        momentum_series = best_series or history.get(topic_key_value, [])
        momentum = compute_momentum(momentum_series)

        # Google's "rising related query" growth is an explicit acceleration
        # signal, and it is the only momentum available for topics whose own
        # curve is too sparse to measure.
        for signal in topic_signals:
            growth = signal.extra.get("top_rising_growth_pct")
            if isinstance(growth, (int, float)) and growth > 0:
                momentum = max(momentum, growth_to_momentum(float(growth)))
                break

        confidence = len(source_scores) / max(len(present_sources), 1)
        confidence_factor = 1.0 + (len(source_scores) - 1) * CONFIDENCE_BONUS
        # Raw score; normalized against the run's hottest topic further down.
        composite = level * _momentum_factor(momentum) * confidence_factor

        display = next(
            (s.topic for s in topic_signals if s.topic), display_name(topic_key_value)
        )
        related: list[str] = []
        for signal in topic_signals:
            for query in signal.extra.get("related_queries", []) or []:
                if query not in related:
                    related.append(str(query))

        sparkline = momentum_series[-24:] if momentum_series else []

        scores.append(
            TopicScore(
                topic_key=topic_key_value,
                display_name=display,
                composite=composite,
                momentum=round(momentum, 4),
                direction=classify_direction(momentum),
                confidence=round(confidence, 3),
                source_scores={k: round(v, 2) for k, v in source_scores.items()},
                source_breakdown={k: round(v, 2) for k, v in breakdown.items()},
                sparkline=[round(v, 2) for v in sparkline],
                evidence=_extract_evidence(topic_signals),
                related_queries=related[:10],
            )
        )

    # Normalize so 100 == the hottest topic in this run. This is the same
    # convention Google Trends uses for its interest index, it keeps the whole
    # 0-100 range in use, and it avoids a pile-up of topics clamped at 100
    # once the momentum and confidence multipliers are applied.
    peak = max((s.composite for s in scores), default=0.0)
    if peak > 0:
        for score in scores:
            score.composite = round(score.composite / peak * 100.0, 2)

    scores.sort(key=lambda s: (-s.composite, s.display_name.lower()))
    for position, score in enumerate(scores, start=1):
        score.rank = position
        if score.topic_key in previous_ranks:
            # Positive delta == moved up the leaderboard.
            score.rank_delta = previous_ranks[score.topic_key] - position
    return scores


def summarize(scores: list[TopicScore]) -> dict[str, object]:
    """Headline numbers for the dashboard KPI strip."""
    if not scores:
        return {
            "topics": 0,
            "hottest": None,
            "top_riser": None,
            "rising_count": 0,
            "falling_count": 0,
            "avg_score": 0.0,
        }
    risers = [s for s in scores if s.direction in {DIRECTION_SURGING, DIRECTION_RISING}]
    fallers = [s for s in scores if s.direction in {DIRECTION_COOLING, DIRECTION_FALLING}]
    top_riser = max(scores, key=lambda s: s.momentum)
    return {
        "topics": len(scores),
        "hottest": scores[0],
        "top_riser": top_riser if top_riser.momentum > 0 else None,
        "rising_count": len(risers),
        "falling_count": len(fallers),
        "avg_score": round(fmean(s.composite for s in scores), 1),
    }
