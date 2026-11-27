"""Turning browser coordinates into a geo scope the sources can actually use.

The "demand near me" button sends raw ``{lat, lon}``. This module does the
reverse geocoding **server-side** -- the browser never talks to Nominatim, so
the usage policy (identifying User-Agent, 1 req/sec, caching) is enforced in
one place we control rather than depending on client JS behaving.

All traffic goes through :class:`pdradar.net.HttpClient`, the same rate
limiter, retry and disk-cache machinery every source uses.

How far down we resolve
-----------------------
Country level by default, subdivision level only where Google Trends is
*known* to accept the code Nominatim hands us. Never city level: none of the
endpoints this project reads support it, and inventing it would misrepresent
the data.

The subdivision list below is empirical, because Trends' ``geo`` parameter is
undocumented. Two things were measured against the live explore endpoint:

* An unrecognised code is a hard ``HTTP 400``. Trends does not quietly fall
  back to the country, so guessing is not free.
* **France is the exception that makes the allowlist necessary.** Nominatim
  returns current ISO 3166-2 codes (``FR-IDF`` for Ile-de-France, ``FR-ARA``
  for Auvergne-Rhone-Alpes), but Trends still only accepts the *legacy*
  pre-2016 French region codes (``FR-J``, ``FR-V``). Every current French
  code is rejected, so France resolves to country level. Building a
  current-to-legacy mapping would be undocumented guesswork about which
  vintage of French regions Google is using, which is exactly the kind of
  thing that breaks silently and mislabels real data.

Verified working: ``US-CA``, ``US-NY``, ``US-TX``, ``GB-ENG``, ``GB-SCT``,
``GB-WLS``, ``IN-MH``, ``IN-KA``, ``IN-DL``, ``CA-ON``, ``CA-BC``,
``AU-NSW``, ``AU-VIC``, ``DE-BE``, ``DE-BY``, ``DE-NW``, ``IT-21``,
``IT-25``, ``ES-CT``, ``ES-MD``, ``BR-SP``, ``BR-RJ``, ``JP-13``, ``JP-27``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .config import Settings
from .net import HttpClient, ResponseCache, SourceUnavailableError

log = logging.getLogger(__name__)

NOMINATIM_REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"

#: Nominatim's usage policy caps anonymous use at one request per second.
NOMINATIM_MIN_INTERVAL = 1.1

#: zoom=8 asks for roughly "county / state district" detail, which is enough
#: for the country and subdivision fields without pinning a street address.
NOMINATIM_ZOOM = 8

#: Coordinates are rounded before the request. Two decimals is ~1.1 km, which
#: is coarse enough that neighbours share one cache entry (fewer requests to
#: a free service) and fine enough that the answer is still their region. It
#: also means we never send, log or cache a precise user location.
COORDINATE_PRECISION = 2

#: Countries where Google Trends accepts the ISO 3166-2 code Nominatim
#: returns. See the module docstring for why FR is absent despite being a
#: large, obvious candidate.
TRENDS_SUBDIVISION_COUNTRIES: frozenset[str] = frozenset(
    {"US", "GB", "IN", "CA", "AU", "DE", "IT", "ES", "BR", "JP"}
)

DEFAULT_USER_AGENT = "ProductDemandRadar/0.1 (+https://github.com/topics/demand-radar)"


class GeocodingError(RuntimeError):
    """Raised when coordinates cannot be turned into a usable geo scope."""


@dataclass(slots=True)
class ResolvedLocation:
    """What a pair of coordinates resolved to, and how localized it really is."""

    #: Scope to hand to :func:`pdradar.pipeline.run_radar`: "US-CA" or "FR".
    geo: str
    #: ISO 3166-1 alpha-2, used for YouTube's regionCode and Amazon's domain.
    country_code: str
    country_name: str
    #: Human label for the dashboard header, e.g. "California, United States".
    label: str
    subdivision_code: str = ""
    subdivision_name: str = ""
    #: Honest caveats to show in the UI rather than bury.
    notes: list[str] = field(default_factory=list)

    @property
    def is_subdivision(self) -> bool:
        return bool(self.subdivision_code) and self.geo == self.subdivision_code


def validate_coordinates(lat: float, lon: float) -> tuple[float, float]:
    """Range-check and round coordinates. Raises :class:`GeocodingError`."""
    try:
        lat_f, lon_f = float(lat), float(lon)
    except (TypeError, ValueError) as exc:
        raise GeocodingError("latitude and longitude must be numbers") from exc
    if not (-90.0 <= lat_f <= 90.0) or not (-180.0 <= lon_f <= 180.0):
        raise GeocodingError("coordinates out of range")
    return round(lat_f, COORDINATE_PRECISION), round(lon_f, COORDINATE_PRECISION)


def build_user_agent(settings: Settings) -> str:
    """User-Agent for Nominatim, identifying the app and a contact.

    Nominatim actively rejects placeholder contacts: any User-Agent containing
    ``example.com`` gets ``403 Access denied`` (measured, not guessed). That
    is why ``.env.example`` ships a ``yourdomain.com`` placeholder instead of
    the usual ``example.com`` one.
    """
    agent = settings.web.nominatim_user_agent or DEFAULT_USER_AGENT
    contact = settings.web.nominatim_contact
    if contact and contact not in agent:
        agent = f"{agent} (contact: {contact})"
    return agent


def build_client(settings: Settings) -> HttpClient:
    """An :class:`HttpClient` configured for Nominatim's usage policy."""
    return HttpClient(
        "nominatim",
        min_interval=NOMINATIM_MIN_INTERVAL,
        cache=ResponseCache(settings.cache_dir, settings.cache_ttl_minutes),
        headers={
            "User-Agent": build_user_agent(settings),
            "Accept": "application/json",
        },
    )


