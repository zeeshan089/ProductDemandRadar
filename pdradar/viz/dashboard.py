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
"""

from __future__ import annotations

import html
import logging
from datetime import datetime
from pathlib import Path

import plotly.graph_objects as go
from plotly.offline import get_plotlyjs
from plotly.subplots import make_subplots

from ..config import SOURCE_COLORS, SOURCE_GOOGLE_TRENDS, SOURCE_LABELS, Settings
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


def _leaderboard(run: RunResult, limit: int = 20) -> str:
    if not run.scores:
        return _empty_state(
            "No topics scored",
            "Every source was skipped or returned nothing. Check the source "
            "health table below and your .env keys.",
        )

    rows = []
    for score in run.scores[:limit]:
        source_chips = "".join(
            f'<span class="chip" style="background:{SOURCE_COLORS.get(s, ACCENT)}22;'
            f'color:{SOURCE_COLORS.get(s, ACCENT)}">'
            f"{html.escape(SOURCE_LABELS.get(s, s))} {value:.0f}</span>"
            for s, value in sorted(
                score.source_scores.items(), key=lambda kv: kv[1], reverse=True
            )
        )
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

    return f"""
    <table class="board">
      <thead>
        <tr>
          <th>#</th><th>Product / Topic</th><th>Score</th><th>Trend</th>
          <th>Momentum</th><th>Direction</th><th>Move</th><th>Agreement</th>
        </tr>
      </thead>
      <tbody>{"".join(rows)}</tbody>
    </table>
    """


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
    return f"""
    <table class="health">
      <thead><tr><th>Source</th><th>State</th><th>Signals</th><th>Requests</th>
      <th>Time</th><th>Weight</th><th>Detail</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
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
@media(max-width:760px){h1{font-size:30px}.sparkcell,.conf,.movecell{display:none}}
"""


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

    seeds = ", ".join(run.seeds[:8]) + (" ..." if len(run.seeds) > 8 else "")
    generated = (run.finished_at or run.started_at).strftime("%b %d, %Y at %H:%M UTC")

    document = f"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Product Demand Radar &mdash; {generated}</title>
<style>{CSS}</style>
<script>{get_plotlyjs()}</script>
</head><body>
<div class="wrap">
  <header>
    <div class="eyebrow">Product Demand Radar</div>
    <h1>What people are <span>talking about</span> right now</h1>
    <div class="meta">
      Generated <b>{generated}</b> &nbsp;·&nbsp; mode <b>{html.escape(run.mode)}</b>
      &nbsp;·&nbsp; window <b>{run.days} days</b>
      &nbsp;·&nbsp; run took <b>{run.duration_seconds:.1f}s</b>
      {f"&nbsp;·&nbsp; seeds <b>{html.escape(seeds)}</b>" if seeds.strip() else ""}
    </div>
  </header>

  <div class="kpis">{_kpi_strip(run)}</div>

  <section>
    <div class="section-head"><h2>Hot list</h2>
      <span class="section-note">composite score blends every live source, then
      momentum and cross-source agreement</span></div>
    <div class="panel">{_leaderboard(run)}</div>
  </section>

  <section>
    <div class="section-head"><h2>Interest over time</h2>
      <span class="section-note">relative search interest, accumulated across runs</span></div>
    <div class="panel">{chart_interest_over_time(run.scores, storage)}</div>
  </section>

  <section>
    <div class="section-head"><h2>Rising vs. falling</h2>
      <span class="section-note">recent window compared with the preceding one</span></div>
    <div class="panel">{chart_rising_falling(run.scores)}</div>
  </section>

  <section>
    <div class="section-head"><h2>Source comparison</h2>
      <span class="section-note">who is driving each score, and where the sources disagree</span></div>
    <div class="panel">{chart_source_comparison(run.scores)}</div>
  </section>

  <section>
    <div class="section-head"><h2>Score history</h2>
      <span class="section-note">run-over-run tracking; grows every time you run the radar</span></div>
    <div class="panel">{chart_score_history(run.scores, storage)}</div>
  </section>

  <section>
    <div class="section-head"><h2>Why these ranked</h2>
      <span class="section-note">real discussions, videos and listings behind the numbers</span></div>
    {_evidence_cards(run)}
  </section>

  <section>
    <div class="section-head"><h2>Source health</h2>
      <span class="section-note">what was live for this run, and what degraded</span></div>
    <div class="panel">{_source_health(run, settings)}</div>
  </section>

  <footer>run id {html.escape(run.run_id)} &nbsp;·&nbsp; ProductDemandRadar
  &nbsp;·&nbsp; free sources only</footer>
</div>
</body></html>
"""

    path.write_text(document, encoding="utf-8")
    log.info("dashboard written: %s", path)
    return path
