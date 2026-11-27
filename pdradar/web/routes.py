"""HTTP surface.

Four endpoints, and the interesting property is what is *missing* from them:
none of the GET handlers can start a network fetch. They read a rendered
snapshot and return it. Only ``POST /api/near-me`` may cause a live run, and
even that one prefers the per-geo cache.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from ..geo import GeocodingError, resolve_location
from .service import RadarService

log = logging.getLogger(__name__)

router = APIRouter()


class NearMeRequest(BaseModel):
    """Raw browser coordinates.

    Only the coordinates are accepted; the country is resolved server-side so
    a client cannot pick its own geo scope and make us fetch arbitrary
    regions on demand.
    """

    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)


def _service(request: Request) -> RadarService:
    return request.app.state.radar


@router.get("/", response_class=HTMLResponse)
async def index(request: Request, geo: str | None = Query(default=None)) -> HTMLResponse:
    """The dashboard.

    Always answers from cache, so it stays fast no matter what the sources
    are doing. Before the first worldwide run finishes that cache holds the
    synthetic demo dataset, clearly banner-labelled, and the page swaps
    itself over as soon as real data lands.
    """
    service = _service(request)
    snapshot = service.current_snapshot(geo)
    return HTMLResponse(service.render_page(snapshot))


@router.get("/api/status")
async def status(request: Request) -> JSONResponse:
    """Whether real data has landed yet. Polled by the cold-start page."""
    return JSONResponse(_service(request).status())


@router.get("/api/snapshot")
async def snapshot(
    request: Request, geo: str = Query(default="")
) -> JSONResponse:
    """A rendered dashboard fragment for an already-cached geo.

    Deliberately read-only: an unknown geo is a 404 rather than an invitation
    to start a fetch, which keeps this endpoint unusable as a way to make the
    server hammer its sources.
    """
    service = _service(request)
    cached = service.snapshot_for(geo)
    if cached is None:
        if geo:
            raise HTTPException(status_code=404, detail=f"no snapshot for geo {geo!r}")
        cached = service.demo_snapshot
    return JSONResponse(
        {
            "ok": True,
            "cached": True,
            "html": service.render_fragment(cached),
            **service.describe(cached),
        }
    )


@router.post("/api/near-me")
async def near_me(request: Request, payload: NearMeRequest) -> JSONResponse:
    """Coordinates in, a dashboard for the surrounding region out.

    Reverse geocoding happens here rather than in the browser so that
    Nominatim's usage policy (identifying User-Agent, one request per second,
    caching) is enforced by code we control.

    A repeat click for a region fetched inside ``GEO_CACHE_TTL_MINUTES``
    returns the cached render immediately. Otherwise this waits on the global
    refresh lock and runs the pipeline, which is why the button shows a
    spinner rather than pretending to be instant.
    """
    service = _service(request)
    settings = service.settings

    try:
        location = await asyncio.to_thread(
            resolve_location, settings, payload.lat, payload.lon
        )
    except GeocodingError as exc:
        log.info("near-me: could not resolve coordinates: %s", exc)
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    snapshot, from_cache = await service.ensure_snapshot(
        location.geo,
        max_age_minutes=settings.web.geo_cache_ttl_minutes,
        label=location.label,
        location=location,
    )
    return JSONResponse(
        {
            "ok": True,
            "cached": from_cache,
            "html": service.render_fragment(snapshot),
            **service.describe(snapshot),
        }
    )
