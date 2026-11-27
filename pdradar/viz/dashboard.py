"""Interactive HTML dashboard.

Produces one self-contained file (charts inlined, no server, no build step)
that a non-technical person can open and immediately understand.

Layout, top to bottom, follows a deliberate visual hierarchy:

1. KPI strip -- the four numbers that matter.
2. Leaderboard -- ranked hot products with sparkline + momentum badges.
3. Interest over time -- the actual trend curves.
4. Rising vs falling -- diverging bars, green right / red left.
5. Source comparison -- stacked contributions plus a topic x source heatmap.
6. Evidence cards -- real posts/videos/listings, so scores are auditable.
7. Source health -- which signals were live for this run.

Layout lives in the Jinja templates next door (``templates/page.html`` and
``templates/_body.html``); this module stays responsible for the numbers.
That split is what lets :mod:`pdradar.web` re-render the same dashboard per
request for a different region without duplicating any of the chart logic --
both paths call :func:`build_context` and then one of the render functions.
"""

from __future__ import annotations

import html
import logging
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Sequence

import plotly.graph_objects as go
from jinja2 import Environment, FileSystemLoader, select_autoescape
from plotly.offline import get_plotlyjs
from plotly.subplots import make_subplots

from ..config import (
    SOURCE_COLORS,
    SOURCE_GOOGLE_TRENDS,
    SOURCE_LABELS,
    SOURCE_REDDIT,
    Settings,
)
from ..models import (
    DIRECTION_COLORS,
    DIRECTION_COOLING,
    DIRECTION_FALLING,
    DIRECTION_RISING,
    DIRECTION_SURGING,
    RunResult,
    TopicScore,
)
from ..ranking import summarize
from ..storage import Storage

log = logging.getLogger(__name__)

# Dark "radar" palette, shared by every chart and the surrounding CSS.
BG = "#0b1020"
PANEL = "#141a2e"
GRID = "#242c45"
TEXT = "#e8ecf5"
MUTED = "#8b95ab"
ACCENT = "#4cc9f0"

PLOT_LAYOUT = dict(
    paper_bgcolor="rgba(0,0,0,0)",
    plot_bgcolor="rgba(0,0,0,0)",
    font=dict(family="Inter, -apple-system, Segoe UI, sans-serif", color=TEXT, size=13),
    margin=dict(l=60, r=30, t=30, b=50),
    hoverlabel=dict(bgcolor=PANEL, bordercolor=GRID, font_size=12),
    xaxis=dict(gridcolor=GRID, zerolinecolor=GRID, linecolor=GRID),
    yaxis=dict(gridcolor=GRID, zerolinecolor=GRID, linecolor=GRID),
)

CHART_CONFIG = {"displayModeBar": False, "responsive": True}


def _fig_to_div(fig: go.Figure, div_id: str) -> str:
    """Serialize a figure to a div, without re-embedding plotly.js each time."""
    fig.update_layout(**PLOT_LAYOUT)
    return fig.to_html(
        include_plotlyjs=False, full_html=False, div_id=div_id, config=CHART_CONFIG
    )


def _svg_sparkline(values: list[float], width: int = 120, height: int = 28) -> str:
    """Inline SVG sparkline for leaderboard rows (cheaper than a Plotly chart)."""
    clean = [v for v in values if v is not None]
    if len(clean) < 2:
        return '<span class="nodata">no history</span>'
    low, high = min(clean), max(clean)
    span = (high - low) or 1.0
    step = width / (len(clean) - 1)
    points = " ".join(
        f"{i * step:.1f},{height - ((v - low) / span) * (height - 4) - 2:.1f}"
        for i, v in enumerate(clean)
    )
    rising = clean[-1] >= clean[0]
    color = "#00e58a" if rising else "#ff5c7a"
    return (
        f'<svg class="spark" viewBox="0 0 {width} {height}" width="{width}" '
        f'height="{height}" preserveAspectRatio="none">'
        f'<polyline points="{points}" fill="none" stroke="{color}" '
        f'stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/></svg>'
    )


