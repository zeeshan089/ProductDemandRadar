"""Google Trends source (keyless).

Google publishes no official Trends API. The public site is backed by internal
JSON endpoints that we call the same way the browser does:

1. ``GET /?geo=..``                      -> warm session cookies (NID)
2. ``GET /trends/api/explore``           -> widget tokens for our query
3. ``GET /trends/api/widgetdata/multiline``      -> interest over time
4. ``GET /trends/api/widgetdata/relatedsearches`` -> rising related queries
5. ``GET /trends/api/dailytrends`` / trending RSS -> discover mode candidates

Responses are prefixed with an anti-JSON-hijacking guard (``)]}',``) which we
strip before parsing. The endpoints are unauthenticated but rate limited, so
everything runs behind the shared limiter with cookie re-warming on 429.

We deliberately avoid ``pytrends``: it breaks whenever Google tweaks a payload,
and the protocol itself is small enough to own.
"""

from __future__ import annotations

import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta

from ..config import SOURCE_GOOGLE_TRENDS
from ..models import METRIC_SEARCH_INTEREST, Signal, TimePoint
from ..net import BlockedError, RateLimitedError, SourceUnavailableError
from ..normalize import display_name, is_probably_product, topic_key
from .base import SourceAdapter

log = logging.getLogger(__name__)

BASE = "https://trends.google.com"
EXPLORE_URL = f"{BASE}/trends/api/explore"
MULTILINE_URL = f"{BASE}/trends/api/widgetdata/multiline"
RELATED_URL = f"{BASE}/trends/api/widgetdata/relatedsearches"
TRENDING_RSS = f"{BASE}/trending/rss"

# Google prefixes widget JSON with ")]}'," (5 chars) and explore JSON with
# ")]}'\n" - both are 5 characters before the real payload begins.
_JSON_PREFIX_LEN = 5

# Trends compares at most 5 terms in one request.
MAX_COMPARISON_TERMS = 5


