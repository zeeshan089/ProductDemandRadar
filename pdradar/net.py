"""Shared HTTP plumbing: polite rate limiting, retries, caching, breakers.

Every source goes through :class:`HttpClient` so that rate-limit discipline and
error handling are implemented exactly once.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

log = logging.getLogger(__name__)

# A realistic desktop UA. Amazon and Google both serve degraded or blocked
# responses to obvious bot agents, and being honest-but-normal is the polite
# middle ground for low-volume public-page reads.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

RETRY_STATUS = {429, 500, 502, 503, 504}


class RateLimitedError(RuntimeError):
    """Raised when a host keeps returning 429 after all retries."""


class BlockedError(RuntimeError):
    """Raised when a host serves a CAPTCHA/anti-bot page instead of data."""


class SourceUnavailableError(RuntimeError):
    """Raised when a source cannot produce data at all (auth, outage, ...)."""


class RateLimiter:
    """Minimum-interval limiter with jitter.

    Simple by design: one limiter per source, enforcing a floor on the gap
    between consecutive requests. Jitter avoids a machine-gun cadence that
    looks synthetic to anti-bot systems.
    """

    def __init__(self, min_interval: float, jitter: float = 0.35) -> None:
        self.min_interval = max(0.0, min_interval)
        self.jitter = max(0.0, jitter)
        self._last_call = 0.0

    def wait(self) -> None:
        """Block until the next request is allowed."""
        if self.min_interval <= 0:
            return
        target = self.min_interval * (1.0 + random.uniform(0.0, self.jitter))
        elapsed = time.monotonic() - self._last_call
        if elapsed < target:
            time.sleep(target - elapsed)
        self._last_call = time.monotonic()


class CircuitBreaker:
    """Trips after N consecutive failures so one dead source ends quickly."""

    def __init__(self, threshold: int = 3) -> None:
        self.threshold = threshold
        self.failures = 0
        self.last_error: str = ""

    @property
    def is_open(self) -> bool:
        return self.failures >= self.threshold

    def record_success(self) -> None:
        self.failures = 0
        self.last_error = ""

    def record_failure(self, error: str) -> None:
        self.failures += 1
        self.last_error = error


@dataclass(slots=True)
class ResponseCache:
    """Disk cache keyed by method+URL+params, with a TTL in minutes.

    Its real purpose is development comfort: iterating on parsing or charts
    should not mean hammering Google Trends every two minutes.
    """

    directory: Path
    ttl_minutes: int

    @property
    def enabled(self) -> bool:
        return self.ttl_minutes > 0

    def _path_for(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        return self.directory / f"{digest}.json"

    def get(self, key: str) -> str | None:
        """Return cached body for ``key`` if present and still fresh."""
        if not self.enabled:
            return None
        path = self._path_for(key)
        if not path.exists():
            return None
        if (time.time() - path.stat().st_mtime) > self.ttl_minutes * 60:
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))["body"]
        except (OSError, ValueError, KeyError):
            return None

    def set(self, key: str, body: str) -> None:
        """Store ``body`` under ``key``, ignoring any filesystem trouble."""
        if not self.enabled:
            return
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._path_for(key).write_text(
                json.dumps({"key": key, "body": body}), encoding="utf-8"
            )
        except OSError as exc:  # caching is best-effort, never fatal
            log.debug("cache write failed: %s", exc)


class HttpClient:
    """A polite, retrying, optionally caching HTTP client for one source."""

    def __init__(
        self,
        source: str,
        *,
        min_interval: float = 1.0,
        cache: ResponseCache | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
        max_retries: int = 3,
        breaker_threshold: int = 4,
    ) -> None:
        self.source = source
        self.timeout = timeout
        self.max_retries = max_retries
        self.limiter = RateLimiter(min_interval)
        self.breaker = CircuitBreaker(breaker_threshold)
        self.cache = cache
        self.request_count = 0

        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept-Language": "en-US,en;q=0.9",
                **(headers or {}),
            }
        )

    # -- internals ----------------------------------------------------------
    def _cache_key(self, method: str, url: str, params: dict[str, Any] | None) -> str:
        return f"{self.source}|{method}|{url}|{json.dumps(params or {}, sort_keys=True)}"

    @staticmethod
    def _looks_blocked(body: str) -> bool:
        """Heuristic anti-bot detection for HTML endpoints (Amazon, Google)."""
        probe = body[:4000].lower()
        markers = (
            "api-services-support@amazon.com",   # Amazon's "sorry" page
            "type the characters you see",
            "enter the characters you see",
            "unusual traffic from your computer",
            "/sorry/index",
        )
        return any(marker in probe for marker in markers)

    # -- public API ---------------------------------------------------------
    def get_text(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        use_cache: bool = True,
        allow_status: tuple[int, ...] = (),
    ) -> str:
        """GET ``url`` and return the body text.

        Retries transient failures with exponential backoff and jitter, honours
        ``Retry-After``, consults the disk cache, and raises a typed error the
        caller can turn into a degraded-source status.

        Args:
            url: absolute URL.
            params: query parameters.
            use_cache: read/write the disk cache for this request.
            allow_status: non-2xx codes to accept as a valid body (e.g. 404s
                that carry a meaningful JSON payload).

        Raises:
            SourceUnavailableError: breaker already open, or retries exhausted.
            RateLimitedError: persistent HTTP 429.
            BlockedError: anti-bot interstitial detected.
        """
        if self.breaker.is_open:
            raise SourceUnavailableError(
                f"{self.source}: circuit breaker open ({self.breaker.last_error})"
            )

        key = self._cache_key("GET", url, params)
        if use_cache and self.cache is not None:
            cached = self.cache.get(key)
            if cached is not None:
                log.debug("%s: cache hit %s", self.source, url)
                return cached

        last_error: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            self.limiter.wait()
            try:
                self.request_count += 1
                response = self.session.get(url, params=params, timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = exc
                log.warning(
                    "%s: network error (attempt %d/%d): %s",
                    self.source, attempt, self.max_retries, exc,
                )
                self._backoff(attempt)
                continue

            if response.status_code in RETRY_STATUS:
                last_error = RuntimeError(f"HTTP {response.status_code}")
                retry_after = response.headers.get("Retry-After")
                log.warning(
                    "%s: HTTP %s (attempt %d/%d)",
                    self.source, response.status_code, attempt, self.max_retries,
                )
                self._backoff(attempt, retry_after)
                continue

            if response.status_code >= 400 and response.status_code not in allow_status:
                self.breaker.record_failure(f"HTTP {response.status_code}")
                raise SourceUnavailableError(
                    f"{self.source}: HTTP {response.status_code} for {url}"
                )

            body = response.text
            if self._looks_blocked(body):
                self.breaker.record_failure("anti-bot page")
                raise BlockedError(f"{self.source}: anti-bot page returned for {url}")

            self.breaker.record_success()
            if use_cache and self.cache is not None:
                self.cache.set(key, body)
            return body

        self.breaker.record_failure(str(last_error))
        if isinstance(last_error, RuntimeError) and "429" in str(last_error):
            raise RateLimitedError(f"{self.source}: rate limited after retries")
        raise SourceUnavailableError(f"{self.source}: request failed ({last_error})")

    def get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        use_cache: bool = True,
        strip_prefix: int = 0,
        allow_status: tuple[int, ...] = (),
    ) -> Any:
        """GET ``url`` and parse JSON.

        Args:
            strip_prefix: characters to drop before parsing. Google's internal
                endpoints prepend an anti-JSON-hijacking guard such as
                ``)]}',`` which must be removed first.
        """
        body = self.get_text(
            url, params=params, use_cache=use_cache, allow_status=allow_status
        )
        if strip_prefix:
            body = body[strip_prefix:]
        try:
            return json.loads(body)
        except ValueError as exc:
            raise SourceUnavailableError(
                f"{self.source}: malformed JSON from {url} ({exc})"
            ) from exc

    def _backoff(self, attempt: int, retry_after: str | None = None) -> None:
        """Sleep before the next attempt, preferring the server's hint."""
        if retry_after:
            try:
                time.sleep(min(float(retry_after), 30.0))
                return
            except ValueError:
                pass
        delay = min(2.0 ** attempt + random.uniform(0, 1.0), 30.0)
        log.debug("%s: backing off %.1fs", self.source, delay)
        time.sleep(delay)

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
