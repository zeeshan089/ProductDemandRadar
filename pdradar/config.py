"""Configuration loading.

All tunables and secrets live in the environment (``.env`` in development).
:func:`load_settings` is the single place that reads ``os.environ``; everything
else in the codebase receives a :class:`Settings` instance.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

# Source identifiers, used as dict keys, DB values and chart labels.
SOURCE_GOOGLE_TRENDS = "google_trends"
SOURCE_YOUTUBE = "youtube"
SOURCE_REDDIT = "reddit"
SOURCE_AMAZON = "amazon"

ALL_SOURCES: tuple[str, ...] = (
    SOURCE_GOOGLE_TRENDS,
    SOURCE_YOUTUBE,
    SOURCE_REDDIT,
    SOURCE_AMAZON,
)

# Human-friendly names for reports.
SOURCE_LABELS: dict[str, str] = {
    SOURCE_GOOGLE_TRENDS: "Google Trends",
    SOURCE_YOUTUBE: "YouTube",
    SOURCE_REDDIT: "Reddit",
    SOURCE_AMAZON: "Amazon",
}

# Chart colours, one per source (dark-theme friendly).
SOURCE_COLORS: dict[str, str] = {
    SOURCE_GOOGLE_TRENDS: "#4c8bf5",
    SOURCE_YOUTUBE: "#ff4d4d",
    SOURCE_REDDIT: "#ff8a3d",
    SOURCE_AMAZON: "#ffc94d",
}


def _env_bool(name: str, default: bool) -> bool:
    """Read a boolean env var, accepting the usual truthy spellings."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.getenv(name, "") or default))
    except ValueError:
        return default


def _env_list(name: str, default: list[str]) -> list[str]:
    """Read a comma-separated env var into a clean list of strings."""
    raw = os.getenv(name)
    if not raw:
        return list(default)
    items = [part.strip() for part in raw.split(",")]
    return [item for item in items if item] or list(default)


@dataclass(slots=True)
class GoogleTrendsSettings:
    """Google Trends is keyless, so only locale and toggles are configurable."""

    enabled: bool = True
    geo: str = "US"
    hl: str = "en-US"

    @property
    def is_configured(self) -> bool:
        return self.enabled


@dataclass(slots=True)
class YouTubeSettings:
    api_key: str = ""
    daily_quota: int = 9000

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)


@dataclass(slots=True)
class RedditSettings:
    client_id: str = ""
    client_secret: str = ""
    user_agent: str = "python:product-demand-radar:0.1.0"
    subreddits: list[str] = field(default_factory=list)

    @property
    def is_configured(self) -> bool:
        return bool(self.client_id and self.client_secret)


@dataclass(slots=True)
class AmazonSettings:
    enabled: bool = True
    delay_seconds: float = 5.0
    categories: list[str] = field(default_factory=list)
    #: Movers & Shakers is JS-rendered and normally yields nothing; opt in.
    try_movers: bool = False

    @property
    def is_configured(self) -> bool:
        return self.enabled


@dataclass(slots=True)
class WebSettings:
    """Settings that only apply to the FastAPI web app.

    The web app is deliberately worldwide-first: a public page should open on
    the global picture, not on whatever country the operator happens to have
    in ``GOOGLE_TRENDS_GEO``. The CLI keeps its own default.
    """

    #: Geo scope for the always-on global snapshot. "" == worldwide.
    default_geo: str = ""
    #: How often the background loop re-runs the worldwide snapshot.
    refresh_ttl_minutes: int = 120
    #: How long a "demand near me" result stays reusable for that geo.
    geo_cache_ttl_minutes: int = 360
    #: Bounded run size: this executes unattended, on a shared IP, forever.
    max_topics: int = 10
    days: int = 7
    host: str = "127.0.0.1"
    port: int = 8000
    #: Nominatim requires a User-Agent identifying the application, with a
    #: way to contact whoever runs it. See :mod:`pdradar.geo`.
    nominatim_user_agent: str = ""
    nominatim_contact: str = ""


