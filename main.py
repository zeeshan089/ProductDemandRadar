#!/usr/bin/env python3
"""ProductDemandRadar command-line interface.

Examples:
    # Track specific products over the last 30 days
    python main.py --keywords "wireless earbuds, standing desk" --days 30

    # Let the radar find what is trending by itself
    python main.py --discover --days 7

    # Only the keyless source, no dashboard (fast smoke test)
    python main.py --keywords "air fryer" --sources google_trends --no-dashboard

    # Rebuild the dashboard from stored data without any network calls
    python main.py --offline

    # Show configuration status and exit
    python main.py --check-config
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
import webbrowser
from pathlib import Path

from rich.console import Console
from rich.table import Table

from pdradar import __version__, load_settings
from pdradar.config import ALL_SOURCES, SOURCE_LABELS, Settings
from pdradar.demo import run_demo
from pdradar.logging_setup import setup_logging
from pdradar.normalize import parse_keyword_list
from pdradar.pipeline import run_radar
from pdradar.storage import Storage
from pdradar.viz.dashboard import render_dashboard
from pdradar.viz.terminal import render_report

console = Console()


def build_parser() -> argparse.ArgumentParser:
    """Define the CLI surface."""
    parser = argparse.ArgumentParser(
        prog="product-demand-radar",
        description="Discover and track what products people are talking about, "
        "using free data sources only.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    what = parser.add_argument_group("what to track")
    what.add_argument(
        "--keywords",
        "-k",
        help='Comma-separated seed keywords, e.g. "wireless earbuds, standing desk".',
    )
    what.add_argument(
        "--discover",
        "-d",
        action="store_true",
        help="Discover trending products automatically instead of using seeds.",
    )
    what.add_argument(
        "--days",
        type=int,
        default=30,
        help="Trailing window in days (default: 30).",
    )
    what.add_argument(
        "--max-topics",
        type=int,
        default=12,
        help="Maximum topics to analyse; protects API quotas (default: 12).",
    )
    what.add_argument(
        "--sources",
        help="Restrict to these sources, comma-separated. "
        f"Available: {', '.join(ALL_SOURCES)}.",
    )

    output = parser.add_argument_group("output")
    output.add_argument(
        "--limit", type=int, default=15, help="Rows in the terminal table (default: 15)."
    )
    output.add_argument(
        "--no-dashboard", action="store_true", help="Skip generating the HTML dashboard."
    )
    output.add_argument(
        "--open", action="store_true", help="Open the dashboard in your browser when done."
    )
    output.add_argument("--output", type=Path, help="Write the dashboard to this path.")
    output.add_argument(
        "--json", dest="json_out", type=Path, help="Also write the ranked results as JSON."
    )
    output.add_argument(
        "--quiet", "-q", action="store_true", help="Suppress the terminal report."
    )

    misc = parser.add_argument_group("misc")
    misc.add_argument(
        "--offline",
        action="store_true",
        help="Re-render reports from the last stored run; makes no network calls.",
    )
    misc.add_argument(
        "--check-config", action="store_true", help="Show which sources are configured."
    )
    misc.add_argument(
        "--demo",
        action="store_true",
        help="Render both reports from synthetic data. No keys, no network -- "
        "useful to verify the install and preview the dashboard.",
    )
    misc.add_argument("--env-file", type=Path, help="Path to an alternative .env file.")
    misc.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Override PDR_LOG_LEVEL.",
    )
    misc.add_argument(
        "--no-cache", action="store_true", help="Bypass the HTTP response cache."
    )
    misc.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def print_config_status(settings: Settings) -> None:
    """Show per-source configuration state with actionable hints."""
    table = Table(
        title="CONFIGURATION", title_style="bold bright_white", header_style="bold cyan"
    )
    table.add_column("Source", style="bold")
    table.add_column("Status")
    table.add_column("Weight", justify="right")
    table.add_column("Needs / hint", style="dim")

    hints = {
        "google_trends": "keyless - nothing to set up",
        "youtube": "YOUTUBE_API_KEY (free 10k units/day)",
        "reddit": "REDDIT_CLIENT_ID + REDDIT_CLIENT_SECRET (free)",
        "amazon": "no key; polite scraping, AMAZON_ENABLED toggles it",
    }
    for source in ALL_SOURCES:
        configured = settings.source_settings(source).is_configured
        table.add_row(
            SOURCE_LABELS.get(source, source),
            "[green]ready[/green]" if configured else "[yellow]not configured[/yellow]",
            f"{settings.weights.get(source, 0):.2f}",
            hints.get(source, ""),
        )

    console.print(table)
    console.print(f"[dim]database:[/dim] {settings.db_path}")
    console.print(f"[dim]reports: [/dim] {settings.reports_dir}")
    console.print(
        f"[dim]cache:   [/dim] {settings.cache_dir} "
        f"(ttl {settings.cache_ttl_minutes} min)"
    )
    if not settings.configured_sources():
        console.print(
            "\n[yellow]No sources configured.[/yellow] Copy .env.example to .env "
            "and add at least one key."
        )


def write_json(path: Path, run) -> None:
    """Dump the ranked results for downstream tooling."""
    payload = {
        "run_id": run.run_id,
        "mode": run.mode,
        "seeds": run.seeds,
        "days": run.days,
        "started_at": run.started_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "sources": [
            {"source": s.source, "state": s.state, "detail": s.detail, "signals": s.signals}
            for s in run.statuses
        ],
        "results": [
            {
                "rank": s.rank,
                "topic": s.display_name,
                "topic_key": s.topic_key,
                "score": s.composite,
                "momentum_pct": round(s.momentum_pct, 1),
                "direction": s.direction,
                "rank_delta": s.rank_delta,
                "confidence": s.confidence,
                "source_scores": s.source_scores,
                "related_queries": s.related_queries,
                "evidence": [asdict(e) for e in s.evidence],
            }
            for s in run.scores
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(f"[dim]json written:[/dim] {path}")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns a shell exit code."""
    args = build_parser().parse_args(argv)
    settings = load_settings(env_file=args.env_file)

    if args.log_level:
        settings.log_level = args.log_level
    if args.no_cache:
        settings.cache_ttl_minutes = 0

    settings.ensure_dirs()
    setup_logging(settings.log_level, log_file=settings.data_dir / "radar.log")

    if args.check_config:
        print_config_status(settings)
        return 0

    # -- demo: synthetic data, no keys, no network --------------------------
    if args.demo:
        run, storage = run_demo(settings)
        try:
            if not args.quiet:
                render_report(console, run, settings, limit=args.limit)
            if not args.no_dashboard:
                path = render_dashboard(
                    run,
                    settings,
                    storage,
                    output_path=args.output or settings.reports_dir / "demo.html",
                )
                console.print(f"\n[bold green]demo dashboard:[/bold green] {path}")
                if args.open:
                    webbrowser.open(path.resolve().as_uri())
            if args.json_out:
                write_json(args.json_out, run)
        finally:
            storage.close()
        return 0

    keywords = parse_keyword_list(args.keywords)
    only_sources = parse_keyword_list(args.sources) if args.sources else None
    if only_sources:
        unknown = [s for s in only_sources if s not in ALL_SOURCES]
        if unknown:
            console.print(
                f"[red]unknown source(s):[/red] {', '.join(unknown)}\n"
                f"[dim]available:[/dim] {', '.join(ALL_SOURCES)}"
            )
            return 2

    # -- offline: re-render the last stored run, no network -----------------
    if args.offline:
        storage = Storage(settings.db_path)
        run_id = storage.latest_run_id()
        run = storage.load_run(run_id) if run_id else None
        if run is None:
            console.print(
                "[yellow]No stored runs yet.[/yellow] Run the radar once before "
                "using --offline."
            )
            storage.close()
            return 1
        try:
            if not args.quiet:
                render_report(console, run, settings, limit=args.limit)
            if not args.no_dashboard:
                path = render_dashboard(run, settings, storage, output_path=args.output)
                console.print(f"\n[bold green]dashboard:[/bold green] {path}")
                if args.open:
                    webbrowser.open(path.resolve().as_uri())
            if args.json_out:
                write_json(args.json_out, run)
        finally:
            storage.close()
        return 0

    if not keywords and not args.discover:
        console.print(
            "[yellow]Nothing to track.[/yellow] Pass --keywords \"a, b\" or use "
            "--discover.\n[dim]try:[/dim] python main.py --discover --days 7"
        )
        return 2

    if not settings.configured_sources():
        console.print(
            "[red]No sources are configured.[/red] Copy .env.example to .env and "
            "enable at least one source.\n"
            "[dim]Google Trends needs no key: set GOOGLE_TRENDS_ENABLED=true[/dim]"
        )
        return 2

    # -- live run -----------------------------------------------------------
    run, storage = run_radar(
        settings,
        keywords=keywords or None,
        days=args.days,
        max_topics=args.max_topics,
        only_sources=only_sources,
    )

    try:
        if not args.quiet:
            render_report(console, run, settings, limit=args.limit)

        if not args.no_dashboard:
            path = render_dashboard(run, settings, storage, output_path=args.output)
            console.print(f"\n[bold green]dashboard:[/bold green] {path}")
            if args.open:
                webbrowser.open(path.resolve().as_uri())

        if args.json_out:
            write_json(args.json_out, run)
    finally:
        storage.close()

    # Non-zero when nothing at all could be collected, so cron can alert.
    return 0 if run.scores else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        console.print("\n[yellow]interrupted[/yellow]")
        sys.exit(130)