# --- charts -----------------------------------------------------------------
def chart_interest_over_time(
    scores: list[TopicScore], storage: Storage, limit: int = 8
) -> str:
    """Multi-line chart of stored interest history for the top topics.

    Prefers the Google Trends curve, because its 0-100 index is genuinely
    comparable *between* topics. When a topic has no Trends history we fall
    back to its blended curve rescaled to the same 0-100 range -- mixing raw
    units (YouTube views/day alongside a Trends index) on one axis would make
    the chart meaningless.
    """
    fig = go.Figure()
    plotted = 0

    for score in scores[:limit]:
        points = storage.load_timeseries(
            score.topic_key, source=SOURCE_GOOGLE_TRENDS, limit_days=120
        )
        if len(points) < 2:
            points = storage.load_timeseries(score.topic_key, limit_days=120)
            peak = max((p.value for p in points), default=0.0)
            if peak > 0:
                for point in points:
                    point.value = point.value / peak * 100.0
        if len(points) < 2:
            continue
        fig.add_trace(
            go.Scatter(
                x=[p.point_date for p in points],
                y=[p.value for p in points],
                mode="lines",
                name=score.display_name[:28],
                line=dict(width=2.5, shape="spline", smoothing=0.6),
                hovertemplate="<b>%{fullData.name}</b><br>%{x|%b %d}: %{y:.0f}<extra></extra>",
            )
        )
        plotted += 1

    if plotted == 0:
        return _empty_state(
            "No time series yet",
            "Google Trends provides the interest curve. Run again with "
            "Google Trends enabled, or over a longer --days window.",
        )

    fig.update_layout(
        height=420,
        hovermode="x unified",
        legend=dict(orientation="h", y=-0.18, x=0, bgcolor="rgba(0,0,0,0)"),
        yaxis_title="Relative interest (0-100)",
    )
    return _fig_to_div(fig, "chart-interest")


def chart_rising_falling(scores: list[TopicScore], limit: int = 16) -> str:
    """Diverging horizontal bars: momentum, risers right, fallers left."""
    movers = [s for s in scores if abs(s.momentum) > 0.01]
    if not movers:
        return _empty_state(
            "No movement detected",
            "Momentum needs at least two comparable points per topic. "
            "It becomes meaningful after a few runs.",
        )

    movers = sorted(movers, key=lambda s: s.momentum)[-limit:]
    values = [s.momentum_pct for s in movers]

    fig = go.Figure(
        go.Bar(
            x=values,
            y=[s.display_name[:34] for s in movers],
            orientation="h",
            marker=dict(
                color=[DIRECTION_COLORS.get(s.direction, MUTED) for s in movers],
                line=dict(width=0),
            ),
            text=[f"{v:+.0f}%" for v in values],
            textposition="outside",
            textfont=dict(size=11),
            hovertemplate="<b>%{y}</b><br>momentum %{x:+.0f}%<extra></extra>",
        )
    )
    fig.add_vline(x=0, line_width=1, line_color=GRID)
    fig.update_layout(
        height=max(320, 34 * len(movers)),
        xaxis_title="Momentum (recent window vs. previous)",
        showlegend=False,
    )
    return _fig_to_div(fig, "chart-movers")


def chart_source_comparison(scores: list[TopicScore], limit: int = 10) -> str:
    """Stacked weighted contributions plus a topic x source intensity heatmap."""
    top = scores[:limit]
    if not top:
        return _empty_state("No source data", "No signals were collected this run.")

    sources = sorted({s for score in top for s in score.source_scores})
    labels = [s.display_name[:26] for s in top]

    fig = make_subplots(
        rows=1,
        cols=2,
        column_widths=[0.55, 0.45],
        subplot_titles=(
            "Weighted contribution to score",
            "Per-source intensity (0-100, blank = source had no data)",
        ),
        horizontal_spacing=0.12,
    )

    for source in sources:
        fig.add_trace(
            go.Bar(
                name=SOURCE_LABELS.get(source, source),
                x=labels,
                y=[score.source_breakdown.get(source, 0.0) for score in top],
                marker_color=SOURCE_COLORS.get(source, ACCENT),
                hovertemplate="<b>%{x}</b><br>%{fullData.name}: %{y:.1f} pts<extra></extra>",
            ),
            row=1,
            col=1,
        )

    fig.add_trace(
        go.Heatmap(
            # None (not 0.0) for sources that never saw the topic: a black
            # "zero" cell would claim the source looked and found nothing.
            z=[
                [score.source_scores.get(source) for source in sources]
                for score in top
            ],
            x=[SOURCE_LABELS.get(s, s) for s in sources],
            y=labels,
            colorscale=[[0, "#1b2238"], [0.5, "#2a6ea8"], [1.0, "#4cc9f0"]],
            showscale=False,
            hoverongaps=False,
            zmin=0,
            zmax=100,
            xgap=2,
            ygap=2,
            hovertemplate="<b>%{y}</b><br>%{x}: %{z:.0f}/100<extra></extra>",
        ),
        row=1,
        col=2,
    )

    fig.update_layout(
        barmode="stack",
        height=max(400, 38 * len(top)),
        legend=dict(orientation="h", y=-0.22, x=0, bgcolor="rgba(0,0,0,0)"),
        margin=dict(l=60, r=30, t=50, b=90),
    )
    fig.update_xaxes(tickangle=-25, gridcolor=GRID, row=1, col=1)
    fig.update_yaxes(gridcolor=GRID, row=1, col=1, title_text="Score points")
    # Gridlines would show through the heatmap's intentionally blank cells.
    fig.update_xaxes(showgrid=False, row=1, col=2)
    fig.update_yaxes(autorange="reversed", showgrid=False, row=1, col=2)
    for annotation in fig.layout.annotations:
        annotation.font.size = 12
        annotation.font.color = MUTED
    return _fig_to_div(fig, "chart-sources")


