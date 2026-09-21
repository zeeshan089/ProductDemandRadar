"""Presentation layer: rich terminal output and the interactive HTML report."""

from .dashboard import render_dashboard
from .terminal import render_report, sparkline

__all__ = ["render_dashboard", "render_report", "sparkline"]
