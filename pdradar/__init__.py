"""ProductDemandRadar -- discover what products people are talking about.

Aggregates free demand signals (Google Trends, YouTube, Reddit, Amazon public
pages) into a ranked, trend-aware view of what is hot right now, and renders
it as a rich terminal report plus an interactive HTML dashboard.
"""

from .config import Settings, load_settings
from .models import RunResult, Signal, TopicScore
from .pipeline import run_radar

__version__ = "0.1.0"

__all__ = [
    "Settings",
    "load_settings",
    "run_radar",
    "RunResult",
    "Signal",
    "TopicScore",
    "__version__",
]
