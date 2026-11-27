"""Pipeline orchestration.

One function, :func:`run_radar`, drives the whole flow: resolve topics (seeds
or discovery), fetch from every configured source, persist, rank, and hand
back a :class:`~pdradar.models.RunResult` for the reporters.

Design rule: nothing here raises because a source misbehaved. Sources report
their own health, and the run always produces whatever was obtainable.
"""

from __future__ import annotations

import logging
import uuid
from collections import Counter

from .config import Settings
from .models import RunResult, Signal, SourceStatus, utcnow
from .normalize import display_name, topic_key
from .ranking import rank_topics
from .sources import build_sources
from .storage import Storage

log = logging.getLogger(__name__)

# Fallback seeds for discover mode when every discovery source comes up empty
# (no keys configured, or all of them blocked). Keeps a first run useful.
FALLBACK_SEEDS: list[str] = [
    "wireless earbuds",
    "air fryer",
    "robot vacuum",
    "standing desk",
    "smart watch",
    "portable projector",
    "electric toothbrush",
    "mechanical keyboard",
]


def _dedupe_topics(topics: list[str], limit: int) -> list[str]:
    """Collapse topics that share a canonical key, keeping the first spelling."""
    seen: set[str] = set()
    out: list[str] = []
    for topic in topics:
        key = topic_key(topic)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(topic)
        if len(out) >= limit:
            break
    return out


def discover_topics(
    settings: Settings,
    storage: Storage,
    days: int,
    limit: int,
    only_sources: list[str] | None = None,
    geo: str | None = None,
) -> tuple[list[str], list[SourceStatus]]:
    """Ask every source what is trending, then keep the best candidates.

    Candidates proposed by more than one source are promoted first: agreement
    between independent sources is the strongest signal we have.

    Args:
        geo: geo scope for discovery ("" == worldwide). ``None`` leaves each
            source on its configured default.

    Returns:
        ``(topics, statuses)`` where statuses records how discovery itself went.
    """
    proposals: Counter[str] = Counter()
    spellings: dict[str, str] = {}
    statuses: list[SourceStatus] = []

    for source in build_sources(settings, storage, only=only_sources, geo=geo):
        if not source.is_configured:
            statuses.append(
                SourceStatus(
                    source=source.name,
                    state="skipped",
                    detail=source.missing_config_hint(),
                )
            )
            source.close()
            continue
        try:
            candidates = source.discover(days)
            statuses.append(
                SourceStatus(
                    source=source.name,
                    state="ok" if candidates else "degraded",
                    detail=f"{len(candidates)} candidates",
                    requests=source.client.request_count,
                )
            )
        except Exception as exc:  # discovery is opportunistic by nature
            log.warning("%s: discovery failed: %s", source.name, exc)
            statuses.append(
                SourceStatus(source=source.name, state="failed", detail=str(exc))
            )
            candidates = []
        finally:
            source.close()

        for candidate in candidates:
            key = topic_key(candidate)
            if not key:
                continue
            proposals[key] += 1
            spellings.setdefault(key, display_name(candidate))

    if not proposals:
        log.warning("discovery found nothing; falling back to default seed list")
        return FALLBACK_SEEDS[:limit], statuses

    # Sort by cross-source agreement, then alphabetically for stable output.
    ranked = sorted(proposals.items(), key=lambda kv: (-kv[1], kv[0]))
    topics = [spellings[key] for key, _ in ranked][:limit]
    log.info("discovery produced %d candidate topics", len(topics))
    return topics, statuses


def run_radar(
    settings: Settings,
    *,
    keywords: list[str] | None = None,
    days: int = 30,
    max_topics: int = 12,
    only_sources: list[str] | None = None,
    geo: str | None = None,
    storage: Storage | None = None,
) -> tuple[RunResult, Storage]:
    """Execute one full radar run.

    Args:
        settings: runtime configuration.
        keywords: seed keywords; when empty, discover mode is used.
        days: trailing window in days.
        max_topics: cap on topics analysed (protects API quotas).
        only_sources: restrict to these sources.
        geo: geo scope for this run -- ``""`` for worldwide, a country code
            such as ``"US"``, or an ISO 3166-2 subdivision such as
            ``"US-CA"``. ``None`` (the CLI default) uses
            ``GOOGLE_TRENDS_GEO``. The scope is recorded on the run so
            snapshots for different regions stay separate.
        storage: reuse an open database handle instead of opening one.

    Returns:
        ``(run, storage)``. The caller owns closing ``storage`` -- the
        reporters need it open to read history.
    """
    settings.ensure_dirs()
    storage = storage or Storage(settings.db_path)

    # Resolve the scope once, up front: everything downstream (the adapters,
    # the run row, the history lookups) must agree on a single value.
    effective_geo = settings.google_trends.geo if geo is None else geo

    mode = "keywords" if keywords else "discover"
    run = RunResult(
        run_id=uuid.uuid4().hex[:12],
        mode=mode,
        seeds=list(keywords or []),
        days=days,
        started_at=utcnow(),
        geo=effective_geo,
    )
    storage.start_run(run)
    log.info(
        "run %s starting (mode=%s, days=%d, geo=%s)",
        run.run_id, mode, days, effective_geo or "worldwide",
    )

    discovery_statuses: list[SourceStatus] = []
    if mode == "discover":
        topics, discovery_statuses = discover_topics(
            settings,
            storage,
            days,
            max_topics,
            only_sources=only_sources,
            geo=effective_geo,
        )
        run.seeds = topics
    else:
        topics = keywords or []

    topics = _dedupe_topics(topics, max_topics)
    if not topics:
        log.error("no topics to analyse")
        run.finished_at = utcnow()
        storage.finish_run(run)
        return run, storage

    log.info("analysing %d topics: %s", len(topics), ", ".join(topics))

    # -- fetch ---------------------------------------------------------------
    all_signals: list[Signal] = []
    for source in build_sources(settings, storage, only=only_sources, geo=effective_geo):
        log.info("fetching from %s ...", source.name)
        signals, status = source.run(topics, days)
        source.close()

        # Fold in how discovery went for the same source, so the report shows
        # one row per source rather than two.
        discovery_status = next(
            (s for s in discovery_statuses if s.source == source.name), None
        )
        if discovery_status is not None:
            status.requests += discovery_status.requests
            if discovery_status.state in {"failed", "degraded"} and status.state == "ok":
                status.state = "degraded"
                status.detail = f"discovery: {discovery_status.detail}"

        run.statuses.append(status)
        # Persist immediately: a later source crashing must not lose this data.
        if signals:
            storage.save_signals(run.run_id, signals, geo=effective_geo)
            all_signals.extend(signals)
        log.info(
            "%s: %s (%d signals, %d requests, %.1fs)",
            source.name, status.state, status.signals, status.requests,
            status.elapsed_seconds,
        )

    run.signals = all_signals

    # -- rank ----------------------------------------------------------------
    # History and rank deltas are read within this run's geo scope, so a
    # regional snapshot is never compared against the worldwide one.
    history = {
        key: [
            value
            for _, value in storage.composite_history(key, limit=30, geo=effective_geo)
        ]
        for key in {s.topic_key for s in all_signals}
    }
    run.scores = rank_topics(
        all_signals,
        settings,
        history=history,
        previous_ranks=storage.previous_ranks(run.run_id, geo=effective_geo),
    )
    storage.save_scores(run.run_id, run.scores)

    run.finished_at = utcnow()
    storage.finish_run(run)
    log.info(
        "run %s complete: %d topics scored in %.1fs",
        run.run_id, len(run.scores), run.duration_seconds,
    )
    return run, storage