def chart_score_history(scores: list[TopicScore], storage: Storage, limit: int = 6) -> str:
    """Composite score across previous runs -- the payoff for recurring runs."""
    fig = go.Figure()
    plotted = 0

    for score in scores[:limit]:
        history = storage.composite_history(score.topic_key, limit=30)
        if len(history) < 2:
            continue
        fig.add_trace(
            go.Scatter(
                x=[datetime.fromisoformat(ts) for ts, _ in history],
                y=[value for _, value in history],
                mode="lines+markers",
                name=score.display_name[:28],
                line=dict(width=2.5),
                marker=dict(size=6),
                hovertemplate="<b>%{fullData.name}</b><br>%{x|%b %d %H:%M}: %{y:.1f}<extra></extra>",
            )
        )
        plotted += 1

    if plotted == 0:
        return _empty_state(
            "Only one run so far",
            "Run the radar again (or schedule it) to unlock run-over-run "
            "score tracking and rank movement.",
        )

    fig.update_layout(
        height=340,
        hovermode="x unified",
        yaxis_title="Composite score",
        legend=dict(orientation="h", y=-0.2, x=0, bgcolor="rgba(0,0,0,0)"),
    )
    return _fig_to_div(fig, "chart-history")


def _empty_state(title: str, detail: str) -> str:
    """Friendly placeholder instead of a broken-looking blank chart."""
    return (
        f'<div class="empty"><div class="empty-title">{html.escape(title)}</div>'
        f'<div class="empty-detail">{html.escape(detail)}</div></div>'
    )


# --- HTML blocks ------------------------------------------------------------
def _kpi_strip(run: RunResult) -> str:
    stats = summarize(run.scores)
    hottest: TopicScore | None = stats["hottest"]  # type: ignore[assignment]
    riser: TopicScore | None = stats["top_riser"]  # type: ignore[assignment]
    live = [s for s in run.statuses if s.is_usable and s.signals > 0]

    cards = [
        (
            "Hottest right now",
            html.escape(hottest.display_name) if hottest else "—",
            f"score {hottest.composite:.0f}/100" if hottest else "no data",
            "hot",
        ),
        (
            "Biggest riser",
            html.escape(riser.display_name) if riser else "—",
            f"{riser.momentum_pct:+.0f}% momentum" if riser else "no movement yet",
            "up",
        ),
        (
            "Topics tracked",
            str(stats["topics"]),
            f"{stats['rising_count']} rising / {stats['falling_count']} cooling",
            "neutral",
        ),
        (
            "Live sources",
            f"{len(live)}/{len(run.statuses)}",
            ", ".join(SOURCE_LABELS.get(s.source, s.source) for s in live) or "none",
            "neutral",
        ),
    ]
    return "".join(
        f'<div class="kpi kpi-{tone}"><div class="kpi-label">{label}</div>'
        f'<div class="kpi-value">{value}</div>'
        f'<div class="kpi-sub">{html.escape(str(sub))}</div></div>'
        for label, value, sub, tone in cards
    )


def _direction_badge(score: TopicScore) -> str:
    """Badge whose arrow and label both come from the direction bucket.

    Deriving the arrow from the raw momentum sign instead produces
    contradictions like "down-arrow steady" for a topic at -3%.
    """
    glyphs = {
        DIRECTION_SURGING: ("&#9650;&#9650;", "surging"),
        DIRECTION_RISING: ("&#9650;", "rising"),
        DIRECTION_COOLING: ("&#9660;", "cooling"),
        DIRECTION_FALLING: ("&#9660;&#9660;", "falling"),
    }
    arrow, label = glyphs.get(score.direction, ("&#9644;", "steady"))
    color = DIRECTION_COLORS.get(score.direction, MUTED)
    return (
        f'<span class="badge" style="color:{color};border-color:{color}33;'
        f'background:{color}14">{arrow} {label}</span>'
    )


def _move_cell(score: TopicScore) -> str:
    if score.is_new:
        return '<span class="move new">NEW</span>'
    delta = score.rank_delta or 0
    if delta > 0:
        return f'<span class="move up">&#9650; {delta}</span>'
    if delta < 0:
        return f'<span class="move down">&#9660; {abs(delta)}</span>'
    return '<span class="move flat">&mdash;</span>'


def _source_chips(score: TopicScore, geo: str = "") -> str:
    """Per-source score chips for one topic.

    Reddit has no free geo-scoping, so in a regional run its contribution is
    still global. The chip says so: a silent "Reddit 82" under a heading that
    reads "Demand in California" would be a straightforward lie.
    """
    chips = []
    for source, value in sorted(
        score.source_scores.items(), key=lambda kv: kv[1], reverse=True
    ):
        color = SOURCE_COLORS.get(source, ACCENT)
        label = html.escape(SOURCE_LABELS.get(source, source))
        scope = (
            '<em class="chip-scope">global</em>'
            if geo and source == SOURCE_REDDIT
            else ""
        )
        chips.append(
            f'<span class="chip" style="background:{color}22;color:{color}">'
            f"{label} {value:.0f}{scope}</span>"
        )
    return "".join(chips)


