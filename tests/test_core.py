"""Tests for the pure logic: normalization, ranking and storage.

Stdlib ``unittest`` only, so there is no test dependency to install:

    python -m unittest discover -s tests -v

Network code is deliberately not tested here; the source adapters are
exercised end-to-end via ``python main.py --demo`` and real runs.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from pdradar.config import SOURCE_GOOGLE_TRENDS, SOURCE_REDDIT, load_settings
from pdradar.models import (
    DIRECTION_FALLING,
    DIRECTION_RISING,
    DIRECTION_STEADY,
    DIRECTION_SURGING,
    METRIC_SEARCH_INTEREST,
    RunResult,
    Signal,
    TimePoint,
    utcnow,
)
from pdradar.normalize import (
    clean_text,
    is_probably_product,
    mine_phrases,
    parse_keyword_list,
    topic_key,
)
from pdradar.ranking import (
    classify_direction,
    compute_momentum,
    rank_topics,
    scale_within_source,
    summarize,
)
from pdradar.storage import Storage


class TestNormalize(unittest.TestCase):
    def test_topic_key_collapses_variants(self) -> None:
        """Different spellings of one product must share a key."""
        expected = topic_key("wireless earbuds")
        for variant in (
            "Wireless Earbuds",
            "wireless earbud",
            "the best wireless earbuds",
            "Wireless  Earbuds!",
        ):
            self.assertEqual(topic_key(variant), expected, variant)

    def test_topic_key_distinguishes_products(self) -> None:
        self.assertNotEqual(topic_key("air fryer"), topic_key("deep fryer"))

    def test_singularize_avoids_over_stripping(self) -> None:
        """"lens" and "gas" must not lose their trailing s."""
        self.assertEqual(topic_key("lens"), "lens")
        self.assertEqual(topic_key("headphones"), "headphone")

    def test_clean_text_folds_accents(self) -> None:
        self.assertEqual(clean_text("Crème Brûlée!"), "creme brulee")

    def test_strict_mode_rejects_news(self) -> None:
        """Strict mode exists to keep news out of a product radar."""
        for headline in (
            "Ohio State Highway Patrol",
            "Macklemore Controversy",
            "Lakers vs Celtics",
        ):
            self.assertFalse(is_probably_product(headline, strict=True), headline)

    def test_strict_mode_accepts_real_products(self) -> None:
        for product in ("air fryer", "wireless earbuds", "oura ring"):
            self.assertTrue(is_probably_product(product, strict=True), product)

    def test_lenient_mode_accepts_brand_models(self) -> None:
        """Brand+model names have no retail keyword, so lenient mode is needed."""
        for product in ("steam deck", "dyson airwrap"):
            self.assertFalse(is_probably_product(product, strict=True), product)
            self.assertTrue(is_probably_product(product), product)

    def test_mine_phrases_finds_repeated_products(self) -> None:
        titles = [
            "My new air fryer changed dinner",
            "Air fryer recipes that actually work",
            "Is this air fryer worth it?",
            "Random thoughts about nothing",
        ]
        phrases = dict(mine_phrases(titles, min_count=2))
        self.assertIn("air fryer", phrases)
        self.assertGreaterEqual(phrases["air fryer"], 3)

    def test_parse_keyword_list_dedupes(self) -> None:
        parsed = parse_keyword_list("air fryer, Air Fryer , robot vacuum")
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0], "air fryer")

    def test_parse_keyword_list_handles_empty(self) -> None:
        self.assertEqual(parse_keyword_list(None), [])
        self.assertEqual(parse_keyword_list(" , , "), [])


class TestRanking(unittest.TestCase):
    def test_scale_uses_zero_floor(self) -> None:
        """The weakest topic must not be forced to exactly 0."""
        scaled = scale_within_source({"a": 100.0, "b": 50.0, "c": 25.0})
        self.assertAlmostEqual(scaled["a"], 100.0, places=1)
        self.assertGreater(scaled["c"], 0.0)
        # Proportions are preserved, modulo the percentile ceiling.
        self.assertAlmostEqual(scaled["b"] / scaled["c"], 2.0, places=1)

    def test_scale_clamps_outliers(self) -> None:
        """One runaway value must not flatten the rest of the field.

        Regression test: with a small sample the 95th percentile interpolates
        into the outlier itself, which used to leave the others near zero.
        """
        scaled = scale_within_source(
            {"spike": 1_000_000.0, "a": 100.0, "b": 90.0, "c": 80.0}
        )
        self.assertEqual(scaled["spike"], 100.0)
        self.assertGreater(scaled["a"], 20.0)
        self.assertGreater(scaled["a"], scaled["b"])

    def test_scale_handles_degenerate_input(self) -> None:
        self.assertEqual(scale_within_source({}), {})
        self.assertEqual(scale_within_source({"a": 0.0, "b": 0.0}), {"a": 50.0, "b": 50.0})

    def test_momentum_detects_growth_and_decline(self) -> None:
        self.assertGreater(compute_momentum([10, 10, 10, 20, 20, 20]), 0.9)
        self.assertLess(compute_momentum([20, 20, 20, 10, 10, 10]), -0.4)
        self.assertAlmostEqual(compute_momentum([10, 10, 10, 10]), 0.0, places=3)

    def test_momentum_needs_enough_history(self) -> None:
        self.assertEqual(compute_momentum([5, 9]), 0.0)
        self.assertEqual(compute_momentum([]), 0.0)

    def test_momentum_ignores_zero_baseline(self) -> None:
        """A mostly-zero curve must not be reported as a +100% surge.

        Google Trends returns near-zero series for low-volume terms compared
        against a high-volume one, which used to fabricate identical surges.
        """
        self.assertEqual(compute_momentum([0, 0, 0, 0, 0, 1, 0, 2]), 0.0)
        self.assertEqual(compute_momentum([0, 0, 0, 0, 5, 5, 5, 5]), 0.0)

    def test_classify_direction_buckets(self) -> None:
        self.assertEqual(classify_direction(1.5), DIRECTION_SURGING)
        self.assertEqual(classify_direction(0.25), DIRECTION_RISING)
        self.assertEqual(classify_direction(0.0), DIRECTION_STEADY)
        self.assertEqual(classify_direction(-0.9), DIRECTION_FALLING)

    def _signal(self, topic: str, source: str, value: float, series: list[float]) -> Signal:
        today = date.today()
        return Signal(
            topic=topic,
            topic_key=topic_key(topic),
            source=source,
            metric=METRIC_SEARCH_INTEREST,
            value=value,
            series=[
                TimePoint(point_date=today - timedelta(days=len(series) - i), value=v)
                for i, v in enumerate(series)
            ],
        )

    def test_rank_topics_orders_and_normalizes(self) -> None:
        settings = load_settings()
        signals = [
            self._signal("air fryer", SOURCE_GOOGLE_TRENDS, 90.0, [10, 10, 12, 60, 70, 80]),
            self._signal("standing desk", SOURCE_GOOGLE_TRENDS, 20.0, [40, 40, 38, 20, 18, 15]),
        ]
        scores = rank_topics(signals, settings)

        self.assertEqual([s.rank for s in scores], [1, 2])
        self.assertEqual(scores[0].display_name.lower(), "air fryer")
        # Top score is always exactly 100 (Google Trends convention).
        self.assertAlmostEqual(scores[0].composite, 100.0, places=2)
        self.assertLess(scores[1].composite, scores[0].composite)
        self.assertEqual(scores[0].direction, DIRECTION_SURGING)

    def test_cross_source_agreement_raises_confidence(self) -> None:
        settings = load_settings()
        flat = [50, 50, 50, 50, 50, 50]
        signals = [
            self._signal("air fryer", SOURCE_GOOGLE_TRENDS, 80.0, flat),
            self._signal("air fryer", SOURCE_REDDIT, 80.0, flat),
            self._signal("standing desk", SOURCE_GOOGLE_TRENDS, 80.0, flat),
        ]
        scores = {s.display_name.lower(): s for s in rank_topics(signals, settings)}
        self.assertGreater(
            scores["air fryer"].confidence, scores["standing desk"].confidence
        )
        self.assertGreater(
            scores["air fryer"].composite, scores["standing desk"].composite
        )

    def test_rank_topics_handles_no_signals(self) -> None:
        self.assertEqual(rank_topics([], load_settings()), [])

    def test_summarize_empty(self) -> None:
        stats = summarize([])
        self.assertEqual(stats["topics"], 0)
        self.assertIsNone(stats["hottest"])


class TestStorage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self._tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def _run(self, run_id: str) -> RunResult:
        return RunResult(
            run_id=run_id, mode="keywords", seeds=["air fryer"], days=30,
            started_at=utcnow(),
        )

    def test_run_roundtrip(self) -> None:
        run = self._run("run1")
        self.storage.start_run(run)
        run.finished_at = utcnow()
        self.storage.finish_run(run)

        loaded = self.storage.load_run("run1")
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.seeds, ["air fryer"])
        self.assertEqual(self.storage.latest_run_id(), "run1")

    def test_signals_and_timeseries_persist(self) -> None:
        run = self._run("run1")
        self.storage.start_run(run)
        signal = Signal(
            topic="Air Fryer",
            topic_key="air-fryer",
            source=SOURCE_GOOGLE_TRENDS,
            metric=METRIC_SEARCH_INTEREST,
            value=75.0,
            series=[
                TimePoint(point_date=date(2025, 1, 1), value=10.0),
                TimePoint(point_date=date(2025, 1, 2), value=20.0),
            ],
            extra={"related_queries": ["best air fryer"]},
        )
        self.assertEqual(self.storage.save_signals("run1", [signal]), 1)

        points = self.storage.load_timeseries("air-fryer")
        self.assertEqual([p.value for p in points], [10.0, 20.0])
        extras = self.storage.load_signal_extras("run1", "air-fryer")
        self.assertEqual(extras[0]["extra"]["related_queries"], ["best air fryer"])

    def test_timeseries_upsert_does_not_duplicate(self) -> None:
        """Re-running the same day must overwrite, not append."""
        points = [TimePoint(point_date=date(2025, 1, 1), value=10.0)]
        self.storage.save_timeseries(SOURCE_GOOGLE_TRENDS, "air-fryer", points)
        self.storage.save_timeseries(
            SOURCE_GOOGLE_TRENDS, "air-fryer",
            [TimePoint(point_date=date(2025, 1, 1), value=42.0)],
        )
        self.storage.conn.commit()

        stored = self.storage.load_timeseries("air-fryer")
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].value, 42.0)

    def test_rank_deltas_across_runs(self) -> None:
        settings = load_settings()
        first = self._run("run1")
        self.storage.start_run(first)
        first.scores = rank_topics(
            [
                Signal("A", "a", SOURCE_GOOGLE_TRENDS, METRIC_SEARCH_INTEREST, 90.0),
                Signal("B", "b", SOURCE_GOOGLE_TRENDS, METRIC_SEARCH_INTEREST, 10.0),
            ],
            settings,
        )
        self.storage.save_scores("run1", first.scores)
        first.finished_at = utcnow()
        self.storage.finish_run(first)

        # Second run: B overtakes A.
        second = self._run("run2")
        self.storage.start_run(second)
        previous = self.storage.previous_ranks("run2")
        self.assertEqual(previous, {"a": 1, "b": 2})

        second.scores = rank_topics(
            [
                Signal("A", "a", SOURCE_GOOGLE_TRENDS, METRIC_SEARCH_INTEREST, 10.0),
                Signal("B", "b", SOURCE_GOOGLE_TRENDS, METRIC_SEARCH_INTEREST, 90.0),
            ],
            settings,
            previous_ranks=previous,
        )
        by_key = {s.topic_key: s for s in second.scores}
        self.assertEqual(by_key["b"].rank, 1)
        self.assertEqual(by_key["b"].rank_delta, 1)    # moved up one place
        self.assertEqual(by_key["a"].rank_delta, -1)

    def test_quota_ledger_accumulates(self) -> None:
        self.assertEqual(self.storage.quota_used_today("youtube"), 0)
        self.storage.add_quota_usage("youtube", 100)
        self.storage.add_quota_usage("youtube", 101)
        self.assertEqual(self.storage.quota_used_today("youtube"), 201)


if __name__ == "__main__":
    unittest.main()
