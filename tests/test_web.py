"""Tests for the FastAPI app: routes, cold start, near-me and the refresh lock.

Every source is unconfigured (see :mod:`tests.support`), so the background
refresh that startup kicks off has nothing to call and no network is touched.
Nominatim is stubbed out wherever near-me is exercised.
"""

from __future__ import annotations

import asyncio
import copy
import shutil
import unittest
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from pdradar.geo import GeocodingError, ResolvedLocation
from pdradar.web import create_app
from pdradar.web.service import RadarService, Snapshot

from .support import make_settings, silence_logging

CALIFORNIA = ResolvedLocation(
    geo="US-CA",
    country_code="US",
    country_name="United States",
    label="California, United States",
    subdivision_code="US-CA",
    subdivision_name="California",
)
FRANCE = ResolvedLocation(
    geo="FR",
    country_code="FR",
    country_name="France",
    label="France",
    subdivision_code="FR-IDF",
    subdivision_name="Ile-de-France",
    notes=["Google Trends does not accept region codes for France"],
)


class StorageStub:
    """Storage for chart helpers that only ever read history here."""

    def load_timeseries(self, *args: object, **kwargs: object) -> list:
        return []

    def composite_history(self, *args: object, **kwargs: object) -> list:
        return []


def fake_snapshot(service: RadarService, geo: str, label: str) -> Snapshot:
    """A snapshot that reuses the demo render, so no pipeline run happens."""
    demo = service.demo_snapshot
    return Snapshot(
        geo=geo,
        scope_name=label,
        heading_prefix="Demand in" if geo else "Demand",
        heading_name=label if geo else "worldwide",
        run_id=f"test-{geo or 'world'}",
        generated_at=datetime(2026, 9, 21, 12, 0, tzinfo=timezone.utc),
        context=dict(demo.context),
    )


class WebTestCase(unittest.TestCase):
    """Boots the app once per test with its own temporary data directory."""

    def setUp(self) -> None:
        silence_logging(self)
        self.settings = make_settings()
        self.app = create_app(self.settings, configure_logging=False)
        self.client = TestClient(self.app)
        self.client.__enter__()          # runs the lifespan startup
        self.service: RadarService = self.app.state.radar

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        shutil.rmtree(self.settings.data_dir, ignore_errors=True)


class TestPages(WebTestCase):
    def test_index_serves_a_dashboard(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertIn("Product Demand Radar", response.text)

    def test_index_has_the_near_me_button(self) -> None:
        body = self.client.get("/").text
        self.assertIn('id="near-me"', body)
        self.assertIn("Demand near me", body)

    def test_cold_start_shows_demo_data_behind_a_banner(self) -> None:
        """Before real data lands, say so instead of showing an empty page."""
        body = self.client.get("/").text
        self.assertIn("showing example data", body)
        self.assertIn("PDR_POLL_FOR_LIVE = true", body)

    def test_index_renders_both_leaderboard_layouts(self) -> None:
        """Desktop table and the narrow-viewport card list ship together."""
        body = self.client.get("/").text
        self.assertIn('class="board"', body)
        self.assertIn('class="board-cards"', body)

    def test_tables_that_stay_tables_can_scroll(self) -> None:
        self.assertIn("table-scroll", self.client.get("/").text)

    def test_index_never_blocks_on_a_fetch(self) -> None:
        """A page load must be served from cache, not by running the pipeline."""
        before = self.service.pipeline_runs
        for _ in range(5):
            self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.service.pipeline_runs, before)


class TestStatusEndpoint(WebTestCase):
    def test_status_reports_warming_up_before_live_data(self) -> None:
        payload = self.client.get("/api/status").json()
        self.assertFalse(payload["has_live_data"])
        self.assertEqual(payload["refresh_minutes"], 120)
        self.assertEqual(payload["geo_cache_minutes"], 360)

    def test_status_reports_live_once_a_snapshot_exists(self) -> None:
        self.service._store(fake_snapshot(self.service, "", "Worldwide"))
        payload = self.client.get("/api/status").json()
        self.assertTrue(payload["has_live_data"])
        self.assertEqual(payload["state"], "live")
        self.assertEqual(payload["snapshot"]["run_id"], "test-world")