def reverse_geocode(
    settings: Settings, lat: float, lon: float, client: HttpClient | None = None
) -> dict:
    """Reverse geocode coordinates to a Nominatim ``jsonv2`` payload.

    Args:
        client: reuse an open client; one is created and closed otherwise.

    Raises:
        GeocodingError: coordinates are invalid, unmappable (mid-ocean), or
            the service is unreachable.
    """
    lat, lon = validate_coordinates(lat, lon)
    owned = client is None
    client = client or build_client(settings)
    try:
        payload = client.get_json(
            NOMINATIM_REVERSE_URL,
            params={
                "format": "jsonv2",
                "lat": lat,
                "lon": lon,
                "zoom": NOMINATIM_ZOOM,
                "addressdetails": 1,
            },
        )
    except SourceUnavailableError as exc:
        raise GeocodingError(f"reverse geocoding unavailable: {exc}") from exc
    finally:
        if owned:
            client.close()

    if not isinstance(payload, dict):
        raise GeocodingError("reverse geocoding returned an unexpected payload")
    if payload.get("error"):
        # Nominatim answers 200 with {"error": "Unable to geocode"} for
        # coordinates in the middle of an ocean.
        raise GeocodingError(f"no place found for those coordinates ({payload['error']})")
    return payload


def resolve_from_payload(payload: dict) -> ResolvedLocation:
    """Turn a Nominatim payload into a geo scope. Pure, so it is easy to test."""
    address = payload.get("address") or {}

    country_code = str(address.get("country_code") or "").upper()
    if len(country_code) != 2:
        raise GeocodingError("could not determine a country for those coordinates")
    country_name = str(address.get("country") or country_code)

    subdivision_code = str(address.get("ISO3166-2-lvl4") or "").upper()
    subdivision_name = str(
        address.get("state") or address.get("province") or address.get("region") or ""
    )

    notes: list[str] = []
    geo = country_code

    if subdivision_code.startswith(f"{country_code}-"):
        if country_code in TRENDS_SUBDIVISION_COUNTRIES:
            geo = subdivision_code
        else:
            notes.append(
                f"Google Trends does not accept region codes for {country_name}; "
                "showing country-level demand"
            )

    if geo == subdivision_code and subdivision_name:
        label = f"{subdivision_name}, {country_name}"
    else:
        label = country_name

    return ResolvedLocation(
        geo=geo,
        country_code=country_code,
        country_name=country_name,
        label=label,
        subdivision_code=subdivision_code,
        subdivision_name=subdivision_name,
        notes=notes,
    )


def resolve_location(
    settings: Settings, lat: float, lon: float, client: HttpClient | None = None
) -> ResolvedLocation:
    """Coordinates -> a geo scope the pipeline can run, with caveats attached."""
    location = resolve_from_payload(reverse_geocode(settings, lat, lon, client=client))
    log.info(
        "geo: (%.2f, %.2f) -> %s (%s)", lat, lon, location.geo, location.label
    )
    return location
