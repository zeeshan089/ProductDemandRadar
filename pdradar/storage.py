"""SQLite persistence.

The database is the reason this tool gets better the more often you run it:
scores are compared against the previous run to produce rank deltas, and
timeseries points accumulate into real history.

The public API speaks in dataclasses from :mod:`pdradar.models`, so swapping
SQLite for something else means rewriting only this file.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

from .models import (
    Evidence,
    RunResult,
    Signal,
    SourceStatus,
    TimePoint,
    TopicScore,
    utcnow,
)

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id       TEXT PRIMARY KEY,
    mode         TEXT NOT NULL,
    seeds        TEXT NOT NULL,
    days         INTEGER NOT NULL,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    statuses     TEXT NOT NULL DEFAULT '[]',
    -- "" == worldwide; otherwise "US" or "US-CA". The web app keeps one
    -- snapshot per geo, so this is what separates them.
    geo          TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS topics (
    topic_key    TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    first_seen   TEXT NOT NULL,
    last_seen    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS signals (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL REFERENCES runs(run_id),
    topic_key    TEXT NOT NULL,
    topic        TEXT NOT NULL,
    source       TEXT NOT NULL,
    metric       TEXT NOT NULL,
    value        REAL NOT NULL,
    raw_value    REAL,
    seed         TEXT,
    captured_at  TEXT NOT NULL,
    extra        TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_signals_topic ON signals(topic_key, source);
CREATE INDEX IF NOT EXISTS idx_signals_run ON signals(run_id);

-- One row per (source, topic, geo, day). Re-runs overwrite rather than
-- duplicate. ``geo`` is part of the key because the same topic genuinely has
-- different curves worldwide and in California -- without it, a "demand near
-- me" run would overwrite the worldwide curve for that day and the interest
-- chart would silently blend two different measurements into one line.
CREATE TABLE IF NOT EXISTS timeseries (
    source     TEXT NOT NULL,
    topic_key  TEXT NOT NULL,
    geo        TEXT NOT NULL DEFAULT '',
    point_date TEXT NOT NULL,
    value      REAL NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (source, topic_key, geo, point_date)
);

CREATE TABLE IF NOT EXISTS scores (
    run_id           TEXT NOT NULL REFERENCES runs(run_id),
    topic_key        TEXT NOT NULL,
    display_name     TEXT NOT NULL,
    composite        REAL NOT NULL,
    momentum         REAL NOT NULL,
    direction        TEXT NOT NULL,
    rank             INTEGER NOT NULL,
    rank_delta       INTEGER,
    confidence       REAL NOT NULL DEFAULT 0,
    source_scores    TEXT NOT NULL DEFAULT '{}',
    source_breakdown TEXT NOT NULL DEFAULT '{}',
    sparkline        TEXT NOT NULL DEFAULT '[]',
    evidence         TEXT NOT NULL DEFAULT '[]',
    related_queries  TEXT NOT NULL DEFAULT '[]',
    created_at       TEXT NOT NULL,
    PRIMARY KEY (run_id, topic_key)
);

-- Quota ledger so we never exceed a provider's free daily allowance.
CREATE TABLE IF NOT EXISTS quota_usage (
    source     TEXT NOT NULL,
    usage_date TEXT NOT NULL,
    units      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (source, usage_date)
);
"""

