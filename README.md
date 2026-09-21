# ProductDemandRadar

**What products are people talking about and searching for right now?**

A Python tool that pulls demand signals from four free sources, normalizes them
into one comparable score, tracks how they move between runs, and renders the
result as a rich terminal report plus a self-contained interactive dashboard.

No paid APIs. No scraping services. No JavaScript build step.

![Hot list dashboard](docs/dashboard-hotlist.png)

![Trend charts](docs/dashboard-charts.png)

*(Screenshots from `python main.py --demo`, which uses synthetic data so it
runs with no keys and no network.)*

---

## Table of contents

- [Quick start](#quick-start)
- [What it measures](#what-it-measures)
- [Getting API keys](#getting-api-keys)
- [Usage](#usage)
- [How the score works](#how-the-score-works)
- [Running it on a schedule](#running-it-on-a-schedule)
- [Project layout](#project-layout)
- [Design notes and known limits](#design-notes-and-known-limits)
- [Adding a new source](#adding-a-new-source)
- [Troubleshooting](#troubleshooting)

---

## Quick start

Requires **Python 3.11+** (developed and tested on 3.14).

```bash
cd ProductDemandRadar

python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env               # optional: works out of the box without keys

# See everything working immediately, with synthetic data:
python main.py --demo --open

# Real run. Google Trends and Amazon need no keys at all:
python main.py --keywords "wireless earbuds, standing desk" --days 30 --open
```

Every source is optional. With an empty `.env` you still get Google Trends and
Amazon; sources without credentials are reported as `skipped` and their weight
is redistributed to the ones that ran.

Check what is configured at any time:

```bash
python main.py --check-config
```

---

## What it measures

Four independent angles on demand, so agreement between them means something:

| Source | Signal | Cost | Key needed |
|---|---|---|---|
| **Google Trends** | Relative search interest over time + rising related queries | Free, keyless | No |
| **YouTube Data API v3** | View velocity (views/day) on recent uploads + real titles | Free, 10,000 units/day | Yes |
| **Reddit** | Engagement-weighted mention volume in real discussions | Free | Yes |
| **Amazon** (public pages) | Best Sellers placement + search autocomplete ranking | Free, no API | No |

Search interest is *intent*, YouTube is *content supply chasing demand*, Reddit
is *unprompted discussion*, and Amazon is *purchase intent*. A product that
shows up in all four is genuinely hot; one that shows up in a single source is
usually noise, which is why the score includes a cross-source agreement term.

---

## Getting API keys

All free. Paste them into `.env` (see `.env.example` for the full list).

### YouTube Data API v3 — free 10,000 units/day

1. Open the [Google Cloud Console](https://console.cloud.google.com) and create
   or select a project.
2. **APIs & Services → Library →** search *YouTube Data API v3* → **Enable**.
3. **APIs & Services → Credentials → Create credentials → API key**.
4. Put it in `.env`:

   ```ini
   YOUTUBE_API_KEY=AIza...your_key_here
   ```

Each tracked topic costs ~101 units (one `search.list` at 100 + one batched
`videos.list` at 1), so the free daily quota covers roughly 85 topics per day.
The tool keeps its own ledger in SQLite and stops before exceeding
`YOUTUBE_DAILY_QUOTA`, so re-running many times in one day cannot lock you out.

### Reddit — free

1. Go to [reddit.com/prefs/apps](https://www.reddit.com/prefs/apps) →
   **create another app...**
2. Choose type **script**, set redirect URI to `http://localhost:8080`.
3. Copy the client id (the string directly under the app name) and the secret:

   ```ini
   REDDIT_CLIENT_ID=your_client_id
   REDDIT_CLIENT_SECRET=your_client_secret
   REDDIT_USER_AGENT=python:product-demand-radar:0.1.0 (by /u/your_username)
   ```

Reddit **requires** a descriptive, unique `User-Agent` containing your username
and will throttle generic ones, so please edit that line.

### Google Trends and Amazon

Nothing to do. Both are read from public endpoints. Toggle them with
`GOOGLE_TRENDS_ENABLED` and `AMAZON_ENABLED`.

---

## Usage

```bash
# Track specific products
python main.py --keywords "wireless earbuds, standing desk" --days 30

# Let the radar find what is trending on its own
python main.py --discover --days 7 --max-topics 10

# Only some sources
python main.py --keywords "air fryer" --sources google_trends,reddit

# Rebuild reports from stored data, with zero network calls
python main.py --offline --open

# Machine-readable output for other tools
python main.py --keywords "air fryer" --json out/results.json

# Synthetic data: verify the install, preview the dashboard
python main.py --demo
```

Useful flags:

| Flag | Meaning |
|---|---|
| `--keywords`, `-k` | Comma-separated seed keywords |
| `--discover`, `-d` | Discover trending products instead of using seeds |
| `--days` | Trailing window (default 30) |
| `--max-topics` | Cap on topics analysed; protects API quotas (default 12) |
| `--sources` | Restrict to `google_trends,youtube,reddit,amazon` |
| `--limit` | Rows in the terminal table (default 15) |
| `--open` | Open the dashboard in your browser when done |
| `--output` / `--json` | Write the dashboard / JSON to a specific path |
| `--offline` | Re-render the last stored run without any network calls |
| `--no-dashboard`, `--quiet` | Skip the HTML report / the terminal report |
| `--no-cache` | Bypass the HTTP response cache |
| `--log-level` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `--check-config` | Show which sources are ready |
| `--demo` | Synthetic run, no keys and no network |

### Example terminal output

```
╭──────────────────────────────────────────────────────────────────────────────╮
│ PRODUCT DEMAND RADAR                                                         │
│ mode     keywords   window 30d   topics 5                                    │
│ hottest  Air Fryer (100/100)                                                 │
│ top riser Smart Ring (+44%)                                                  │
╰──────────────────────────────────────────────────────────────────────────────╯
          WHAT PEOPLE ARE TALKING ABOUT RIGHT NOW
    #   Product / Topic      Score                  Trend                 Mom.   Direction    Move    Src
 ────────────────────────────────────────────────────────────────────────────────────────────────────────────
    1   Air Fryer            100.0   ████████████   ▃▃▄▃▁▁▂▇▄▃▃▂▅▆▅▄        +4%   ▬ steady       —    2/2
    2   Wireless Earbuds      46.6   ██████░░░░░░   ▂▂▁▁▂▃▃▃▂▅▄▄▂▃▆█       +39%   ▲ rising      ▲1    2/2
    3   Robot Vacuum          44.6   █████░░░░░░░   ▅▆▃▁▄▅▄▃▁▃▆▅▃▃▇█       +29%   ▲ rising       —    2/2
    4   Standing Desk         39.2   █████░░░░░░░   ▆█▆▃▃▅▄▃▂▃▅▄▁▂▃▄        +2%   ▬ steady      ▼1    2/2
    5   Smart Ring            39.1   █████░░░░░░░   ▃▃▁▁▁▄▅▃▂▄▇▅▂▄█▆       +44%   ▲ rising       —    2/2
```

The table adapts to your terminal width: the rank and product name are never
the columns that get dropped.

### Outputs

| Path | What |
|---|---|
| `data/radar.db` | SQLite: runs, signals, timeseries, scores, quota ledger |
| `data/reports/radar-<timestamp>.html` | Self-contained interactive dashboard |
| `data/radar.log` | Plain-text log, handy for unattended runs |
| `data/cache/` | HTTP response cache (`PDR_CACHE_TTL_MINUTES`) |

The dashboard is one file with the charting library inlined: no server, works
offline, safe to email.

---

## How the score works

The hard part is that the sources report incompatible units. Google Trends
gives a 0–100 index, YouTube gives views/day in the millions, Reddit gives
engagement points, Amazon gives a placement score. They cannot simply be added.

1. **Level** — within each source, values are robust-scaled to 0–100. The
   ceiling is the *lower* of the 95th percentile and 5× the median. The median
   bound matters because we usually rank only ~10 topics, and with a small
   sample a single viral outlier sits inside every high percentile, which
   silently defeats the clamp and pushes everything else toward zero.
2. **Momentum** — the recent half of a topic's own curve versus the preceding
   half. Self-relative, so it is unit-free and comparable across sources.
3. **Agreement** — how many sources independently saw the topic. One source is
   an anecdote; three is a trend.
4. **Composite** — weighted blend of levels × a bounded momentum multiplier × an
   agreement bonus, then normalized so **100 = the hottest topic in this run**
   (the same convention Google Trends uses for its own index).

Weights live in `.env` (`WEIGHT_GOOGLE_TRENDS`, etc.) and the weights of
unavailable sources are renormalized away, so a run with three live sources is
still internally consistent.

Because scores are relative within a run, absolute movement over time is
tracked separately: rank deltas versus the previous run (the `Move` column) and
the stored composite history (the *Score history* chart). **This is why the
tool gets more useful the more often you run it.**

---

## Running it on a schedule

`scripts/run_daily.sh` is a cron/launchd-friendly wrapper. It resolves the
project root itself and calls the venv interpreter directly, because cron runs
with a minimal environment.

**cron** — daily at 08:15:

```bash
chmod +x scripts/run_daily.sh
crontab -e
```

```cron
15 8 * * * /full/path/to/ProductDemandRadar/scripts/run_daily.sh >> /tmp/radar-cron.log 2>&1
```

**launchd (macOS)** — save as
`~/Library/LaunchAgents/com.local.productdemandradar.plist`, then
`launchctl load` it:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.local.productdemandradar</string>
  <key>ProgramArguments</key>
  <array>
    <string>/full/path/to/ProductDemandRadar/scripts/run_daily.sh</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>8</integer><key>Minute</key><integer>15</integer></dict>
  <key>StandardOutPath</key><string>/tmp/radar-launchd.log</string>
  <key>StandardErrorPath</key><string>/tmp/radar-launchd.log</string>
</dict>
</plist>
```

The wrapper writes `data/reports/latest.html` and `data/reports/latest.json` so
you always have a stable path to open or publish. `main.py` exits non-zero when
a run produced no results, which is a usable alerting signal.

---

## Project layout

```
ProductDemandRadar/
├── main.py                  # CLI entry point
├── requirements.txt         # 5 dependencies
├── .env.example             # every setting, documented
├── pdradar/
│   ├── config.py            # the only module that reads os.environ
│   ├── models.py            # Signal, TopicScore, RunResult, SourceStatus
│   ├── storage.py           # SQLite; speaks dataclasses in and out
│   ├── net.py               # rate limiting, retries, cache, circuit breaker
│   ├── normalize.py         # topic keys, product-phrase mining
│   ├── ranking.py           # scaling, momentum, agreement, composite
│   ├── pipeline.py          # orchestration
│   ├── demo.py              # synthetic run for --demo
│   ├── logging_setup.py
│   ├── sources/
│   │   ├── base.py          # SourceAdapter contract + error containment
│   │   ├── google_trends.py
│   │   ├── youtube.py
│   │   ├── reddit.py
│   │   └── amazon.py
│   └── viz/
│       ├── terminal.py      # rich tables, sparklines, source health
│       └── dashboard.py     # self-contained interactive HTML
├── scripts/run_daily.sh
├── tests/test_core.py       # python -m unittest discover -s tests -t .
└── data/                    # gitignored: db, cache, reports
```

Run the tests with no extra dependencies:

```bash
python -m unittest discover -s tests -t .
```

---

## Design notes and known limits

Things worth knowing before you trust a number, and the reasoning behind a few
non-obvious choices.

**Why no `pytrends` or `praw`.** Those are the two dependencies most prone to
breaking, and the protocols underneath are small: Google Trends is cookie
warm-up plus three JSON endpoints, and Reddit app-only auth is one token call.
Owning ~150 lines each is cheaper than tracking someone else's release cycle.

**Google Trends has no official API.** We call the same endpoints the website
uses, which means: cookies must be warmed first (otherwise you get instant
429s), responses are prefixed with an anti-JSON-hijacking guard that must be
stripped, and rate limits are real. The client warms cookies, backs off with
jitter, and retries once with fresh cookies on a 429.

**Trends values are relative to the comparison batch.** Terms are compared in
groups of five (Google's limit), so a low-volume term next to a high-volume one
arrives as mostly zeros. The ranking layer therefore treats a zero baseline as
*unmeasurable* rather than as +100% growth, and such topics get their momentum
from Google's rising-related-query growth instead.

**Amazon Movers & Shakers is not used.** It is now rendered entirely
client-side: the HTML response contains the grid's CSS and zero products, so
scraping it would require a headless browser. Best Sellers is still
server-rendered and is used instead; "what is suddenly selling" is recovered by
storing placement every run and letting momentum fall out of our own history.
(`AMAZON_TRY_MOVERS=true` attempts it anyway, in case some locales differ.)
Note that `/gp/bestsellers/<category>` without a trailing slash and `?pg=1`
returns a ~4 KB stub with no products — an easy thing to get wrong.

**Amazon scraping is deliberately slow.** One request every
`AMAZON_DELAY_SECONDS` (default 5), never parallel, realistic headers, and
CAPTCHA pages are detected and treated as a degraded source rather than
retried. Set `AMAZON_ENABLED=false` to leave Amazon alone entirely.

**Discover mode is strict about what counts as a product.** Google's trending
feed is overwhelmingly news, sport and celebrities. Candidates from it must
contain actual retail vocabulary, because the lenient "two content words" rule
happily accepts *Ohio State Highway Patrol*. Product-scoped sources (gadget
subreddits, Amazon Best Sellers) use the lenient rule so brand+model names like
*steam deck* still get through. If discovery finds nothing usable, the run falls
back to a default seed list rather than failing.

**Failure is normal and contained.** Every source runs inside error handling
that converts an exception into a status (`ok` / `degraded` / `failed` /
`skipped`) with a human-readable reason shown in both reports. A circuit breaker
stops hammering a source after repeated failures, signals are written to SQLite
as they arrive so a later crash cannot lose earlier work, and missing sources
are renormalized out of the score rather than counted as zeros.

**The 95th-percentile clamp alone was not enough.** See the scaling note in
[How the score works](#how-the-score-works) — this was caught by a test and is
the kind of thing that quietly ruins a ranking.

---

## Adding a new source

Paid sources (SEMrush, Ahrefs, Apify, TikTok, ...) plug into the same contract.

1. Create `pdradar/sources/my_source.py` with a `SourceAdapter` subclass:

   ```python
   class MySource(SourceAdapter):
       name = "my_source"
       min_interval = 1.0          # seconds between requests

       @property
       def is_configured(self) -> bool:
           return bool(self.settings.my_source.api_key)

       def fetch(self, topics: list[str], days: int) -> list[Signal]:
           ...                      # return Signal objects

       def discover(self, days: int) -> list[str]:
           return []                # optional
   ```

2. Add settings to `config.py` (and `.env.example`), including a
   `WEIGHT_MY_SOURCE` entry and an id in `ALL_SOURCES`.
3. Register it in `SOURCE_REGISTRY` in `pdradar/sources/__init__.py`.

That is all. Storage, ranking, the terminal report and the dashboard are
source-agnostic: `metric` is an open string, weights are data, and the charts
render whatever sources are present. Use `self.client` for HTTP so you inherit
rate limiting, retries, caching and blocked-page detection, and `self.note()`
to report non-fatal problems as a degraded status.

---

## Troubleshooting

**Google Trends returns 429 / "rate limited after retries".**
Expected under heavy use; Trends throttles aggressively. Wait a few minutes,
reduce `--max-topics`, or raise the delay. The run continues with whatever it
managed to collect.

**YouTube says "quota exhausted".**
The free 10,000 units/day covers about 85 topics. Check `--check-config`,
lower `--max-topics`, or wait for the Pacific-time quota reset. Lower
`YOUTUBE_DAILY_QUOTA` to reserve headroom for other apps on the same key.

**YouTube says "API key rejected".**
The key exists but *YouTube Data API v3* is not enabled for that project, or
the key has HTTP-referrer restrictions. Recreate it without restrictions.

**Reddit returns 401.**
The app type must be **script**, and the client id is the short string under the
app name (not the app name itself). Also set a descriptive `REDDIT_USER_AGENT`.

**Amazon reports "anti-bot page returned".**
You have been rate limited. Raise `AMAZON_DELAY_SECONDS`, wait, or set
`AMAZON_ENABLED=false`. The rest of the run is unaffected.

**"no items parsed (markup may have changed)".**
Amazon changed its HTML. The selectors are in
`pdradar/sources/amazon.py::_fetch_listing` and match on class substrings to
survive build-hash changes; a real redesign needs them updated.

**Momentum shows `—` or the trend column says "no history".**
Momentum needs a curve. Google Trends supplies one immediately; other sources
build one up over successive runs. Run it a few times, or use `--demo` to see
what a populated dashboard looks like.

**The dashboard is ~4 MB.**
By design: the charting library is inlined so the file works offline and needs
no server.

---

## License

MIT — do what you like. Respect the terms of service of each data source, keep
the Amazon delays polite, and do not resell scraped data.
