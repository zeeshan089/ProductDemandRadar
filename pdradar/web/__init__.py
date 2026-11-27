"""Live web app: the dashboard as a served page instead of a written file.

Run it with either of:

    python -m pdradar.web
    uvicorn webapp:app

``main.py`` is untouched by any of this.
"""

from __future__ import annotations

from .app import create_app
from .service import RadarService, Snapshot

__all__ = ["create_app", "RadarService", "Snapshot"]
