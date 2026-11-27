"""FastAPI application factory.

This is an *additive* mode. ``main.py`` keeps working exactly as before; the
web app reuses the same settings, pipeline, storage and dashboard renderer,
and adds a long-running process around them.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from ..config import Settings, load_settings
from ..logging_setup import setup_logging
from .routes import router
from .service import RadarService

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(settings: Settings | None = None, *, configure_logging: bool = True) -> FastAPI:
    """Build the application.

    Args:
        settings: injected configuration; loaded from the environment when
            omitted. Tests pass their own so they never touch a real ``.env``
            or the developer's database.
        configure_logging: set up file + console logging. Off in tests.
    """
    settings = settings or load_settings()
    settings.ensure_dirs()
    if configure_logging:
        setup_logging(settings.log_level, log_file=settings.data_dir / "radar.log")

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        service = RadarService(settings)
        application.state.radar = service
        # Renders the cold-start page, then starts the background refresh
        # task. Startup does not wait for live data -- that is the whole
        # point of having a demo snapshot to serve in the meantime.
        await service.startup()
        try:
            yield
        finally:
            await service.shutdown()

    application = FastAPI(
        title="Product Demand Radar",
        description="What products people are talking about, worldwide and near you.",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    application.include_router(router)
    return application


app = create_app  # uvicorn --factory pdradar.web.app:app