def _leaderboard(run: RunResult, limit: int = 20) -> str:
    """The desktop leaderboard table (>= 640px; see :func:`_leaderboard_cards`)."""
    if not run.scores:
        return _empty_state(
            "No topics scored",
            "Every source was skipped or returned nothing. Check the source "
            "health table below and your .env keys.",
        )

    rows = []
    for score in run.scores[:limit]:
        source_chips = _source_chips(score, run.geo)
        rank_class = "rank top3" if score.rank <= 3 else "rank"
        rows.append(
            f"""
            <tr>
              <td class="{rank_class}">{score.rank}</td>
              <td class="topic">
                <div class="topic-name">{html.escape(score.display_name)}</div>
                <div class="chips">{source_chips}</div>
              </td>
              <td class="score">
                <div class="score-value">{score.composite:.1f}</div>
                <div class="score-bar"><span style="width:{max(score.composite, 1):.0f}%"></span></div>
              </td>
              <td class="sparkcell">{_svg_sparkline(score.sparkline)}</td>
              <td class="momentum">{score.momentum_pct:+.0f}%</td>
              <td>{_direction_badge(score)}</td>
              <td class="movecell">{_move_cell(score)}</td>
              <td class="conf">{score.confidence * 100:.0f}%</td>
            </tr>
            """
        )

    # The fixed-width score/sparkline/momentum columns add up to roughly
    # 700px, which still overflows a 768px tablet once page padding is
    # taken off. Cards take over below 640px; in the band between, the
    # scroll wrapper keeps the overflow inside the panel.
    return f"""
    <div class="table-scroll board-scroll">
      <table class="board">
        <thead>
          <tr>
            <th>#</th><th>Product / Topic</th><th>Score</th><th>Trend</th>
            <th>Momentum</th><th>Direction</th><th>Move</th><th>Agreement</th>
          </tr>
        </thead>
        <tbody>{"".join(rows)}</tbody>
      </table>
    </div>
    """


def _leaderboard_cards(run: RunResult, limit: int = 20) -> str:
    """The same leaderboard as a stacked card list, for narrow viewports.

    A table with fixed-width score, sparkline, momentum, move and agreement
    columns cannot fit a 375px phone: hiding columns (what the old 760px
    breakpoint did) drops information without fixing the overflow. Stacking
    instead keeps every field and needs no horizontal scrolling.

    The markup reuses the ``.card`` visual language already established by
    the evidence section, and the row internals -- sparkline, direction
    badge, rank move, source chips -- are the exact same helpers the table
    uses, so the two views cannot drift apart.
    """
    if not run.scores:
        return ""

    cards = []
    for score in run.scores[:limit]:
        rank_class = "bc-rank top3" if score.rank <= 3 else "bc-rank"
        cards.append(
            f"""
            <li class="card board-card">
              <div class="bc-head">
                <span class="{rank_class}">{score.rank}</span>
                <span class="bc-name">{html.escape(score.display_name)}</span>
                {_move_cell(score)}
              </div>
              <div class="bc-score">
                <span class="bc-score-value">{score.composite:.1f}</span>
                <span class="bc-score-unit">/ 100</span>
                <div class="score-bar">
                  <span style="width:{max(score.composite, 1):.0f}%"></span>
                </div>
              </div>
              <div class="bc-metrics">
                <div class="bc-metric">
                  <span class="bc-label">Trend</span>
                  <span class="bc-value">{_svg_sparkline(score.sparkline, width=88, height=24)}</span>
                </div>
                <div class="bc-metric">
                  <span class="bc-label">Momentum</span>
                  <span class="bc-value bc-num">{score.momentum_pct:+.0f}%</span>
                </div>
                <div class="bc-metric">
                  <span class="bc-label">Direction</span>
                  <span class="bc-value">{_direction_badge(score)}</span>
                </div>
                <div class="bc-metric">
                  <span class="bc-label">Agreement</span>
                  <span class="bc-value bc-num">{score.confidence * 100:.0f}%</span>
                </div>
              </div>
              <div class="chips">{_source_chips(score, run.geo)}</div>
            </li>
            """
        )
    return f'<ol class="board-cards">{"".join(cards)}</ol>'


