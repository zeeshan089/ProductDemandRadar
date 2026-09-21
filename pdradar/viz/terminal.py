"""Rich terminal report.

Designed so the answer to "what is hot right now" is readable in three
seconds: a ranked table, unicode sparklines for shape, colour-coded momentum,
and a source-health panel so you always know which signals were actually live.
"""

from __future__ import annotations

from rich.box import ROUNDED, SIMPLE_HEAD
from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ..config import SOURCE_LABELS, Settings
from ..models import (
    DIRECTION_COOLING,
    DIRECTION_FALLING,
    DIRECTION_RISING,
    DIRECTION_STEADY,
    DIRECTION_SURGING,
    RunResult,
    TopicScore,
)
from ..ranking import summarize

# Eight-level block ramp for sparklines.
SPARK_CHARS = "▁▂▃▄▅▆▇█"

DIRECTION_STYLE: dict[str, tuple[str, str]] = {
    DIRECTION_SURGING: ("bold green", "▲▲ surging"),
    DIRECTION_RISING: ("green", "▲ rising"),
    DIRECTION_STEADY: ("dim white", "▬ steady"),
    DIRECTION_COOLING: ("yellow", "▼ cooling"),
    DIRECTION_FALLING: ("red", "▼▼ falling"),
}

STATE_STYLE: dict[str, tuple[str, str]] = {
    "ok": ("green", "● live"),
    "degraded": ("yellow", "● partial"),
    "failed": ("red", "● failed"),
    "skipped": ("dim", "○ skipped"),
}


def sparkline(values: list[float], width: int = 20) -> str:
    """Render numbers as a compact unicode sparkline.

    Down-samples by bucket averaging when the series is longer than ``width``,
    which preserves overall shape better than truncating.
    """
    clean = [v for v in values if v is not None]
    if not clean:
        return "no history"
    if len(clean) > width:
        bucket = len(clean) / width
        clean = [
            sum(clean[int(i * bucket) : max(int((i + 1) * bucket), int(i * bucket) + 1)])
            / max(
                len(clean[int(i * bucket) : max(int((i + 1) * bucket), int(i * bucket) + 1)]),
                1,
            )
            for i in range(width)
        ]
    low, high = min(clean), max(clean)
    if high - low < 1e-9:
        return SPARK_CHARS[3] * len(clean)  # flat line, mid-height
    span = high - low
    return "".join(
        SPARK_CHARS[min(int((value - low) / span * (len(SPARK_CHARS) - 1)), len(SPARK_CHARS) - 1)]
        for value in clean
    )


def _score_bar(score: float, width: int = 12) -> Text:
    """Horizontal bar for a 0-100 score, coloured by intensity."""
    filled = int(round(score / 100 * width))
    style = "bright_green" if score >= 66 else "yellow" if score >= 33 else "bright_red"
    bar = Text("█" * filled, style=style)
    bar.append("░" * (width - filled), style="grey30")
    return bar


def _rank_delta_text(score: TopicScore) -> Text:
    """Render movement versus the previous run."""
    if score.is_new:
        return Text("NEW", style="bold magenta")
    delta = score.rank_delta or 0
    if delta > 0:
        return Text(f"+{delta}", style="green")
    if delta < 0:
        return Text(str(delta), style="red")
    return Text("—", style="dim")


def render_header(console: Console, run: RunResult) -> None:
    """Print the run banner with mode, window and headline stats."""
    stats = summarize(run.scores)
    hottest = stats["hottest"]
    riser = stats["top_riser"]

    lines = Text()
    lines.append("PRODUCT DEMAND RADAR\n", style="bold white on blue")
    lines.append("mode     ", style="dim")
    lines.append(run.mode, style="bold cyan")
    lines.append("   window ", style="dim")
    lines.append(f"{run.days}d", style="bold cyan")
    lines.append("   topics ", style="dim")
    lines.append(f"{stats['topics']}", style="bold cyan")
    lines.append("   took ", style="dim")
    lines.append(f"{run.duration_seconds:.1f}s\n", style="bold cyan")

    if hottest is not None:
        lines.append("hottest  ", style="dim")
        lines.append(f"{hottest.display_name} ", style="bold bright_white")
        lines.append(f"({hottest.composite:.0f}/100)\n", style="bright_green")
    if riser is not None:
        lines.append("top riser ", style="dim")
        lines.append(f"{riser.display_name} ", style="bold bright_white")
        lines.append(f"({riser.momentum_pct:+.0f}%)", style="bright_green")

    console.print(Panel(lines, box=ROUNDED, border_style="blue", padding=(0, 1)))


