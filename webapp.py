#!/usr/bin/env python3
"""ASGI entry point for the Product Demand Radar web app.

    uvicorn webapp:app --host 127.0.0.1 --port 8000
    python -m pdradar.web            # same thing, reads WEB_HOST / WEB_PORT

This is additive: the CLI in ``main.py`` is unchanged and still the right
tool for one-off runs, scheduled jobs and the static HTML report.

Serving this publicly means every visitor shares one set of free-tier
quotas, which is why the app refreshes on a timer and caches per region
rather than fetching per request. See the "Running the web app" section of
the README before pointing real traffic at it.
"""

from __future__ import annotations

from pdradar.web import create_app

app = create_app()
