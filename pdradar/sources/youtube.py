"""YouTube Data API v3 source.

Signal logic: for each topic we look at videos published inside the requested
window and measure *view velocity* (views per day since publication). Fresh
videos pulling lots of views per day is a strong proxy for "people are
actively looking at this right now", and it is far less gameable than raw
view counts, which favour old evergreen uploads.

Quota discipline (free tier = 10,000 units/day):
* ``search.list``  = 100 units per call  <- the expensive one
* ``videos.list``  = 1 unit per call (up to 50 ids)

Spend is recorded in SQLite so repeated runs on the same day cannot blow the
daily allowance. We stop early and degrade instead of failing.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from statistics import median

from ..config import SOURCE_YOUTUBE
from ..models import METRIC_VIEW_VELOCITY, Signal, TimePoint, utcnow
from ..net import SourceUnavailableError
from ..normalize import display_name, mine_phrases, topic_key
from .base import SourceAdapter

log = logging.getLogger(__name__)

API_BASE = "https://www.googleapis.com/youtube/v3"
SEARCH_COST = 100
VIDEOS_COST = 1
MAX_RESULTS = 25


class YouTubeSource(SourceAdapter):
    """Upload volume and view velocity per topic."""

    name = SOURCE_YOUTUBE
    min_interval = 0.35  # generous: the API limits by quota, not by rate

    def __init__(self, settings, storage=None, geo: str | None = None) -> None:
        super().__init__(settings, storage, geo=geo)
        self._quota_spent = 0

    def default_headers(self) -> dict[str, str]:
        return {"Accept": "application/json"}

    def missing_config_hint(self) -> str:
        return "set YOUTUBE_API_KEY in .env"

    # -- quota --------------------------------------------------------------
    @property
    def _quota_remaining(self) -> int:
        budget = self.settings.youtube.daily_quota
        already = self.storage.quota_used_today(self.name) if self.storage else 0
        return budget - already - self._quota_spent

    def _spend(self, units: int) -> None:
        self._quota_spent += units
        if self.storage:
            self.storage.add_quota_usage(self.name, units)

    def _can_spend(self, units: int) -> bool:
        return self._quota_remaining >= units

    # -- API calls ----------------------------------------------------------
    def _api_get(self, endpoint: str, params: dict) -> dict:
        """Call the API, translating quota/auth errors into clear messages."""
        params = {**params, "key": self.settings.youtube.api_key}
        data = self.client.get_json(
            f"{API_BASE}/{endpoint}", params=params, allow_status=(400, 403)
        )
        if isinstance(data, dict) and "error" in data:
            error = data["error"]
            reasons = {e.get("reason", "") for e in error.get("errors", [])}
            message = error.get("message", "unknown error")
            if reasons & {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"}:
                raise SourceUnavailableError(f"youtube: quota exhausted ({message})")
            if reasons & {"keyInvalid", "forbidden", "accessNotConfigured"}:
                raise SourceUnavailableError(
                    "youtube: API key rejected -- check the key and that "
                    f"'YouTube Data API v3' is enabled ({message})"
                )
            raise SourceUnavailableError(f"youtube: {message}")
        return data

    def _search_videos(self, query: str, days: int) -> list[dict]:
        """Recent videos matching ``query``, most relevant first.

        When the run is geo-scoped, ``regionCode`` asks the API to return
        results as they would be surfaced in that country. It takes an
        ISO 3166-1 alpha-2 code only, so a subdivision scope such as
        ``US-CA`` is narrowed to ``US`` -- YouTube has no sub-country
        targeting on ``search.list``.
        """
        published_after = (utcnow() - timedelta(days=max(1, days))).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        params = {
            "part": "snippet",
            "q": query,
            "type": "video",
            "order": "relevance",
            "publishedAfter": published_after,
            "maxResults": MAX_RESULTS,
            "relevanceLanguage": "en",
        }
        region = self.country_code
        if region:
            params["regionCode"] = region

        data = self._api_get("search", params)
        self._spend(SEARCH_COST)
        return data.get("items", [])

    def _video_stats(self, video_ids: list[str]) -> dict[str, dict]:
        """Statistics for up to 50 video ids, keyed by id."""
        if not video_ids:
            return {}
        data = self._api_get(
            "videos",
            {"part": "statistics,snippet", "id": ",".join(video_ids[:50])},
        )
        self._spend(VIDEOS_COST)
        return {item["id"]: item for item in data.get("items", [])}

    # -- public API ---------------------------------------------------------
    def fetch(self, topics: list[str], days: int) -> list[Signal]:
        """Build a view-velocity signal per topic, respecting the quota."""
        signals: list[Signal] = []

        for topic in topics:
            if not self._can_spend(SEARCH_COST + VIDEOS_COST):
                self.note(
                    f"daily quota budget reached; stopped after "
                    f"{len(signals)}/{len(topics)} topics"
                )
                break

            items = self._search_videos(topic, days)
            if not items:
                continue

            video_ids = [
                item["id"]["videoId"]
                for item in items
                if isinstance(item.get("id"), dict) and item["id"].get("videoId")
            ]
            stats = self._video_stats(video_ids)
            if not stats:
                continue

            velocities: list[float] = []
            total_views = 0
            total_comments = 0
            daily: dict[object, float] = {}
            evidence: list[dict[str, str]] = []
            titles: list[str] = []
            now = utcnow()

            for video_id, item in stats.items():
                snippet = item.get("snippet", {})
                statistics = item.get("statistics", {})
                views = int(statistics.get("viewCount", 0) or 0)
                comments = int(statistics.get("commentCount", 0) or 0)
                published_raw = snippet.get("publishedAt", "")
                try:
                    published = datetime.fromisoformat(
                        published_raw.replace("Z", "+00:00")
                    )
                except ValueError:
                    continue

                age_days = max((now - published).total_seconds() / 86400.0, 0.5)
                velocity = views / age_days
                velocities.append(velocity)
                total_views += views
                total_comments += comments

                # Attribute the whole video's velocity to its publish day; the
                # sum across videos forms a usable daily activity curve.
                day = published.date()
                daily[day] = daily.get(day, 0.0) + velocity

                title = snippet.get("title", "")
                titles.append(title)
                if len(evidence) < 4:
                    evidence.append(
                        {
                            "title": title,
                            "url": f"https://www.youtube.com/watch?v={video_id}",
                            "detail": f"{views:,} views - {velocity:,.0f}/day",
                        }
                    )

            if not velocities:
                continue

            # Median resists one viral video defining the whole topic; the
            # count term rewards topics with broad creator interest.
            score = median(velocities) * (1.0 + len(velocities) / 50.0)
            series = [
                TimePoint(point_date=day, value=value)
                for day, value in sorted(daily.items())
            ]

            signals.append(
                Signal(
                    topic=display_name(topic),
                    topic_key=topic_key(topic),
                    source=self.name,
                    metric=METRIC_VIEW_VELOCITY,
                    value=score,
                    raw_value=float(total_views),
                    seed=topic,
                    series=series,
                    extra={
                        "videos_analyzed": len(velocities),
                        "total_views": total_views,
                        "total_comments": total_comments,
                        "median_views_per_day": round(median(velocities), 1),
                        "evidence": evidence,
                        "sample_titles": titles[:10],
                    },
                )
            )

        if self._quota_spent:
            log.info(
                "youtube: spent %d quota units (%d remaining today)",
                self._quota_spent,
                max(self._quota_remaining, 0),
            )
        return signals

    def discover(self, days: int) -> list[str]:
        """Mine product phrases from titles of trending/review-style videos.

        Two cheap broad searches (200 units) give a wide sample of what
        creators are currently making product content about.
        """
        if not self._can_spend(SEARCH_COST * 2 + VIDEOS_COST):
            self.note("not enough quota left for discovery")
            return []

        titles: list[str] = []
        for probe in ("new gadget review", "worth it review 2025"):
            try:
                items = self._search_videos(probe, min(days, 14))
            except SourceUnavailableError as exc:
                self.note(f"discovery search failed: {exc}")
                break
            titles.extend(item.get("snippet", {}).get("title", "") for item in items)

        phrases = mine_phrases(titles, max_terms=15, min_count=2)
        log.info("youtube: mined %d candidate phrases", len(phrases))
        return [phrase for phrase, _ in phrases]