class TestSnapshotEndpoint(WebTestCase):
    def test_returns_a_fragment_not_a_whole_page(self) -> None:
        payload = self.client.get("/api/snapshot?geo=").json()
        self.assertTrue(payload["ok"])
        self.assertIn("Hot list", payload["html"])
        self.assertNotIn("<!DOCTYPE html>", payload["html"])

    def test_unknown_geo_is_a_404_not_a_fetch(self) -> None:
        """This endpoint is read-only; it must not be a way to trigger runs."""
        before = self.service.pipeline_runs
        self.assertEqual(self.client.get("/api/snapshot?geo=US-CA").status_code, 404)
        self.assertEqual(self.service.pipeline_runs, before)


class TestNearMe(WebTestCase):
    def _patch_geocoder(self, result: object) -> None:
        def fake_resolve(settings, lat, lon, client=None):
            if isinstance(result, Exception):
                raise result
            return result

        import pdradar.web.routes as routes

        self._original = routes.resolve_location
        routes.resolve_location = fake_resolve
        self.addCleanup(setattr, routes, "resolve_location", self._original)

    def _patch_runner(self) -> None:
        """Skip the pipeline, keep the real snapshot assembly.

        Only the network fetch is stubbed: the demo run stands in for the
        fetched one and everything downstream -- scope naming, caveat notes,
        rendering -- is the production code path.
        """
        def fake_run(geo, label, location):
            self.service.pipeline_runs += 1
            # run_radar stamps the scope onto the run; copy rather than
            # mutate, so the shared demo snapshot stays worldwide.
            run = copy.copy(self.service.demo_snapshot.context["run"])
            run.geo = geo
            return self.service._snapshot_from_run(
                run, StorageStub(), geo, label, location
            )

        self.service._run_and_render = fake_run  # type: ignore[method-assign]

    def test_resolves_coordinates_and_rerenders(self) -> None:
        self._patch_geocoder(CALIFORNIA)
        self._patch_runner()

        response = self.client.post("/api/near-me", json={"lat": 37.77, "lon": -122.42})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["geo"], "US-CA")
        self.assertEqual(payload["heading_prefix"], "Demand in")
        self.assertEqual(payload["heading_name"], "California, United States")
        self.assertFalse(payload["cached"])
        self.assertIn("Hot list", payload["html"])

    def test_repeat_click_for_the_same_region_is_served_from_cache(self) -> None:
        """The per-geo TTL is what protects quota when a region is popular."""
        self._patch_geocoder(CALIFORNIA)
        self._patch_runner()

        first = self.client.post("/api/near-me", json={"lat": 37.77, "lon": -122.42})
        runs_after_first = self.service.pipeline_runs
        second = self.client.post("/api/near-me", json={"lat": 37.78, "lon": -122.41})

        self.assertFalse(first.json()["cached"])
        self.assertTrue(second.json()["cached"])
        self.assertEqual(self.service.pipeline_runs, runs_after_first)

    def test_france_is_labelled_with_its_caveat(self) -> None:
        self._patch_geocoder(FRANCE)
        self._patch_runner()

        payload = self.client.post("/api/near-me", json={"lat": 48.86, "lon": 2.35}).json()
        self.assertEqual(payload["geo"], "FR")
        self.assertTrue(any("region codes" in note for note in payload["notes"]))

    def test_reddit_is_labelled_global_for_a_regional_run(self) -> None:
        """Reddit cannot be geo-scoped, so a regional view must say so."""
        self._patch_geocoder(CALIFORNIA)
        self._patch_runner()
        payload = self.client.post("/api/near-me", json={"lat": 37.77, "lon": -122.42}).json()
        self.assertTrue(any("Reddit" in note for note in payload["notes"]))
        self.assertIn("chip-scope", payload["html"])

    def test_worldwide_view_has_no_reddit_caveat(self) -> None:
        self.assertNotIn("chip-scope", self.client.get("/api/snapshot?geo=").json()["html"])

    def test_unmappable_coordinates_return_422(self) -> None:
        self._patch_geocoder(GeocodingError("no place found for those coordinates"))
        response = self.client.post("/api/near-me", json={"lat": 30.0, "lon": -40.0})
        self.assertEqual(response.status_code, 422)

    def test_out_of_range_coordinates_are_rejected_before_geocoding(self) -> None:
        response = self.client.post("/api/near-me", json={"lat": 999.0, "lon": 0.0})
        self.assertEqual(response.status_code, 422)

    def test_client_cannot_choose_its_own_geo(self) -> None:
        """Only coordinates are accepted, so no one can request arbitrary regions."""
        self._patch_geocoder(CALIFORNIA)
        self._patch_runner()
        payload = self.client.post(
            "/api/near-me", json={"lat": 37.77, "lon": -122.42, "geo": "JP-13"}
        ).json()
        self.assertEqual(payload["geo"], "US-CA")