def _evidence_cards(run: RunResult, limit: int = 6) -> str:
    cards = []
    for score in run.scores[:limit]:
        if not score.evidence and not score.related_queries:
            continue
        items = "".join(
            f'<li><span class="src" style="color:{SOURCE_COLORS.get(e.source, ACCENT)}">'
            f"{html.escape(SOURCE_LABELS.get(e.source, e.source))}</span>"
            + (
                f'<a href="{html.escape(e.url)}" target="_blank" rel="noopener">'
                f"{html.escape(e.title)}</a>"
                if e.url
                else f"<span>{html.escape(e.title)}</span>"
            )
            + (f'<span class="detail">{html.escape(e.detail)}</span>' if e.detail else "")
            + "</li>"
            for e in score.evidence[:4]
        )
        related = (
            '<div class="related"><span>rising queries</span>'
            + "".join(
                f'<em>{html.escape(q)}</em>' for q in score.related_queries[:6]
            )
            + "</div>"
            if score.related_queries
            else ""
        )
        cards.append(
            f"""
            <div class="card">
              <div class="card-head">
                <span class="card-rank">#{score.rank}</span>
                <span class="card-title">{html.escape(score.display_name)}</span>
                {_direction_badge(score)}
              </div>
              <ul class="ev">{items}</ul>
              {related}
            </div>
            """
        )
    if not cards:
        return _empty_state(
            "No evidence captured",
            "Evidence comes from Reddit posts, YouTube videos and Amazon "
            "listings. Configure those sources to see receipts here.",
        )
    return f'<div class="cards">{"".join(cards)}</div>'


def _source_health(run: RunResult, settings: Settings) -> str:
    state_colors = {
        "ok": "#00e58a",
        "degraded": "#ffc94d",
        "failed": "#ff5c7a",
        "skipped": MUTED,
    }
    state_labels = {
        "ok": "live",
        "degraded": "partial",
        "failed": "failed",
        "skipped": "skipped",
    }
    rows = "".join(
        f"""
        <tr>
          <td><span class="dot" style="background:{state_colors.get(s.state, MUTED)}"></span>
              {html.escape(SOURCE_LABELS.get(s.source, s.source))}</td>
          <td style="color:{state_colors.get(s.state, MUTED)}">{state_labels.get(s.state, s.state)}</td>
          <td>{s.signals}</td>
          <td>{s.requests}</td>
          <td>{s.elapsed_seconds:.1f}s</td>
          <td>{settings.weights.get(s.source, 0):.2f}</td>
          <td class="detail-cell">{html.escape(s.detail or "—")}</td>
        </tr>
        """
        for s in run.statuses
    )
    # Seven columns will not fit a phone and this one is not worth converting
    # to cards, so it degrades to a horizontal scroll inside its own box
    # rather than stretching the page.
    return f"""
    <div class="table-scroll">
      <table class="health">
        <thead><tr><th>Source</th><th>State</th><th>Signals</th><th>Requests</th>
        <th>Time</th><th>Weight</th><th>Detail</th></tr></thead>
        <tbody>{rows}</tbody>
      </table>
    </div>
    """