# Indexes over columns added after the first release. These run *after*
# :meth:`Storage._migrate`, because on an older database the column they
# reference does not exist until the migration has added it.
POST_MIGRATION_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_runs_geo ON runs(geo, started_at);
"""


def _iso(value: datetime | date | None) -> str | None:
    return value.isoformat() if value is not None else None


class Storage:
    """Thin, explicit SQLite wrapper. Use as a context manager."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        # WAL keeps a long-running dashboard read from blocking a cron write.
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.executescript(POST_MIGRATION_SCHEMA)
        self.conn.commit()

    def _migrate(self) -> None:
        """        Bring an older database up to the current schema.

        ``CREATE TABLE IF NOT EXISTS`` silently does nothing when the table
        already exists, so columns added after the first release need explicit
        migration. Pre-existing rows are backfilled with ``geo = ''``, so the
        first run after upgrading reports topics as NEW once and starts a
        fresh interest curve. That is a one-off, self-healing cost; the
        alternative -- guessing which geo old rows were fetched under -- would
        mislabel real data permanently.
        """
        run_columns = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(runs)")
        }
        if "geo" not in run_columns:
            log.info("storage: adding runs.geo column")
            self.conn.execute(
                "ALTER TABLE runs ADD COLUMN geo TEXT NOT NULL DEFAULT ''"
            )

        # ``geo`` belongs in the timeseries primary key, and SQLite cannot
        # alter a primary key in place, so the table is rebuilt.
        ts_columns = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(timeseries)")
        }
        if ts_columns and "geo" not in ts_columns:
            log.info("storage: rebuilding timeseries with geo in the primary key")
            self.conn.executescript(
                """
                CREATE TABLE timeseries_migrated (
                    source     TEXT NOT NULL,
                    topic_key  TEXT NOT NULL,
                    geo        TEXT NOT NULL DEFAULT '',
                    point_date TEXT NOT NULL,
                    value      REAL NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (source, topic_key, geo, point_date)
                );
                INSERT INTO timeseries_migrated
                    (source, topic_key, geo, point_date, value, updated_at)
                SELECT source, topic_key, '', point_date, value, updated_at
                FROM timeseries;
                DROP TABLE timeseries;
                ALTER TABLE timeseries_migrated RENAME TO timeseries;
                """
            )

    # -- runs ---------------------------------------------------------------
    def start_run(self, run: RunResult) -> None:
        """Insert the run row up front so partial results are attributable."""
        self.conn.execute(
            "INSERT OR REPLACE INTO runs (run_id, mode, seeds, days, started_at, geo)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                run.run_id,
                run.mode,
                json.dumps(run.seeds),
                run.days,
                _iso(run.started_at),
                run.geo,
            ),
        )
        self.conn.commit()

    def finish_run(self, run: RunResult) -> None:
        """Mark the run complete and persist per-source outcomes."""
        statuses = [
            {
                "source": s.source,
                "state": s.state,
                "detail": s.detail,
                "signals": s.signals,
                "requests": s.requests,
                "elapsed_seconds": round(s.elapsed_seconds, 2),
            }
            for s in run.statuses
        ]
        self.conn.execute(
            "UPDATE runs SET finished_at = ?, statuses = ? WHERE run_id = ?",
            (_iso(run.finished_at or utcnow()), json.dumps(statuses), run.run_id),
        )
        self.conn.commit()

    def previous_run_id(self, before_run_id: str, geo: str | None = None) -> str | None:
        """Most recent completed run that is not ``before_run_id``.

        Args:
            geo: when given, only consider runs from the same geo scope.
                Comparing a worldwide leaderboard against a California one
                would produce meaningless rank movement.
        """
        if geo is None:
            row = self.conn.execute(
                "SELECT run_id FROM runs WHERE run_id != ? AND finished_at IS NOT NULL"
                " ORDER BY started_at DESC LIMIT 1",
                (before_run_id,),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT run_id FROM runs WHERE run_id != ? AND finished_at IS NOT NULL"
                " AND geo = ? ORDER BY started_at DESC LIMIT 1",
                (before_run_id, geo),
            ).fetchone()
        return row["run_id"] if row else None

    def latest_run_id(self, geo: str | None = None) -> str | None:
        """Newest run overall, or newest within ``geo`` when given."""
        if geo is None:
            row = self.conn.execute(
                "SELECT run_id FROM runs ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT run_id FROM runs WHERE geo = ?"
                " ORDER BY started_at DESC LIMIT 1",
                (geo,),
            ).fetchone()
        return row["run_id"] if row else None

    def latest_finished_run_id(self, geo: str) -> str | None:
        """Newest *completed* run for ``geo`` -- what the web app serves."""
        row = self.conn.execute(
            "SELECT run_id FROM runs WHERE geo = ? AND finished_at IS NOT NULL"
            " ORDER BY started_at DESC LIMIT 1",
            (geo,),
        ).fetchone()
        return row["run_id"] if row else None

    def load_run(self, run_id: str) -> RunResult | None:
        """Rehydrate a run (metadata, statuses, scores) for offline reports."""
        row = self.conn.execute(
            "SELECT * FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            return None

        statuses = [
            SourceStatus(
                source=item["source"],
                state=item["state"],
                detail=item.get("detail", ""),
                signals=item.get("signals", 0),
                requests=item.get("requests", 0),
                elapsed_seconds=item.get("elapsed_seconds", 0.0),
            )
            for item in json.loads(row["statuses"] or "[]")
        ]
        run = RunResult(
            run_id=row["run_id"],
            mode=row["mode"],
            seeds=json.loads(row["seeds"] or "[]"),
            days=row["days"],
            started_at=datetime.fromisoformat(row["started_at"]),
            finished_at=(
                datetime.fromisoformat(row["finished_at"]) if row["finished_at"] else None
            ),
            geo=row["geo"] if "geo" in row.keys() else "",
            statuses=statuses,
        )
        run.scores = self.load_scores(run_id)
        return run

    # -- topics & signals ---------------------------------------------------
    def upsert_topic(self, topic_key: str, display_name: str) -> None:
        """Track first/last sighting of a topic across all runs."""
        now = _iso(utcnow())
        self.conn.execute(
            """
            INSERT INTO topics (topic_key, display_name, first_seen, last_seen)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(topic_key) DO UPDATE SET
                last_seen = excluded.last_seen,
                display_name = excluded.display_name
            """,
            (topic_key, display_name, now, now),
        )

    def save_signals(self, run_id: str, signals: Iterable[Signal], geo: str = "") -> int:
        """Persist signals and their timeseries points. Returns rows written.

        Args:
            geo: geo scope the signals were fetched under; stored alongside
                the timeseries points so curves from different scopes do not
                overwrite each other.
        """
        count = 0
        for signal in signals:
            self.upsert_topic(signal.topic_key, signal.topic)
            self.conn.execute(
                """
                INSERT INTO signals
                    (run_id, topic_key, topic, source, metric, value, raw_value,
                     seed, captured_at, extra)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    signal.topic_key,
                    signal.topic,
                    signal.source,
                    signal.metric,
                    float(signal.value),
                    signal.raw_value,
                    signal.seed,
                    _iso(signal.captured_at),
                    signal.extra_json(),
                ),
            )
            if signal.series:
                self.save_timeseries(signal.source, signal.topic_key, signal.series, geo)
            count += 1
        self.conn.commit()
        return count

    def save_timeseries(
        self,
        source: str,
        topic_key: str,
        points: Iterable[TimePoint],
        geo: str = "",
    ) -> None:
        """Upsert trend points; overlapping days from later runs win."""
        now = _iso(utcnow())
        self.conn.executemany(
            """
            INSERT INTO timeseries
                (source, topic_key, geo, point_date, value, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(source, topic_key, geo, point_date) DO UPDATE SET
                value = excluded.value, updated_at = excluded.updated_at
            """,
            [
                (source, topic_key, geo, p.point_date.isoformat(), float(p.value), now)
                for p in points
            ],
        )

    def load_timeseries(
        self,
        topic_key: str,
        source: str | None = None,
        limit_days: int = 120,
        geo: str | None = None,
    ) -> list[TimePoint]:
        """Load a topic's trend curve, newest ``limit_days`` points.

        Args:
            geo: restrict to one geo scope. ``None`` averages across every
                scope, which is only meaningful when a single scope is in use.
        """
        where = ["topic_key = ?"]
        params: list[Any] = [topic_key]
        if source:
            where.append("source = ?")
            params.append(source)
        if geo is not None:
            where.append("geo = ?")
            params.append(geo)
        params.append(limit_days)

        # Without a source filter this averages across sources for a blended
        # curve, which is what the chart falls back to when Trends is absent.
        rows = self.conn.execute(
            "SELECT point_date, AVG(value) AS value FROM timeseries"
            f" WHERE {' AND '.join(where)}"
            " GROUP BY point_date ORDER BY point_date DESC LIMIT ?",
            params,
        ).fetchall()
        points = [
            TimePoint(point_date=date.fromisoformat(r["point_date"]), value=r["value"])
            for r in rows
        ]
        return list(reversed(points))

    def signal_history(self, topic_key: str, source: str, limit: int = 30) -> list[float]:
        """Recent per-run values for a topic/source, oldest first."""
        rows = self.conn.execute(
            "SELECT value FROM signals WHERE topic_key = ? AND source = ?"
            " ORDER BY captured_at DESC LIMIT ?",
            (topic_key, source, limit),
        ).fetchall()
        return [r["value"] for r in reversed(rows)]

    def load_signal_extras(self, run_id: str, topic_key: str) -> list[dict[str, Any]]:
        """Return ``{source, metric, extra}`` dicts for evidence rendering."""
        rows = self.conn.execute(
            "SELECT source, metric, extra FROM signals WHERE run_id = ? AND topic_key = ?",
            (run_id, topic_key),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                extra = json.loads(row["extra"] or "{}")
            except ValueError:
                extra = {}
            out.append({"source": row["source"], "metric": row["metric"], "extra": extra})
        return out

    # -- scores -------------------------------------------------------------
    def save_scores(self, run_id: str, scores: Iterable[TopicScore]) -> None:
        """Persist the ranked table for this run."""
        now = _iso(utcnow())
        self.conn.executemany(
            """
            INSERT OR REPLACE INTO scores
                (run_id, topic_key, display_name, composite, momentum, direction,
                 rank, rank_delta, confidence, source_scores, source_breakdown,
                 sparkline, evidence, related_queries, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    run_id,
                    s.topic_key,
                    s.display_name,
                    s.composite,
                    s.momentum,
                    s.direction,
                    s.rank,
                    s.rank_delta,
                    s.confidence,
                    json.dumps(s.source_scores),
                    json.dumps(s.source_breakdown),
                    json.dumps(s.sparkline),
                    json.dumps([asdict(e) for e in s.evidence]),
                    json.dumps(s.related_queries),
                    now,
                )
                for s in scores
            ],
        )
        self.conn.commit()

    def load_scores(self, run_id: str) -> list[TopicScore]:
        """Load a run's ranked scores, best first."""
        rows = self.conn.execute(
            "SELECT * FROM scores WHERE run_id = ? ORDER BY rank ASC", (run_id,)
        ).fetchall()
        return [
            TopicScore(
                topic_key=r["topic_key"],
                display_name=r["display_name"],
                composite=r["composite"],
                momentum=r["momentum"],
                direction=r["direction"],
                rank=r["rank"],
                rank_delta=r["rank_delta"],
                confidence=r["confidence"],
                source_scores=json.loads(r["source_scores"] or "{}"),
                source_breakdown=json.loads(r["source_breakdown"] or "{}"),
                sparkline=json.loads(r["sparkline"] or "[]"),
                evidence=[Evidence(**e) for e in json.loads(r["evidence"] or "[]")],
                related_queries=json.loads(r["related_queries"] or "[]"),
            )
            for r in rows
        ]

    def previous_ranks(self, run_id: str, geo: str | None = None) -> dict[str, int]:
        """Rank-by-topic from the run preceding ``run_id`` (for deltas).

        Args:
            geo: restrict the comparison to the same geo scope.
        """
        prev = self.previous_run_id(run_id, geo=geo)
        if prev is None:
            return {}
        rows = self.conn.execute(
            "SELECT topic_key, rank FROM scores WHERE run_id = ?", (prev,)
        ).fetchall()
        return {r["topic_key"]: r["rank"] for r in rows}

    def composite_history(
        self, topic_key: str, limit: int = 20, geo: str | None = None
    ) -> list[tuple[str, float]]:
        """``(run_started_at, composite)`` history for a topic, oldest first.

        Args:
            geo: restrict to runs from one geo scope, so a topic's score
                history is not a mixture of worldwide and regional runs.
        """
        if geo is None:
            rows = self.conn.execute(
                """
                SELECT r.started_at AS ts, s.composite AS composite
                FROM scores s JOIN runs r ON r.run_id = s.run_id
                WHERE s.topic_key = ?
                ORDER BY r.started_at DESC LIMIT ?
                """,
                (topic_key, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT r.started_at AS ts, s.composite AS composite
                FROM scores s JOIN runs r ON r.run_id = s.run_id
                WHERE s.topic_key = ? AND r.geo = ?
                ORDER BY r.started_at DESC LIMIT ?
                """,
                (topic_key, geo, limit),
            ).fetchall()
        return [(r["ts"], r["composite"]) for r in reversed(rows)]

    def run_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) AS c FROM runs").fetchone()["c"]

    # -- quota --------------------------------------------------------------
    def quota_used_today(self, source: str) -> int:
        """Units already spent today for ``source``."""
        today = date.today().isoformat()
        row = self.conn.execute(
            "SELECT units FROM quota_usage WHERE source = ? AND usage_date = ?",
            (source, today),
        ).fetchone()
        return int(row["units"]) if row else 0

    def add_quota_usage(self, source: str, units: int) -> None:
        """Record ``units`` spent today for ``source``."""
        today = date.today().isoformat()
        self.conn.execute(
            """
            INSERT INTO quota_usage (source, usage_date, units) VALUES (?, ?, ?)
            ON CONFLICT(source, usage_date) DO UPDATE SET units = units + excluded.units
            """,
            (source, today, int(units)),
        )
        self.conn.commit()

    # -- lifecycle ----------------------------------------------------------
    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Storage:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
