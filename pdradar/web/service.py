"""Snapshot cache, refresh scheduling and concurrency control for the web app.

The whole design exists to answer one question safely: *what happens when
fifty people open the page at once?* The answer is that they all get the same
cached HTML instantly, and at most one pipeline run is ever in flight.

Three rules follow from that, and they are the reason this module is not just
"call run_radar() in the request handler":

1. **A page load never fetches.** ``GET /`` renders from an in-memory
   snapshot. A multi-source run takes tens of seconds and hits four rate
   limited services; hanging a browser on that is not an option.
2. **One refresh at a time, globally.** A single :class:`asyncio.Lock`
   serializes every live run, across geos as well as within one. Firing
   worldwide and "near me" runs concurrently would double the request rate
   each source sees from this server's single IP, defeating the per-source
   politeness delays that the adapters carefully implement.
3. **Waiting on the lock is not the same as needing a refresh.** Every
   waiter re-checks the cache after acquiring it, so a queue of simultaneous
   first-visitors produces exactly one fetch, not one each.

The refresh loop is a plain asyncio task rather than a scheduler dependency:
it is a sleep, a call and an exception guard.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ..config import Settings
from ..demo import run_demo
from ..geo import ResolvedLocation
from ..models import RunResult, utcnow
from ..pipeline import run_radar
from ..storage import Storage
from ..viz.dashboard import build_context, build_environment, render_body, render_page

log = logging.getLogger(__name__)

WEB_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
LIVE_PAGE_TEMPLATE = "live.html"

#: Cap on cached regions. Near-me traffic from many countries would otherwise
#: grow this without bound; each entry holds a rendered dashboard.
MAX_CACHED_SNAPSHOTS = 24

WORLDWIDE_LABEL = "Worldwide"

REDDIT_GLOBAL_NOTE = (
    "Reddit mentions stay global: Reddit exposes no reliable free "
    "geo-scoping, so they are not filtered to this region"
)


@dataclass(slots=True)
class Snapshot:
    """One rendered dashboard for one geo scope."""

    geo: str
    scope_name: str
    heading_prefix: str
    heading_name: str
    run_id: str
    generated_at: datetime
    context: dict[str, object]
    is_demo: bool = False
    notes: list[str] = field(default_factory=list)
    #: Monotonic clock, so a system time change cannot make a snapshot look
    #: fresh forever.
    stored_at: float = field(default_factory=time.monotonic)

    @property
    def age_minutes(self) -> float:
        return (time.monotonic() - self.stored_at) / 60.0


class RadarService:
    """Owns the snapshots, the refresh lock and the background refresh loop."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.env = build_environment([WEB_TEMPLATE_DIR])
        self.default_geo = settings.web.default_geo

        self._snapshots: dict[str, Snapshot] = {}
        self._demo: Snapshot | None = None
        # One lock for every live fetch, whatever the geo. See rule 2 above.
        self._refresh_lock = asyncio.Lock()
        self._loop_task: asyncio.Task[None] | None = None
        #: Pipeline executions actually performed. Tests assert on this to
        #: prove concurrent visitors do not each trigger a fetch.
        self.pipeline_runs = 0
        self.last_error: str = ""

    # -- lifecycle ----------------------------------------------------------
    async def startup(self) -> None:
        """Prepare the cold-start dashboard, then kick off the refresh loop."""
        self._demo = await asyncio.to_thread(self._build_demo_snapshot)

        # A restart should not cost a round of quota. If the database still
        # holds a recent worldwide run, serve that and let the refresh loop
        # decide whether it is due; only a genuinely cold database falls
        # through to the demo data.
        restored = await asyncio.to_thread(
            self._load_stored_snapshot, self.default_geo, WORLDWIDE_LABEL
        )
        if restored is not None:
            self._store(restored)
            log.info(
                "web: restored worldwide snapshot %s (%.0f min old)",
                restored.run_id, restored.age_minutes,
            )

        self._loop_task = asyncio.create_task(self._refresh_loop(), name="pdr-refresh")
        if restored is None:
            log.info(
                "web: serving demo data until the first worldwide run lands "
                "(refresh every %d min)",
                self.settings.web.refresh_ttl_minutes,
            )

    async def shutdown(self) -> None:
        """Cancel the refresh loop and wait for it to unwind."""
        if self._loop_task is None:
            return
        self._loop_task.cancel()
        try:
            await self._loop_task
        except asyncio.CancelledError:
            pass
        self._loop_task = None

    async def _refresh_loop(self) -> None:
        """Refresh the global snapshot now, then every TTL minutes forever."""
        ttl = max(1, self.settings.web.refresh_ttl_minutes)
        while True:
            try:
                await self.ensure_snapshot(
                    self.default_geo, max_age_minutes=ttl, label=WORLDWIDE_LABEL
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # a failed refresh must not kill the loop
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.exception("web: worldwide refresh failed; retrying next cycle")
            await asyncio.sleep(ttl * 60)

    # -- snapshots ----------------------------------------------------------
    def snapshot_for(self, geo: str) -> Snapshot | None:
        return self._snapshots.get(geo)

    @property
    def global_snapshot(self) -> Snapshot | None:
        return self._snapshots.get(self.default_geo)

    @property
    def demo_snapshot(self) -> Snapshot:
        """Synthetic dashboard shown before the first real run completes."""
        if self._demo is None:
            # Only reachable if a request beats startup(), e.g. in tests.
            self._demo = self._build_demo_snapshot()
        return self._demo

    def current_snapshot(self, geo: str | None = None) -> Snapshot:
        """Best available snapshot for ``geo``, falling back to demo data."""
        return self._snapshots.get(self.default_geo if geo is None else geo) or self.demo_snapshot

    @property
    def has_live_data(self) -> bool:
        return self.global_snapshot is not None

    async def ensure_snapshot(
        self,
        geo: str,
        *,
        max_age_minutes: float,
        label: str | None = None,
        location: ResolvedLocation | None = None,
    ) -> tuple[Snapshot, bool]:
        """Return a snapshot for ``geo``, fetching only when it is stale.

        Returns:
            ``(snapshot, from_cache)``. ``from_cache`` is what the UI reports
            back to the user, and what proves the TTL is doing its job.
        """
        fresh = self._fresh_snapshot(geo, max_age_minutes)
        if fresh is not None:
            return fresh, True

        async with self._refresh_lock:
            # Someone else may have refreshed this exact geo while we queued.
            fresh = self._fresh_snapshot(geo, max_age_minutes)
            if fresh is not None:
                log.debug("web: geo=%r refreshed while waiting; using it", geo)
                return fresh, True

            log.info("web: refreshing snapshot for geo=%r", geo or "worldwide")
            snapshot = await asyncio.to_thread(self._run_and_render, geo, label, location)
            self._store(snapshot)
            return snapshot, False

    def _fresh_snapshot(self, geo: str, max_age_minutes: float) -> Snapshot | None:
        snapshot = self._snapshots.get(geo)
        if snapshot is None or snapshot.age_minutes >= max_age_minutes:
            return None
        return snapshot

    def _store(self, snapshot: Snapshot) -> None:
        self._snapshots[snapshot.geo] = snapshot
        while len(self._snapshots) > MAX_CACHED_SNAPSHOTS:
            # Never evict the global snapshot: it backs every plain page load.
            evictable = [g for g in self._snapshots if g != self.default_geo]
            if not evictable:
                break
            oldest = min(evictable, key=lambda g: self._snapshots[g].stored_at)
            del self._snapshots[oldest]

    # -- rendering (runs in a worker thread) --------------------------------
    def _run_and_render(
        self,
        geo: str,
        label: str | None,
        location: ResolvedLocation | None,
    ) -> Snapshot:
        """Execute one pipeline run and render it. Blocking; call via to_thread.

        Rendering happens here, while this run's ``Storage`` is still open and
        owned by this thread. SQLite connections belong to one thread, and
        doing it now means request handlers only ever hand back a finished
        string.
        """
        self.pipeline_runs += 1
        web = self.settings.web
        storage = Storage(self.settings.db_path)
        try:
            run, _ = run_radar(
                self.settings,
                days=web.days,
                max_topics=web.max_topics,
                geo=geo,
                storage=storage,
            )
            return self._snapshot_from_run(run, storage, geo, label, location)
        finally:
            storage.close()

    def _snapshot_from_run(
        self,
        run: RunResult,
        storage: Storage,
        geo: str,
        label: str | None,
        location: ResolvedLocation | None,
    ) -> Snapshot:
        scope_name = label or (location.label if location else None) or WORLDWIDE_LABEL
        notes = list(location.notes) if location else []
        if geo:
            notes.append(REDDIT_GLOBAL_NOTE)

        context = build_context(
            run,
            self.settings,
            storage,
            scope_name=scope_name,
            live=True,
            notes=notes,
            refresh_minutes=self.settings.web.refresh_ttl_minutes,
        )
        return Snapshot(
            geo=geo,
            scope_name=scope_name,
            heading_prefix="Demand in" if geo else "Demand",
            heading_name=scope_name if geo else "worldwide",
            run_id=run.run_id,
            generated_at=run.finished_at or run.started_at,
            context=context,
            notes=notes,
        )

    def _load_stored_snapshot(self, geo: str, label: str) -> Snapshot | None:
        """Rehydrate the newest completed run for ``geo`` from SQLite.

        Returns ``None`` when there is nothing stored, or when the stored run
        is already older than the refresh interval and would be replaced
        immediately anyway. Blocking; call via ``to_thread``.
        """
        storage = Storage(self.settings.db_path)
        try:
            run_id = storage.latest_finished_run_id(geo)
            run = storage.load_run(run_id) if run_id else None
            if run is None or not run.scores:
                return None

            age_seconds = (utcnow() - (run.finished_at or run.started_at)).total_seconds()
            if age_seconds > self.settings.web.refresh_ttl_minutes * 60:
                return None

            snapshot = self._snapshot_from_run(run, storage, geo, label, None)
            # Backdate the cache clock so the TTL counts from when the data
            # was actually fetched, not from when the process started.
            snapshot.stored_at = time.monotonic() - age_seconds
            return snapshot
        except Exception:  # a broken cache must never block startup
            log.exception("web: could not restore a stored snapshot")
            return None
        finally:
            storage.close()

    def _build_demo_snapshot(self) -> Snapshot:
        """Render :mod:`pdradar.demo`'s synthetic data for the cold start.

        The demo dataset already exists for exactly this situation -- "no real
        data yet, but the page must still show what this tool does". It is
        labelled unmistakably so nobody mistakes it for live measurements.
        """
        run, storage = run_demo(self.settings)
        try:
            context = build_context(
                run,
                self.settings,
                storage,
                scope_name="Example data",
                live=True,
                is_demo=True,
                refresh_minutes=self.settings.web.refresh_ttl_minutes,
                banner={
                    "tone": "info",
                    "message": (
                        "Loading live worldwide data... showing example data "
                        "in the meantime."
                    ),
                    "note": "This page will update by itself.",
                },
            )
            return Snapshot(
                geo=self.default_geo,
                scope_name="Example data",
                heading_prefix="Demand",
                heading_name="worldwide",
                run_id=run.run_id,
                generated_at=run.finished_at or run.started_at or utcnow(),
                context=context,
                is_demo=True,
            )
        finally:
            storage.close()

    # -- output -------------------------------------------------------------
    def render_page(self, snapshot: Snapshot) -> str:
        """Full HTML document for a browser navigation."""
        return render_page(
            self._page_context(snapshot), env=self.env, template=LIVE_PAGE_TEMPLATE
        )

    def render_fragment(self, snapshot: Snapshot) -> str:
        """Just the dashboard body, for an in-place swap."""
        return render_body(self._page_context(snapshot), env=self.env)

    def _page_context(self, snapshot: Snapshot) -> dict[str, object]:
        return {
            **snapshot.context,
            "heading_prefix": snapshot.heading_prefix,
            "heading_name": snapshot.heading_name,
            "is_worldwide": not snapshot.geo,
            "poll_for_live": snapshot.is_demo,
        }

    def describe(self, snapshot: Snapshot) -> dict[str, object]:
        """JSON-safe metadata describing what is currently on screen."""
        return {
            "geo": snapshot.geo,
            "scope": snapshot.scope_name,
            "heading_prefix": snapshot.heading_prefix,
            "heading_name": snapshot.heading_name,
            "run_id": snapshot.run_id,
            "generated_at": snapshot.generated_at.isoformat(),
            "is_demo": snapshot.is_demo,
            "notes": snapshot.notes,
        }

    def status(self) -> dict[str, object]:
        """Payload for ``GET /api/status``, polled during the cold start."""
        snapshot = self.global_snapshot
        return {
            "state": "live" if snapshot is not None else "warming-up",
            "has_live_data": snapshot is not None,
            "refreshing": self._refresh_lock.locked(),
            "refresh_minutes": self.settings.web.refresh_ttl_minutes,
            "geo_cache_minutes": self.settings.web.geo_cache_ttl_minutes,
            "pipeline_runs": self.pipeline_runs,
            "last_error": self.last_error,
            "snapshot": self.describe(snapshot) if snapshot else None,
        }

    @property
    def template_dir(self) -> Path:
        return WEB_TEMPLATE_DIR