def render_leaderboard(console: Console, run: RunResult, limit: int = 15) -> None:
    """Print the ranked hot-products table."""
    if not run.scores:
        console.print(
            Panel(
                "No topics scored. Check source status above, then try "
                "different keywords or a longer --days window.",
                title="no results",
                border_style="yellow",
            )
        )
        return

    # Terminals are narrow and the rank + product name must never be the
    # columns that get squeezed, so extras are added only when they fit.
    width = console.width
    show_bar = width >= 96
    show_spark = width >= 84
    show_extras = width >= 118        # rank movement + source coverage

    table = Table(
        title="WHAT PEOPLE ARE TALKING ABOUT RIGHT NOW",
        title_style="bold bright_white",
        box=SIMPLE_HEAD,
        header_style="bold cyan",
        padding=(0, 1),
    )
    table.add_column("#", justify="right", width=3, style="dim")
    table.add_column("Product / Topic", style="bold", min_width=18, max_width=32, overflow="ellipsis")
    table.add_column("Score", justify="right", width=5)
    if show_bar:
        table.add_column("", width=12)                      # score bar
    if show_spark:
        table.add_column("Trend", width=16, style="cyan", no_wrap=True)
    table.add_column("Mom.", justify="right", width=7)
    table.add_column("Direction", width=11, no_wrap=True)
    if show_extras:
        table.add_column("Move", justify="right", width=5)
        table.add_column("Src", justify="center", width=5, style="dim")

    usable = len(run.usable_sources()) or 1
    for score in run.scores[:limit]:
        style, label = DIRECTION_STYLE.get(score.direction, ("white", score.direction))
        row: list[str | Text] = [
            str(score.rank),
            score.display_name,
            f"{score.composite:.1f}",
        ]
        if show_bar:
            row.append(_score_bar(score.composite))
        if show_spark:
            row.append(sparkline(score.sparkline, width=16))
        row.append(
            Text(
                f"{score.momentum_pct:+.0f}%" if score.momentum else "—",
                style=style if score.momentum else "dim",
            )
        )
        row.append(Text(label, style=style))
        if show_extras:
            row.append(_rank_delta_text(score))
            row.append(f"{len(score.source_scores)}/{usable}")
        table.add_row(*row)

    console.print(table)


def render_source_health(console: Console, run: RunResult, settings: Settings) -> None:
    """Print per-source outcome, request count and timing."""
    table = Table(
        title="SOURCE HEALTH",
        title_style="bold bright_white",
        box=SIMPLE_HEAD,
        header_style="bold cyan",
        padding=(0, 1),
    )
    table.add_column("Source", style="bold", width=14)
    table.add_column("State", width=9)
    table.add_column("Sig", justify="right", width=4)
    table.add_column("Req", justify="right", width=4)
    table.add_column("Time", justify="right", width=6)
    table.add_column("Wt", justify="right", width=4, style="dim")
    table.add_column("Detail", style="dim", overflow="fold", max_width=44)

    for status in run.statuses:
        style, label = STATE_STYLE.get(status.state, ("white", status.state))
        table.add_row(
            SOURCE_LABELS.get(status.source, status.source),
            Text(label, style=style),
            str(status.signals),
            str(status.requests),
            f"{status.elapsed_seconds:.1f}s",
            f"{settings.weights.get(status.source, 0):.2f}",
            status.detail or "—",
        )

    console.print(table)


def render_evidence(console: Console, run: RunResult, limit: int = 3) -> None:
    """Show real discussions/listings behind the top topics."""
    top = [s for s in run.scores[:limit] if s.evidence or s.related_queries]
    if not top:
        return

    blocks = []
    for score in top:
        body = Text()
        body.append(f"{score.display_name}\n", style="bold bright_white")
        for item in score.evidence[:3]:
            body.append(f"  [{SOURCE_LABELS.get(item.source, item.source)}] ", style="cyan")
            body.append(f"{item.title[:90]}\n", style="white")
            if item.detail:
                body.append(f"      {item.detail}\n", style="dim")
        if score.related_queries:
            body.append("  rising queries: ", style="cyan")
            body.append(", ".join(score.related_queries[:6]) + "\n", style="dim")
        blocks.append(body)

    console.print(
        Panel(
            Group(*blocks),
            title="WHY THESE RANKED (live evidence)",
            title_align="left",
            border_style="grey37",
            box=ROUNDED,
            padding=(0, 1),
        )
    )


def render_report(
    console: Console, run: RunResult, settings: Settings, *, limit: int = 15
) -> None:
    """Render the full terminal report."""
    console.print()
    render_header(console, run)
    render_leaderboard(console, run, limit=limit)
    console.print()
    render_source_health(console, run, settings)
    render_evidence(console, run)
