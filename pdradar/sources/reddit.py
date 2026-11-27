"""Reddit source (official free API, app-only OAuth).

Reddit is the best free proxy for *unprompted human discussion*: nobody posts
about a product on r/gadgets because an ad told them to. We score a topic by
engagement-weighted mention volume across recent posts, which is more honest
than a bare post count (10 posts nobody read != 10 posts with 500 upvotes).

Auth: a "script" app gets a token from ``client_credentials`` -- no user login,
no refresh dance. Reddit *requires* a descriptive User-Agent and enforces
~60 requests/minute, reported in ``X-Ratelimit-*`` response headers.

We call the REST endpoints directly rather than using ``praw``: app-only auth
plus two endpoints is far less surface area than a full wrapper.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import requests

from ..config import SOURCE_REDDIT
from ..models import METRIC_MENTION_VOLUME, Signal, TimePoint, utcnow
from ..net import SourceUnavailableError
from ..normalize import clean_text, display_name, mine_phrases, topic_key
from .base import SourceAdapter

log = logging.getLogger(__name__)

TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
OAUTH_BASE = "https://oauth.reddit.com"
POSTS_PER_QUERY = 50


class RedditSource(SourceAdapter):
    """Engagement-weighted mention volume from Reddit search and subreddits."""

    name = SOURCE_REDDIT
    min_interval = 1.1  # comfortably inside the ~60 req/min allowance

    def __init__(self, settings, storage=None, geo: str | None = None) -> None:
        # ``geo`` is accepted for a uniform adapter signature but deliberately
        # unused: Reddit exposes no reliable free geo-scoping, so its
        # contribution stays global/English-scoped and the UI labels it as
        # such rather than implying the mentions are local.
        super().__init__(settings, storage, geo=geo)
        self._token: str | None = None

    def default_headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.settings.reddit.user_agent,
            "Accept": "application/json",
        }

    def missing_config_hint(self) -> str:
        return "set REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET in .env"

    # -- auth ---------------------------------------------------------------
    def _authenticate(self) -> str:
        """Obtain (and memoize) an app-only bearer token."""
        if self._token:
            return self._token

        creds = self.settings.reddit
        try:
            response = self.client.session.post(
                TOKEN_URL,
                auth=(creds.client_id, creds.client_secret),
                data={"grant_type": "client_credentials", "scope": "read"},
                headers={"User-Agent": creds.user_agent},
                timeout=self.client.timeout,
            )
        except requests.RequestException as exc:
            raise SourceUnavailableError(f"reddit: token request failed ({exc})") from exc

        if response.status_code == 401:
            raise SourceUnavailableError(
                "reddit: 401 from token endpoint -- check REDDIT_CLIENT_ID / "
                "REDDIT_CLIENT_SECRET and that the app type is 'script'"
            )
        if response.status_code != 200:
            raise SourceUnavailableError(
                f"reddit: token endpoint returned HTTP {response.status_code}"
            )

        token = response.json().get("access_token")
        if not token:
            raise SourceUnavailableError("reddit: token endpoint returned no access_token")

        self._token = token
        self.client.session.headers["Authorization"] = f"bearer {token}"
        log.debug("reddit: authenticated (app-only)")
        return token

    def _listing(self, path: str, params: dict) -> list[dict]:
        """GET an OAuth listing endpoint and return its child post objects."""
        self._authenticate()
        data = self.client.get_json(f"{OAUTH_BASE}{path}", params=params)
        children = data.get("data", {}).get("children", [])
        return [child.get("data", {}) for child in children if child.get("data")]

    # -- scoring ------------------------------------------------------------
    @staticmethod
    def _engagement(post: dict) -> float:
        """Weight one post by how much attention it actually attracted.

        Comments count double: replying takes far more intent than upvoting,
        and discussion volume is exactly the thing we are trying to measure.
        """
        score = max(int(post.get("score", 0) or 0), 0)
        comments = max(int(post.get("num_comments", 0) or 0), 0)
        return 1.0 + score * 0.1 + comments * 0.2

    @staticmethod
    def _post_date(post: dict):
        created = post.get("created_utc")
        if not created:
            return None
        try:
            return datetime.fromtimestamp(float(created), tz=timezone.utc).date()
        except (ValueError, OSError):
            return None

    # -- public API ---------------------------------------------------------
    def fetch(self, topics: list[str], days: int) -> list[Signal]:
        """Search Reddit for each topic and build a mention-volume signal."""
        # Authenticate up front and let failures propagate. Bad credentials
        # make the whole source unusable, so it must report "failed" rather
        # than looking like a per-query hiccup repeated N times.
        self._authenticate()

        # Reddit search supports coarse time buckets only.
        time_filter = "day" if days <= 1 else "week" if days <= 7 else "month" if days <= 31 else "year"
        signals: list[Signal] = []

        for topic in topics:
            try:
                posts = self._listing(
                    "/search",
                    {
                        "q": topic,
                        "sort": "relevance",
                        "t": time_filter,
                        "limit": POSTS_PER_QUERY,
                        "type": "link",
                        "raw_json": 1,
                    },
                )
            except SourceUnavailableError as exc:
                # A single bad query should not kill the whole source.
                self.note(f"search failed for '{topic}': {exc}")
                continue

            if not posts:
                continue

            needle = clean_text(topic)
            keywords = [w for w in needle.split() if len(w) > 2]
            total_engagement = 0.0
            matched = 0
            comments = 0
            upvotes = 0
            daily: dict[object, float] = {}
            subreddits: dict[str, int] = {}
            evidence: list[dict[str, str]] = []
            titles: list[str] = []

            for post in posts:
                title = post.get("title", "") or ""
                body = post.get("selftext", "") or ""
                haystack = clean_text(f"{title} {body}")
                # Reddit search is fuzzy; require the topic words to really be
                # present so unrelated results do not inflate the score.
                if keywords and not all(word in haystack for word in keywords):
                    continue

                matched += 1
                weight = self._engagement(post)
                total_engagement += weight
                comments += int(post.get("num_comments", 0) or 0)
                upvotes += int(post.get("score", 0) or 0)
                titles.append(title)

                subreddit = post.get("subreddit", "unknown")
                subreddits[subreddit] = subreddits.get(subreddit, 0) + 1

                day = self._post_date(post)
                if day is not None:
                    daily[day] = daily.get(day, 0.0) + weight

                if len(evidence) < 4:
                    evidence.append(
                        {
                            "title": title[:160],
                            "url": f"https://reddit.com{post.get('permalink', '')}",
                            "detail": (
                                f"r/{subreddit} - {post.get('score', 0)} upvotes, "
                                f"{post.get('num_comments', 0)} comments"
                            ),
                        }
                    )

            if matched == 0:
                continue

            series = [
                TimePoint(point_date=day, value=value) for day, value in sorted(daily.items())
            ]
            top_subs = sorted(subreddits.items(), key=lambda kv: kv[1], reverse=True)[:5]

            signals.append(
                Signal(
                    topic=display_name(topic),
                    topic_key=topic_key(topic),
                    source=self.name,
                    metric=METRIC_MENTION_VOLUME,
                    value=total_engagement,
                    raw_value=float(matched),
                    seed=topic,
                    captured_at=utcnow(),
                    series=series,
                    extra={
                        "posts_matched": matched,
                        "posts_scanned": len(posts),
                        "total_upvotes": upvotes,
                        "total_comments": comments,
                        "top_subreddits": [f"r/{name} ({n})" for name, n in top_subs],
                        "evidence": evidence,
                        "sample_titles": titles[:10],
                        "time_filter": time_filter,
                    },
                )
            )
        return signals

    def discover(self, days: int) -> list[str]:
        """Mine product phrases from top posts in the configured subreddits."""
        self._authenticate()
        time_filter = "day" if days <= 1 else "week" if days <= 7 else "month"
        titles: list[str] = []

        for subreddit in self.settings.reddit.subreddits:
            try:
                posts = self._listing(
                    f"/r/{subreddit}/top",
                    {"t": time_filter, "limit": 50, "raw_json": 1},
                )
            except SourceUnavailableError as exc:
                self.note(f"r/{subreddit} unavailable: {exc}")
                continue
            titles.extend((post.get("title") or "") for post in posts)

        phrases = mine_phrases(titles, max_terms=20, min_count=2)
        log.info(
            "reddit: mined %d candidate phrases from %d titles", len(phrases), len(titles)
        )
        return [phrase for phrase, _ in phrases]