CSS = """
*{box-sizing:border-box}
body{margin:0;background:radial-gradient(1200px 600px at 20% -10%,#17203c 0%,#0b1020 55%);
  color:#e8ecf5;font-family:Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
  font-size:15px;line-height:1.5;padding:0 0 60px}
.wrap{max-width:1280px;margin:0 auto;padding:0 24px}
header{padding:44px 0 26px}
.eyebrow{color:#4cc9f0;font-size:12px;letter-spacing:.22em;text-transform:uppercase;font-weight:600}
h1{margin:6px 0 8px;font-size:40px;line-height:1.1;letter-spacing:-.02em}
h1 span{background:linear-gradient(92deg,#4cc9f0,#00e58a 60%,#ffc94d);
  -webkit-background-clip:text;background-clip:text;color:transparent}
.meta{color:#8b95ab;font-size:13px}
.meta b{color:#e8ecf5;font-weight:600}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:14px;margin:8px 0 34px}
.kpi{background:linear-gradient(180deg,#151c33,#111730);border:1px solid #242c45;
  border-radius:14px;padding:18px 20px;position:relative;overflow:hidden}
.kpi:before{content:'';position:absolute;inset:0 auto 0 0;width:3px;background:#4cc9f0}
.kpi-hot:before{background:linear-gradient(#ff8a3d,#ff5c7a)}
.kpi-up:before{background:linear-gradient(#00e58a,#4cc9f0)}
.kpi-label{color:#8b95ab;font-size:11px;letter-spacing:.14em;text-transform:uppercase;font-weight:600}
.kpi-value{font-size:26px;font-weight:700;margin:6px 0 2px;letter-spacing:-.01em;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpi-sub{color:#8b95ab;font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
section{margin-bottom:34px}
.section-head{display:flex;align-items:baseline;gap:12px;margin:0 0 14px}
h2{font-size:19px;margin:0;letter-spacing:-.01em}
.section-note{color:#8b95ab;font-size:12.5px}
.panel{background:#121831cc;border:1px solid #242c45;border-radius:16px;padding:18px 20px}
table{width:100%;border-collapse:collapse}
th{text-align:left;color:#8b95ab;font-size:11px;letter-spacing:.12em;text-transform:uppercase;
  font-weight:600;padding:0 12px 12px;border-bottom:1px solid #242c45;white-space:nowrap}
td{padding:13px 12px;border-bottom:1px solid #1b2238;vertical-align:middle}
tbody tr:hover{background:#ffffff07}
tbody tr:last-child td{border-bottom:none}
.rank{color:#8b95ab;font-variant-numeric:tabular-nums;font-weight:700;width:44px}
.rank.top3{color:#ffc94d;font-size:17px}
.topic-name{font-weight:600;font-size:15.5px}
.chips{margin-top:5px;display:flex;gap:5px;flex-wrap:wrap}
.chip{font-size:10.5px;padding:2px 7px;border-radius:20px;font-weight:600;letter-spacing:.02em}
.score{width:110px}
.score-value{font-weight:700;font-variant-numeric:tabular-nums;font-size:15px}
.score-bar{height:5px;background:#212a42;border-radius:4px;margin-top:5px;overflow:hidden}
.score-bar span{display:block;height:100%;border-radius:4px;
  background:linear-gradient(90deg,#4cc9f0,#00e58a)}
.sparkcell{width:130px}
.spark{display:block}
.nodata{color:#5d6679;font-size:11.5px}
.momentum{font-variant-numeric:tabular-nums;font-weight:600;width:84px}
.badge{font-size:11px;padding:3px 9px;border-radius:20px;border:1px solid;
  font-weight:600;white-space:nowrap}
.move{font-size:12px;font-weight:700;font-variant-numeric:tabular-nums}
.move.up{color:#00e58a}.move.down{color:#ff5c7a}.move.flat{color:#5d6679}
.move.new{color:#c77dff;font-size:10.5px;letter-spacing:.08em}
.movecell,.conf{width:76px}
.conf{color:#8b95ab;font-variant-numeric:tabular-nums;font-size:13px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:14px}
.card{background:#121831cc;border:1px solid #242c45;border-radius:14px;padding:16px 18px}
.card-head{display:flex;align-items:center;gap:9px;margin-bottom:10px;flex-wrap:wrap}
.card-rank{color:#8b95ab;font-weight:700;font-size:12.5px}
.card-title{font-weight:650;font-size:15.5px;flex:1;min-width:0}
ul.ev{list-style:none;margin:0;padding:0}
ul.ev li{padding:8px 0;border-bottom:1px solid #1b2238;font-size:13.5px;
  display:flex;flex-direction:column;gap:2px}
ul.ev li:last-child{border-bottom:none}
.src{font-size:10.5px;font-weight:700;letter-spacing:.06em;text-transform:uppercase}
ul.ev a{color:#e8ecf5;text-decoration:none}
ul.ev a:hover{color:#4cc9f0;text-decoration:underline}
.detail{color:#8b95ab;font-size:12px}
.related{margin-top:12px;font-size:12px;color:#8b95ab;display:flex;gap:6px;
  flex-wrap:wrap;align-items:center}
.related span{text-transform:uppercase;letter-spacing:.1em;font-size:10px;font-weight:700}
.related em{font-style:normal;background:#1b2238;border:1px solid #242c45;
  padding:2px 8px;border-radius:20px;color:#c5cddd}
.health .detail-cell{color:#8b95ab;font-size:12.5px}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:8px}
.empty{padding:38px 22px;text-align:center;border:1px dashed #2c3550;border-radius:14px}
.empty-title{font-weight:650;margin-bottom:6px}
.empty-detail{color:#8b95ab;font-size:13px;max-width:520px;margin:0 auto}
footer{color:#5d6679;font-size:12px;text-align:center;padding-top:20px;
  border-top:1px solid #1b2238;margin-top:30px}
.footer-freshness{color:#8b95ab;margin-bottom:6px}
.footer-freshness b{color:#c5cddd;font-weight:600}

/* Any table we did not convert to cards degrades to its own scroll area
   instead of forcing the whole page sideways. */
.table-scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
.health{min-width:620px}
.board{min-width:700px}

/* --- header controls (web app only) ------------------------------------ */
.header-row{display:flex;justify-content:space-between;align-items:flex-end;
  gap:16px;flex-wrap:wrap}
/* An explicit display on .btn/.banner beats the user-agent [hidden] rule,
   so the attribute has to be honoured here or "hidden" elements still show. */
[hidden]{display:none!important}
.controls{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
/* 44px min height: Apple's and Google's minimum comfortable touch target. */
.btn{min-height:44px;display:inline-flex;align-items:center;justify-content:center;
  gap:8px;padding:0 18px;border-radius:12px;border:1px solid #2c3550;
  background:linear-gradient(180deg,#1b2440,#151c33);color:#e8ecf5;
  font:inherit;font-size:14px;font-weight:600;cursor:pointer;
  -webkit-tap-highlight-color:transparent;transition:border-color .15s,background .15s}
.btn:hover:not(:disabled){border-color:#4cc9f0;background:#1d2747}
.btn:focus-visible{outline:2px solid #4cc9f0;outline-offset:2px}
.btn:disabled{opacity:.55;cursor:not-allowed}
.btn-primary{border-color:#4cc9f055;background:linear-gradient(180deg,#14304a,#122942)}
.btn .spinner{width:14px;height:14px;border-radius:50%;
  border:2px solid #ffffff33;border-top-color:#4cc9f0;display:none;
  animation:spin .7s linear infinite}
.btn.is-busy .spinner{display:inline-block}
@keyframes spin{to{transform:rotate(360deg)}}
.scope-pill{display:inline-flex;align-items:center;min-height:44px;padding:0 14px;
  border-radius:12px;background:#1b2238;border:1px solid #242c45;
  color:#8b95ab;font-size:12.5px}
.scope-pill b{color:#e8ecf5;font-weight:600;margin-left:6px}

/* --- banners ------------------------------------------------------------ */
.banner{display:flex;align-items:center;gap:10px;margin:0 0 18px;padding:12px 16px;
  border-radius:12px;font-size:13.5px;border:1px solid;line-height:1.45}
.banner-info{background:#14243a;border-color:#2a6ea855;color:#c5dcf0}
.banner-warn{background:#2a2113;border-color:#ffc94d44;color:#f0dfb4}
.banner .pulse{width:9px;height:9px;border-radius:50%;background:#4cc9f0;
  flex:none;animation:pulse 1.4s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:.35}50%{opacity:1}}
.banner-note{margin-left:auto;color:inherit;opacity:.75;font-size:12px}

/* --- leaderboard as cards (narrow viewports) ---------------------------- */
.board-cards{display:none;list-style:none;margin:0;padding:0;gap:10px}
.board-card{display:flex;flex-direction:column;gap:11px;padding:14px 15px}
.bc-head{display:flex;align-items:center;gap:10px}
.bc-rank{font-variant-numeric:tabular-nums;font-weight:700;font-size:13px;
  color:#8b95ab;background:#1b2238;border:1px solid #242c45;border-radius:9px;
  min-width:30px;height:30px;display:inline-flex;align-items:center;
  justify-content:center;flex:none}
.bc-rank.top3{color:#ffc94d;border-color:#ffc94d44;background:#ffc94d14}
.bc-name{font-weight:650;font-size:16px;flex:1;min-width:0;line-height:1.25}
.bc-score{display:flex;align-items:baseline;gap:6px;flex-wrap:wrap}
.bc-score-value{font-size:30px;font-weight:700;line-height:1;
  font-variant-numeric:tabular-nums;letter-spacing:-.02em}
.bc-score-unit{color:#5d6679;font-size:12px}
.bc-score .score-bar{flex-basis:100%;margin-top:3px}
.bc-metrics{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));
  gap:10px 12px;border-top:1px solid #1b2238;padding-top:11px}
.bc-metric{display:flex;flex-direction:column;gap:4px;min-width:0}
.bc-label{color:#8b95ab;font-size:10px;letter-spacing:.12em;
  text-transform:uppercase;font-weight:600}
.bc-value{display:flex;align-items:center;min-height:24px}
.bc-num{font-variant-numeric:tabular-nums;font-weight:600;font-size:14.5px}
.chip-scope{font-style:normal;opacity:.7;margin-left:4px;font-size:9.5px;
  text-transform:uppercase;letter-spacing:.06em}

@media(max-width:760px){
  h1{font-size:30px}
  .wrap{padding:0 16px}
  .cards{grid-template-columns:1fr}
}

/* Below 640px the table is replaced outright, not just thinned out. */
@media(max-width:639.98px){
  .board-scroll{display:none}
  .board-cards{display:flex;flex-direction:column}
  .board-panel{background:none;border:none;padding:0}
  /* Baseline-aligned heading + note need a full line each down here,
     otherwise the h2 wraps into a narrow column beside the note. */
  .section-head{flex-direction:column;align-items:flex-start;gap:3px}
  header{padding:28px 0 20px}
  h1{font-size:26px}
  .header-row{align-items:stretch}
  .controls{width:100%}
  .controls .btn{flex:1 1 auto}
  ul.ev a{min-height:44px;display:flex;align-items:center}
  .kpi-value{font-size:23px}
}
"""