@dataclass(slots=True)
class Settings:
    """Fully resolved runtime configuration."""

    data_dir: Path
    log_level: str
    cache_ttl_minutes: int
    weights: dict[str, float]
    google_trends: GoogleTrendsSettings
    youtube: YouTubeSettings
    reddit: RedditSettings
    amazon: AmazonSettings
    web: WebSettings = field(default_factory=WebSettings)

    # -- derived paths ------------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.data_dir / "radar.db"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    def source_settings(self, source: str):
        """Return the per-source settings object for ``source``."""
        return {
            SOURCE_GOOGLE_TRENDS: self.google_trends,
            SOURCE_YOUTUBE: self.youtube,
            SOURCE_REDDIT: self.reddit,
            SOURCE_AMAZON: self.amazon,
        }[source]

    def configured_sources(self) -> list[str]:
        """Sources that have everything they need to run."""
        return [s for s in ALL_SOURCES if self.source_settings(s).is_configured]

    def ensure_dirs(self) -> None:
        """Create the data directories lazily, on first use."""
        for path in (self.data_dir, self.cache_dir, self.reports_dir):
            path.mkdir(parents=True, exist_ok=True)


def load_settings(env_file: str | Path | None = None, project_root: Path | None = None) -> Settings:
    """Load settings from ``.env`` (if present) plus the process environment.

    Args:
        env_file: explicit path to an env file; defaults to ``<root>/.env``.
        project_root: base directory used to resolve relative paths.

    Returns:
        A populated :class:`Settings` instance.
    """
    root = project_root or Path(__file__).resolve().parent.parent
    load_dotenv(Path(env_file) if env_file else root / ".env")

    data_dir = Path(os.getenv("PDR_DATA_DIR", "data"))
    if not data_dir.is_absolute():
        data_dir = root / data_dir

    # Raw weights; ranking renormalizes over the sources that actually ran.
    weights = {
        SOURCE_GOOGLE_TRENDS: _env_float("WEIGHT_GOOGLE_TRENDS", 0.40),
        SOURCE_YOUTUBE: _env_float("WEIGHT_YOUTUBE", 0.20),
        SOURCE_REDDIT: _env_float("WEIGHT_REDDIT", 0.25),
        SOURCE_AMAZON: _env_float("WEIGHT_AMAZON", 0.15),
    }

    return Settings(
        data_dir=data_dir,
        log_level=os.getenv("PDR_LOG_LEVEL", "INFO").upper(),
        cache_ttl_minutes=_env_int("PDR_CACHE_TTL_MINUTES", 60),
        weights=weights,
        google_trends=GoogleTrendsSettings(
            enabled=_env_bool("GOOGLE_TRENDS_ENABLED", True),
            geo=os.getenv("GOOGLE_TRENDS_GEO", "US").strip(),
            hl=os.getenv("GOOGLE_TRENDS_HL", "en-US").strip() or "en-US",
        ),
        youtube=YouTubeSettings(
            api_key=os.getenv("YOUTUBE_API_KEY", "").strip(),
            daily_quota=_env_int("YOUTUBE_DAILY_QUOTA", 9000),
        ),
        reddit=RedditSettings(
            client_id=os.getenv("REDDIT_CLIENT_ID", "").strip(),
            client_secret=os.getenv("REDDIT_CLIENT_SECRET", "").strip(),
            user_agent=os.getenv(
                "REDDIT_USER_AGENT", "python:product-demand-radar:0.1.0"
            ).strip(),
            subreddits=_env_list(
                "REDDIT_SUBREDDITS",
                [
                    "gadgets",
                    "BuyItForLife",
                    "ProductPorn",
                    "shutupandtakemymoney",
                    "smarthome",
                ],
            ),
        ),
        amazon=AmazonSettings(
            enabled=_env_bool("AMAZON_ENABLED", True),
            delay_seconds=_env_float("AMAZON_DELAY_SECONDS", 5.0),
            categories=_env_list(
                "AMAZON_CATEGORIES", ["electronics", "home-garden", "hpc", "beauty"]
            ),
            try_movers=_env_bool("AMAZON_TRY_MOVERS", False),
        ),
        web=WebSettings(
            # Note the "" default: the web app is worldwide unless told
            # otherwise, independently of the CLI's GOOGLE_TRENDS_GEO.
            default_geo=os.getenv("WEB_DEFAULT_GEO", "").strip(),
            refresh_ttl_minutes=_env_int("WORLDWIDE_REFRESH_TTL_MINUTES", 120),
            geo_cache_ttl_minutes=_env_int("GEO_CACHE_TTL_MINUTES", 360),
            max_topics=_env_int("WEB_MAX_TOPICS", 10),
            days=_env_int("WEB_DAYS", 7),
            host=os.getenv("WEB_HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=_env_int("WEB_PORT", 8000),
            nominatim_user_agent=os.getenv("NOMINATIM_USER_AGENT", "").strip(),
            nominatim_contact=os.getenv("NOMINATIM_CONTACT", "").strip(),
        ),
    )