class TestRefreshLock(unittest.IsolatedAsyncioTestCase):
    """The lock is the thing standing between us and a quota bill."""

    async def asyncSetUp(self) -> None:
        silence_logging(self)
        self.settings = make_settings()
        self.service = RadarService(self.settings)
        self.started = 0
        self.concurrent = 0
        self.max_concurrent = 0

    async def asyncTearDown(self) -> None:
        shutil.rmtree(self.settings.data_dir, ignore_errors=True)

    def _instrumented_runner(self, delay: float = 0.05):
        import time

        def run(geo, label, location):
            # Executed in a worker thread, like the real pipeline.
            self.started += 1
            self.concurrent += 1
            self.max_concurrent = max(self.max_concurrent, self.concurrent)
            time.sleep(delay)
            self.concurrent -= 1
            self.service.pipeline_runs += 1
            return fake_snapshot(self.service, geo, label or "Worldwide")

        return run

    async def test_simultaneous_first_visitors_trigger_one_fetch(self) -> None:
        """Ten visitors arriving at once must not become ten pipeline runs."""
        self.service._run_and_render = self._instrumented_runner()  # type: ignore[method-assign]

        results = await asyncio.gather(
            *(
                self.service.ensure_snapshot("", max_age_minutes=120, label="Worldwide")
                for _ in range(10)
            )
        )

        self.assertEqual(self.started, 1)
        # Exactly one caller did the work; the rest were handed the result.
        self.assertEqual(sum(1 for _, cached in results if not cached), 1)
        self.assertEqual(sum(1 for _, cached in results if cached), 9)

    async def test_different_geos_are_serialized_not_parallel(self) -> None:
        """Two regions must not be fetched at the same time.

        Parallel runs would double the request rate each source sees from
        this server's single IP, which is exactly what the per-source
        politeness delays exist to prevent.
        """
        self.service._run_and_render = self._instrumented_runner()  # type: ignore[method-assign]

        await asyncio.gather(
            self.service.ensure_snapshot("US-CA", max_age_minutes=360, label="California"),
            self.service.ensure_snapshot("IN-MH", max_age_minutes=360, label="Maharashtra"),
            self.service.ensure_snapshot("", max_age_minutes=120, label="Worldwide"),
        )

        self.assertEqual(self.started, 3)
        self.assertEqual(self.max_concurrent, 1)

    async def test_a_stale_snapshot_is_refetched(self) -> None:
        self.service._run_and_render = self._instrumented_runner()  # type: ignore[method-assign]

        _, first_cached = await self.service.ensure_snapshot("", max_age_minutes=120)
        # max_age of 0 means "anything already stored is too old".
        _, second_cached = await self.service.ensure_snapshot("", max_age_minutes=0)

        self.assertFalse(first_cached)
        self.assertFalse(second_cached)
        self.assertEqual(self.started, 2)

    async def test_cache_is_bounded(self) -> None:
        from pdradar.web.service import MAX_CACHED_SNAPSHOTS

        for index in range(MAX_CACHED_SNAPSHOTS + 5):
            self.service._store(fake_snapshot(self.service, f"XX-{index}", "x"))
        self.assertLessEqual(len(self.service._snapshots), MAX_CACHED_SNAPSHOTS)

    async def test_global_snapshot_is_never_evicted(self) -> None:
        """The worldwide snapshot backs every plain page load."""
        from pdradar.web.service import MAX_CACHED_SNAPSHOTS

        self.service._store(fake_snapshot(self.service, "", "Worldwide"))
        for index in range(MAX_CACHED_SNAPSHOTS + 5):
            self.service._store(fake_snapshot(self.service, f"XX-{index}", "x"))
        self.assertIsNotNone(self.service.global_snapshot)


if __name__ == "__main__":
    unittest.main()