class GoogleTrendsSource(SourceAdapter):
    """Relative search interest plus rising related queries."""

    name = SOURCE_GOOGLE_TRENDS
    # Trends blocks fast callers quickly; ~2.5s between calls is sustainable.
    min_interval = 2.5

    def __init__(self, settings, storage=None, geo: str | None = None) -> None:
        super().__init__(settings, storage, geo=geo)
        self._cookies_warm = False

    def default_headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{BASE}/trends/explore",
            "X-Client-Data": "",
        }

    def missing_config_hint(self) -> str:
        return "disabled via GOOGLE_TRENDS_ENABLED"

    # -- session ------------------------------------------------------------
    def _warm_cookies(self, force: bool = False) -> None:
        """Fetch the Trends homepage so Google hands us a consent/NID cookie.

        Without this the JSON endpoints answer 429 almost immediately.
        """
        if self._cookies_warm and not force:
            return
        geo = self.effective_geo
        try:
            # Never cached: the point is a live Set-Cookie header.
            self.client.get_text(
                f"{BASE}/", params={"geo": geo} if geo else None, use_cache=False
            )
            self._cookies_warm = True
            log.debug("google_trends: cookies warmed (%d)", len(self.client.session.cookies))
        except (SourceUnavailableError, RateLimitedError, BlockedError) as exc:
            # Some regions 302 oddly; the data endpoints often still work.
            self.note(f"cookie warm-up failed ({exc}); continuing without it")
            self._cookies_warm = True

    @property
    def _tz_offset(self) -> int:
        """Minutes offset Google expects (inverted vs. POSIX, like the JS API)."""
        offset = datetime.now().astimezone().utcoffset() or timedelta(0)
        return -int(offset.total_seconds() // 60)

    # -- explore / widgets --------------------------------------------------
    def _timeframe(self, days: int) -> str:
        """Map a day window onto a Trends timeframe expression."""
        if days <= 1:
            return "now 1-d"
        if days <= 7:
            return "now 7-d"
        if days <= 35:
            return "today 1-m"
        if days <= 100:
            return "today 3-m"
        if days <= 400:
            return "today 12-m"
        return "today 5-y"

    def _explore(self, terms: list[str], days: int) -> list[dict]:
        """Request widget tokens for ``terms`` (max 5).

        Trends validates ``geo`` strictly and answers an unrecognised code
        with HTTP 400 rather than falling back, so a subdivision it dislikes
        is downgraded to its country once and the run continues. See
        :data:`pdradar.geo.TRENDS_SUBDIVISION_COUNTRIES` for why that happens
        even for codes that look perfectly valid.
        """
        try:
            return self._explore_with_geo(terms, days, self.effective_geo)
        except SourceUnavailableError as exc:
            country = self.country_code
            if "HTTP 400" not in str(exc) or not country or country == self.effective_geo:
                raise
            self.note(
                f"Trends rejected geo '{self.effective_geo}'; "
                f"falling back to country '{country}'"
            )
            self.geo = country
            self._cookies_warm = False
            return self._explore_with_geo(terms, days, country)

    def _explore_with_geo(self, terms: list[str], days: int, geo: str) -> list[dict]:
        """One explore call against an explicit geo scope."""
        settings = self.settings.google_trends
        payload = {
            "comparisonItem": [
                {"keyword": term, "geo": geo, "time": self._timeframe(days)}
                for term in terms
            ],
            "category": 0,
            "property": "",
        }
        params = {
            "hl": settings.hl,
            "tz": self._tz_offset,
            "req": json.dumps(payload, separators=(",", ":")),
        }
        data = self._get_guarded(EXPLORE_URL, params)
        widgets = data.get("widgets", [])
        if not widgets:
            raise SourceUnavailableError("google_trends: explore returned no widgets")
        return widgets

    def _get_guarded(self, url: str, params: dict) -> dict:
        """GET a Trends JSON endpoint, re-warming cookies once on a 429."""
        self._warm_cookies()
        try:
            return self.client.get_json(url, params=params, strip_prefix=_JSON_PREFIX_LEN)
        except (RateLimitedError, SourceUnavailableError) as exc:
            if "429" not in str(exc) and "rate limited" not in str(exc).lower():
                raise
            log.info("google_trends: retrying %s after cookie refresh", url.rsplit("/", 1)[-1])
            self.client.session.cookies.clear()
            self._warm_cookies(force=True)
            return self.client.get_json(url, params=params, strip_prefix=_JSON_PREFIX_LEN)

    def _widget_request(self, widget: dict) -> dict:
        """Build the query params for a widget data call."""
        return {
            "hl": self.settings.google_trends.hl,
            "tz": self._tz_offset,
            "req": json.dumps(widget["request"], separators=(",", ":")),
            "token": widget["token"],
        }

    def _interest_over_time(self, widget: dict, terms: list[str]) -> dict[str, list[TimePoint]]:
        """Parse the multiline widget into one series per term."""
        data = self._get_guarded(MULTILINE_URL, self._widget_request(widget))
        rows = data.get("default", {}).get("timelineData", [])
        series: dict[str, list[TimePoint]] = {term: [] for term in terms}

        for row in rows:
            if row.get("isPartial"):
                continue  # incomplete final bucket would fake a crash in the trend
            try:
                point_day = datetime.fromtimestamp(int(row["time"])).date()
            except (KeyError, ValueError, OSError):
                continue
            for index, value in enumerate(row.get("value", [])):
                if index < len(terms) and value is not None:
                    series[terms[index]].append(
                        TimePoint(point_date=point_day, value=float(value))
                    )
        return series

    def _related_queries(self, widget: dict) -> tuple[list[str], float | None]:
        """Return rising related queries and the top rising growth value.

        Google reports ``value`` as a percentage (e.g. 250 == +250%) or the
        sentinel ``"Breakout"`` (>5000%), which we treat as 5000.
        """
        data = self._get_guarded(RELATED_URL, self._widget_request(widget))
        ranked = data.get("default", {}).get("rankedList", [])
        queries: list[str] = []
        top_growth: float | None = None

        for block in ranked:
            for item in block.get("rankedKeyword", []):
                query = item.get("query") or item.get("topic", {}).get("title")
                if not query:
                    continue
                queries.append(query)
                raw = item.get("value")
                growth: float | None = None
                if isinstance(raw, (int, float)):
                    growth = float(raw)
                elif isinstance(raw, str):
                    if "breakout" in raw.lower():
                        growth = 5000.0
                    else:
                        digits = re.sub(r"[^\d]", "", raw)
                        growth = float(digits) if digits else None
                if growth is not None and (top_growth is None or growth > top_growth):
                    top_growth = growth

        # De-duplicate, preserve order.
        seen: set[str] = set()
        unique = [q for q in queries if not (q.lower() in seen or seen.add(q.lower()))]
        return unique[:12], top_growth

    # -- public API ---------------------------------------------------------
    def fetch(self, topics: list[str], days: int) -> list[Signal]:
        """Fetch interest-over-time and rising queries for each topic.

        Terms are processed in batches of five (the comparison limit). A failed
        batch is noted and skipped rather than aborting the whole source.
        """
        signals: list[Signal] = []
        batches = [
            topics[i : i + MAX_COMPARISON_TERMS]
            for i in range(0, len(topics), MAX_COMPARISON_TERMS)
        ]

        for batch in batches:
            try:
                widgets = self._explore(batch, days)
            except (SourceUnavailableError, RateLimitedError, BlockedError) as exc:
                self.note(f"explore failed for {batch}: {exc}")
                continue

            timeseries_widget = next(
                (w for w in widgets if w.get("id") == "TIMESERIES"), None
            )
            series_by_term: dict[str, list[TimePoint]] = {}
            if timeseries_widget:
                try:
                    series_by_term = self._interest_over_time(timeseries_widget, batch)
                except (SourceUnavailableError, RateLimitedError, BlockedError) as exc:
                    self.note(f"interest-over-time failed for {batch}: {exc}")

            # Related-query widgets are per-term and indexed in widget order.
            related_widgets = [
                w for w in widgets if str(w.get("id", "")).startswith("RELATED_QUERIES")
            ]

            for index, term in enumerate(batch):
                points = series_by_term.get(term, [])
                related: list[str] = []
                top_growth: float | None = None
                if index < len(related_widgets):
                    try:
                        related, top_growth = self._related_queries(related_widgets[index])
                    except (SourceUnavailableError, RateLimitedError, BlockedError) as exc:
                        self.note(f"related queries failed for '{term}': {exc}")

                if not points and not related:
                    # Genuinely no data (very rare term, or wrong geo).
                    continue

                # Level = mean of the most recent week, which is steadier than
                # the last single point but still "right now".
                recent = [p.value for p in points[-7:]] or [0.0]
                level = sum(recent) / len(recent)

                signals.append(
                    Signal(
                        topic=display_name(term),
                        topic_key=topic_key(term),
                        source=self.name,
                        metric=METRIC_SEARCH_INTEREST,
                        value=level,
                        raw_value=points[-1].value if points else None,
                        seed=term,
                        series=points,
                        extra={
                            "related_queries": related,
                            "top_rising_growth_pct": top_growth,
                            "geo": self.effective_geo or "worldwide",
                            "points": len(points),
                        },
                    )
                )
        return signals

    def discover(self, days: int) -> list[str]:
        """Candidate topics from Google's daily trending searches RSS feed.

        The RSS feed is keyless, stable and cheap -- a much better discovery
        entry point than scraping the trending page. It accepts ISO 3166-2
        subdivisions as well as countries and genuinely varies by region.

        There is no worldwide trending feed: ``geo`` is mandatory, so a
        worldwide run seeds discovery from the US feed and lets the other
        sources broaden it. The *scoring* is still worldwide.
        """
        geo = self.effective_geo or "US"
        try:
            body = self.client.get_text(TRENDING_RSS, params={"geo": geo})
        except (SourceUnavailableError, RateLimitedError, BlockedError) as exc:
            self.note(f"trending RSS unavailable: {exc}")
            return []

        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            self.note(f"trending RSS malformed: {exc}")
            return []

        candidates: list[str] = []
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            # This feed is overwhelmingly news, sport and celebrities, so only
            # entries with real product vocabulary survive. Being strict here
            # is the difference between a product radar and a news ticker.
            if title and is_probably_product(title, strict=True):
                candidates.append(title)
        log.info("google_trends: %d product-like trending candidates", len(candidates))
        return candidates

    @staticmethod
    def today() -> date:
        return date.today()