# --- templating -------------------------------------------------------------
TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"

#: Fragment rendered on its own by the web app when swapping regions in place.
BODY_TEMPLATE = "_body.html"
#: Whole document, used by the CLI.
PAGE_TEMPLATE = "page.html"


def build_environment(extra_dirs: Sequence[Path] = ()) -> Environment:
    """Jinja environment for the dashboard templates.

    Args:
        extra_dirs: searched before the built-in directory, which is how
            :mod:`pdradar.web` adds its live-mode page without forking any
            of the shared partials.
    """
    loader = FileSystemLoader([str(d) for d in (*extra_dirs, TEMPLATE_DIR)])
    env = Environment(
        loader=loader,
        autoescape=select_autoescape(["html"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.globals["dashboard_css"] = CSS
    # A callable, not a string: get_plotlyjs() is a ~4 MB bundle and only the
    # full-page template ever needs it, never a swapped-in fragment.
    env.globals["plotly_js"] = plotly_js
    env.filters["humanize_minutes"] = humanize_minutes
    return env


def humanize_minutes(minutes: int) -> str:
    """Render a refresh cadence the way a person would say it ("2h", "45 min")."""
    if minutes <= 0:
        return ""
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes / 60.0
    return f"{hours:.0f}h" if abs(hours - round(hours)) < 0.05 else f"{hours:.1f}h"


_DEFAULT_ENV: Environment | None = None


def default_environment() -> Environment:
    """Module-level environment, built once (templates are read from disk)."""
    global _DEFAULT_ENV
    if _DEFAULT_ENV is None:
        _DEFAULT_ENV = build_environment()
    return _DEFAULT_ENV


def scope_label(geo: str) -> str:
    """Human name for a geo scope when nothing better is known."""
    return "Worldwide" if not geo else geo


def build_context(
    run: RunResult,
    settings: Settings,
    storage: Storage,
    *,
    scope_name: str | None = None,
    **extra: object,
) -> dict[str, object]:
    """Assemble everything a dashboard template needs.

    Every visual block is produced by the same helper the static report has
    always used, so the CLI file and the live page are rendered from one set
    of numbers and cannot disagree.

    Args:
        run: the completed run to visualize.
        settings: source weights, for the health table.
        storage: read access to stored history for the time-series charts.
        scope_name: display name for the geo scope ("California, United
            States"); falls back to the raw code.
        extra: merged into the context, for live-mode-only flags.
    """
    seeds = ", ".join(run.seeds[:8]) + (" ..." if len(run.seeds) > 8 else "")
    generated_at = run.finished_at or run.started_at

    context: dict[str, object] = {
        "run": run,
        "settings": settings,
        "generated": generated_at.strftime("%b %d, %Y at %H:%M UTC"),
        "generated_iso": generated_at.isoformat(),
        "seeds": seeds.strip(),
        "geo": run.geo,
        "scope_name": scope_name or scope_label(run.geo),
        # Pre-rendered HTML blocks. Templates mark these |safe; they are
        # built here rather than in Jinja because they are charts and
        # measured values, not layout.
        "kpis": _kpi_strip(run),
        "leaderboard": _leaderboard(run),
        "leaderboard_cards": _leaderboard_cards(run),
        "chart_interest": chart_interest_over_time(run.scores, storage),
        "chart_movers": chart_rising_falling(run.scores),
        "chart_sources": chart_source_comparison(run.scores),
        "chart_history": chart_score_history(run.scores, storage),
        "evidence": _evidence_cards(run),
        "health": _source_health(run, settings),
        # Live-mode defaults, overridden by the web app.
        "live": False,
        "is_demo": False,
        "banner": None,
        "refresh_minutes": 0,
        "notes": [],
    }
    context.update(extra)
    return context


def render_body(context: dict[str, object], env: Environment | None = None) -> str:
    """Render just the dashboard content, for in-place region swaps."""
    return (env or default_environment()).get_template(BODY_TEMPLATE).render(**context)


def render_page(
    context: dict[str, object],
    env: Environment | None = None,
    template: str = PAGE_TEMPLATE,
) -> str:
    """Render a complete document.

    Args:
        template: the page to render. The web app passes its own, which
            extends :data:`PAGE_TEMPLATE` rather than replacing it.
    """
    return (env or default_environment()).get_template(template).render(**context)


@lru_cache(maxsize=1)
def plotly_js() -> str:
    """The inlined plotly bundle.

    Cached: it is roughly 4 MB read from the installed package, and the web
    app renders full pages repeatedly.
    """
    return get_plotlyjs()


def render_dashboard(
    run: RunResult, settings: Settings, storage: Storage, output_path: Path | None = None
) -> Path:
    """Write the self-contained HTML dashboard and return its path.

    Args:
        run: the completed run to visualize.
        settings: used for source weights and the reports directory.
        storage: read access to stored history for the time-series charts.
        output_path: override the destination file.
    """
    settings.ensure_dirs()
    stamp = run.started_at.strftime("%Y%m%d-%H%M%S")
    path = output_path or settings.reports_dir / f"radar-{stamp}.html"

    path.write_text(render_page(build_context(run, settings, storage)), encoding="utf-8")
    log.info("dashboard written: %s", path)
    return path
