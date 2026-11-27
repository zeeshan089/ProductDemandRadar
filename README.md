# Product Demand Radar

**What products are people talking about and searching for right now?**

Product Demand Radar is a college project: a Python system that estimates
which consumer products are in demand *right now*, and ranks them on one
comparable 0–100 scale. It does this without a paid market-research API.
Four free, independent signals are collected, put on the same numeric scale,
combined with a momentum term and a cross-source agreement bonus, and shown
as a terminal report plus an interactive dashboard.

No paid APIs. No scraping services. No JavaScript build step.

This repository is meant to be cloned by the project team. The sections below
cover what the system is, how a run works, the mathematics of the score, and
how to install and operate it.

![Hot list dashboard](docs/dashboard-hotlist.png)

![Trend charts](docs/dashboard-charts.png)

*(Screenshots from `python main.py --demo`, which uses synthetic data so it
runs with no keys and no network.)*

---

## Table of contents

- [Project overview](#project-overview)
- [Technology](#technology)
- [How a run works](#how-a-run-works)
- [Quick start](#quick-start)
- [What it measures](#what-it-measures)
- [Getting API keys](#getting-api-keys)
- [Usage](#usage)
- [Running the web app](#running-the-web-app)
- [Mathematics of the score](#mathematics-of-the-score)
- [Running it on a schedule](#running-it-on-a-schedule)
- [Project layout](#project-layout)
- [Design notes and known limits](#design-notes-and-known-limits)
- [Adding a new source](#adding-a-new-source)
- [Troubleshooting](#troubleshooting)

---

## Project overview

Market-research dashboards usually sit behind paid APIs (search-volume tools,
retail panels, social listening). This project asks whether a useful demand
ranking can be built from sources a student team can actually call for free:
Google Trends, YouTube, Reddit, and Amazon's public Best Sellers pages.

Each source answers a different question:

| Angle | Source | What a high number means |
|---|---|---|
| Search intent | Google Trends | People are typing this product into Google |
| Content supply | YouTube | Creators are publishing about it and viewers are watching |
| Unprompted talk | Reddit | People are discussing it without being asked |
| Purchase intent | Amazon | It is placing on Best Sellers and in search autocomplete |

Agreement across those angles is treated as evidence. A product that is loud
on only one source is usually noise. A product that is loud on several is
treated as genuinely hot. The ranking code in `pdradar/ranking.py` turns that
idea into a number. The formulas are in
[Mathematics of the score](#mathematics-of-the-score).

### Objectives

1. Collect demand signals from four independent free sources.
2. Put incompatible units (a 0–100 index, views per day, engagement points, a
   shelf-rank score) onto one scale.
3. Reward topics that are rising, and reward topics that several sources
   agree on.
4. Keep a history, so rank movement between runs is visible.
5. Show the result as a terminal table and a self-contained HTML dashboard,
   plus an optional live web app with a "demand near me" view.

### What a score of 100 means

**100 is the hottest topic in this run, not an absolute demand level.** Google
Trends uses the same convention for its own index. A topic that scores 40
today and 70 next week did not necessarily grow by 30 points of real-world
demand: the whole field was re-scaled against whoever is hottest this time.
Movement over time is tracked separately, as rank change versus the previous
run (the Move column) and as the stored composite history chart. The tool
gets more useful the more often it is run.

---

## Technology

The project is Python 3.11 or newer (developed and tested on 3.14). The
package name is `pdradar`.

| Layer | Choice | Role |
|---|---|---|
| Language | Python 3.11+ | HTTP, parsing, statistics, and a small web app in one language |
| CLI | `argparse`, `rich` | Flags, coloured tables, sparklines |
| HTTP | `requests` | Rate limits, retries, a disk cache, and a circuit breaker in `pdradar/net.py` |
| HTML parsing | `beautifulsoup4` | Amazon Best Sellers pages |
| Storage | SQLite (`sqlite3`) | Runs, signals, time series, scores, YouTube quota ledger |
| Reports | `jinja2`, `plotly` | One HTML file with the charting library inlined. No Node build |
| Config | `python-dotenv` | Keys and weights live in `.env`, which is not committed |
| Web | `FastAPI`, `uvicorn` | Optional. `main.py` does not import them |
| Tests | `unittest` | Stdlib only. `python -m unittest discover -s tests -t .` |

Google Trends and Reddit are called with small hand-written clients. The
project does not depend on `pytrends` or `praw`: those wrappers break often,
and the protocols underneath are short.

---

## How a run works

`main.py`, or the web app's background task, calls `run_radar` in
`pdradar/pipeline.py`.

1. **Choose topics.** Either the keywords on the command line, or discover
   mode, which mines product-like phrases out of trending searches, video
   titles, Reddit, and Amazon. `pdradar/normalize.py` canonicalizes names so
   `"Wireless Earbuds!"` and `"wireless earbud"` become one topic key.
2. **Fetch.** Each configured source returns `Signal` records: a raw value,
   an optional daily series, and short evidence (a post, a video, a listing).
   A source that fails is marked `skipped`, `degraded`, or `failed`. The run
   continues.
3. **Store.** Signals are written to SQLite as they arrive, so a later crash
   does not drop earlier sources.
4. **Rank.** `rank_topics` scales each source, blends them, and sorts. The
   formulas are below.
5. **Render.** A `rich` table on the terminal, and a Plotly dashboard under
   `data/reports/`.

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

## Running the web app

The same dashboard, served live instead of written to a file. It is an
additive mode: `main.py` is untouched, both paths render the same Jinja2
templates, and the web app is the only thing that imports FastAPI.

```bash
pip install -r requirements.txt     # now also installs fastapi and uvicorn

python -m pdradar.web               # http://127.0.0.1:8000
```

`python -m pdradar.web` reads `WEB_HOST` / `WEB_PORT` and accepts `--host`,
`--port` and `--reload`. To manage the server yourself, point uvicorn at the
top-level app instead:

```bash
uvicorn webapp:app --host 0.0.0.0 --port 8000
```

### What it does differently from the CLI

**It defaults to worldwide.** `GOOGLE_TRENDS_GEO` stays the CLI default; the
web app runs its global snapshot with `geo=""` and overrides the geo per
request. The `runs` table has a `geo` column so snapshots for different
regions coexist (existing databases are migrated in place on first open).

**It never fetches during a page load.** On startup a background task runs one
worldwide discover-mode run and caches the rendered dashboard. `GET /` always
serves that cache. A loop re-runs it every `WORLDWIDE_REFRESH_TTL_MINUTES`,
and the footer states when the data was collected so nobody reads it as live.

**Cold start shows the demo dataset.** Before the first real run lands you get
`--demo`'s synthetic data behind a "showing example data" banner, and a small
`setInterval` polling `GET /api/status` swaps in the real thing when it is
ready. No refresh, no WebSocket.

**Demand near me** asks the browser for coordinates, POSTs them to
`/api/near-me`, and reverse geocodes them server-side through the same
`net.py` client every other source uses. It resolves to a country code, or to
an ISO 3166-2 subdivision (`US-CA`, `IN-MH`, `GB-ENG`) where Google Trends
accepts one. Results are cached per geo for `GEO_CACHE_TTL_MINUTES`.

| Route | Purpose |
|---|---|
| `GET /` | Dashboard, always served from cache |
| `GET /api/status` | Cold-start poll: is the first real run in yet |
| `GET /api/snapshot?geo=` | Rendered fragment for an already-cached geo |
| `POST /api/near-me` | `{lat, lon}` → resolved region + rendered fragment |

### Settings

| Variable | Default | Meaning |
|---|---|---|
| `WEB_HOST` / `WEB_PORT` | `127.0.0.1` / `8000` | Where to listen |
| `WEB_DEFAULT_GEO` | `""` (worldwide) | Scope of the global snapshot |
| `WEB_MAX_TOPICS` | `10` | Topics per snapshot run |
| `WEB_DAYS` | `7` | Trailing window for snapshot runs |
| `WORLDWIDE_REFRESH_TTL_MINUTES` | `120` | Global snapshot refresh cadence |
| `GEO_CACHE_TTL_MINUTES` | `360` | How long a near-me region stays cached |
| `NOMINATIM_USER_AGENT` | derived | Overrides the reverse-geocode User-Agent |
| `NOMINATIM_CONTACT` | — | Contact address embedded in that User-Agent |

### Quota, if you host this for real

The politeness budget is per server, not per visitor, and the defaults assume
that. Reads are free — every visitor is served the same cached render — so the
only thing that costs quota is a refresh.

- **All refreshes are serialized behind one lock.** Two visitors arriving
  during a cold start trigger one run, not two, and a near-me request for a
  region that is already being fetched waits for that result instead of
  starting a second fetch. This matters because YouTube quota and
  Amazon/Trends rate limits apply to your server's single IP, not per user.
- **The worldwide snapshot costs about `WEB_MAX_TOPICS × 101` YouTube units
  per refresh** (~1,010 at the default 10), so at a 2h cadence it is ~12,000
  units/day against a 10,000/day free quota. Either raise
  `WORLDWIDE_REFRESH_TTL_MINUTES` to 180+, lower `WEB_MAX_TOPICS`, or expect
  YouTube to drop out as `skipped` late in the day — the other three sources
  carry the run and the weights renormalize.
- **Near-me runs are the unbounded part.** Each uncached region is a full
  pipeline run. `GEO_CACHE_TTL_MINUTES` is what keeps a popular region from
  costing more than once per window; lower it only if you know your traffic is
  concentrated in a few regions.
- **Nominatim's policy is 1 request/second with an identifying User-Agent.**
  The client enforces both and caches responses, but set `NOMINATIM_CONTACT`
  to a real address before pointing traffic at it.
- **Amazon is the slowest source** at `AMAZON_DELAY_SECONDS` (default 5)
  between requests, which is most of a refresh's wall-clock time. Nothing
  waits on it, so leave the delay alone.

---

## Mathematics of the score

All of the numeric work lives in `pdradar/ranking.py`, except the raw value
each source computes before ranking. Those raw formulas are in the source
adapters and are written out first, because the ranking layer never sees
views, upvotes, or shelf rank directly. It only sees one positive number per
topic per source, plus an optional time series.

The pipeline for one topic is:

```
raw value per source
    → scale that source onto 0–100
    → weighted average of the scaled values          (level)
    → × bounded momentum multiplier
    → × cross-source agreement bonus
    → divide by the hottest topic in this run
    → composite score, 100 = hottest
```

### 1. Raw measurement, before any shared scale

These four numbers are not comparable. They are computed only so that, *inside
one source*, a bigger number means more of that source's kind of demand.

**Google Trends — recent search interest.** Trends already returns an index
from 0 to 100, but that index is relative to the other terms in the same
comparison batch (at most five terms). The value stored for a topic is the
mean of the last seven points of its interest series, which is steadier than
the single latest point:

```
L_trends = mean(last up to 7 points of the interest series)
```

**YouTube — view velocity.** For each recent video about the topic:

```
age_days = max( (now − published) / 86400 ,  0.5 )
velocity = views / age_days
```

The 0.5-day floor stops a video uploaded an hour ago from looking infinitely
fast. The topic score uses the **median** velocity, so one viral video cannot
define the topic, then a small bonus for how many videos were found (broad
creator interest):

```
S_youtube = median(velocities) × ( 1 + n / 50 )
```

`n` is the number of videos in the sample. Fifty videos raise the median by
about 2×; a handful of videos barely move it.

**Reddit — engagement-weighted mentions.** Reddit search is fuzzy, so a post
counts only when every content word of the topic appears in the title or body.
One post is weighted as:

```
engagement(post) = 1 + 0.1 × upvotes + 0.2 × comments
```

Comments are weighted twice as heavily as upvotes: writing a reply is a
stronger signal than clicking an arrow. The `1` keeps a relevant post with no
votes from vanishing. The topic value is the sum over matched posts:

```
S_reddit = Σ engagement(post)
```

**Amazon — placement plus autocomplete.** Two pieces are added.

Autocomplete: suggestions are scanned in order. A suggestion that contains
the topic's words, sitting at 0-based position `p`, contributes

```
max(10 − p, 1) × 1.5
```

Rank 1 (position 0) is worth 15; rank 10 is worth 1.5. Being the first
suggestion is much more informative than being the tenth.

Best Sellers: a matching listing at shelf rank `r` (1 = top) contributes

```
10 / ( 1 + log10( max(r, 1) ) )
```

This is a logarithm, so rank 1 is worth 10, rank 10 is worth about 5, and
rank 100 is still worth about 3.3. A linear `1/r` weight would make everything
outside the top three look almost identical. If the listing also carries a
"rank jump" percentage, that is added as `min(percent, 2000) / 50` (capped so
a single wild percentage cannot dominate). The topic value is the sum of the
autocomplete piece and the listing piece.

### 2. Linear-interpolated percentile

Scaling uses percentiles. With the values sorted ascending as `x₀ … xₙ₋₁`:

```
position = fraction × (n − 1)
low      = floor(position)
weight   = position − low
P        = x_low × (1 − weight) + x_high × weight
```

So the 95th percentile is `fraction = 0.95` and the median is `fraction = 0.50`.
One value returns itself. An empty list returns 0.

Example. Sorted Reddit values `25, 30, 120` (`n = 3`):

```
position = 0.95 × 2 = 1.9
P95      = 30 × 0.1 + 120 × 0.9 = 111
P50      = 30          (position = 1.0 exactly)
```

### 3. Robust scaling inside one source

Zero is the floor, not the smallest value in the run. Anchoring to the
minimum would force the weakest topic to score exactly 0 even when it is
genuinely popular.

The ceiling is the **lower** of two bounds:

```
ceiling = min( P95 ,  median × 5 )     when median > 0
scaled  = clamp( value / ceiling × 100 ,  0 ,  100 )
```

`OUTLIER_MEDIAN_FACTOR` is 5. If the ceiling is 0 (every value is 0), every
present topic is scored 50: there is no spread to rank.

**Why the median bound exists.** A typical run has about 10 topics. One viral
outlier is then 10–25% of the sample, so the 95th percentile interpolates
*into the outlier* and stops being a clamp. Example from the unit tests, four
values `80, 90, 100, 1_000_000`:

```
P95            = 850,015
median × 5     = 95 × 5 = 475
ceiling        = 475          (the median bound wins)
```

The viral topic scales to 100. The topic with raw value 100 scales to
`100 / 475 × 100 ≈ 21`, not to approximately 0. Using P95 alone, that same
topic would scale to `100 / 850015 × 100 ≈ 0.01` and the leaderboard would be
one spike plus a field of zeros.

### 4. Renormalizing the source weights

Default weights, from `.env`:

| Source | Symbol | Default weight |
|---|---|---|
| Google Trends | `w_trends` | 0.40 |
| YouTube | `w_youtube` | 0.20 |
| Reddit | `w_reddit` | 0.25 |
| Amazon | `w_amazon` | 0.15 |

They sum to 1, but a run often has a source missing (no API key, quota spent,
blocked). Missing sources are dropped and the rest are divided by their new
total, so the weights in use still sum to 1:

```
w′_s = w_s / Σ w_t     over sources that actually returned data
```

If every remaining weight is 0, the live sources are weighted equally.

This is applied twice. First across the sources present in the run. Then
again across the sources that saw *this particular topic*. A topic missing
from Amazon is not silently halved in the weighted average; the agreement
term below is what accounts for narrower coverage.

Example. YouTube and Amazon are skipped. The live weights are 0.40 and 0.25:

```
w′_trends = 0.40 / 0.65 ≈ 0.6154
w′_reddit = 0.25 / 0.65 ≈ 0.3846
```

### 5. Level

For a topic, let `z_s` be its scaled 0–100 value on source `s`. The level is
the weighted average over the sources that saw it:

```
level = Σ  z_s × w′_s
```

Level is still on a 0–100-ish scale. It is "how large is this topic, ignoring
whether it is rising."

### 6. Momentum

Momentum is the fractional change between the second half of a topic's own
curve and the first half. It is unit-free, so a Trends index and a YouTube
velocity series can be compared.

Let the cleaned series have length `n ≥ 4`, and let at least four points be
strictly positive (a couple of 1s among zeros is not a trend). Split at
`mid = n // 2`:

```
earlier = mean(series[:mid])
recent  = mean(series[mid:])
momentum = (recent − earlier) / earlier     if earlier > 0, else 0
```

A zero baseline returns 0 rather than "infinite growth." That case is common
on Google Trends: a low-volume term compared with a high-volume term arrives
as mostly zeros, and reporting +100% for every such term would fill the
momentum column with fake surges.

The richest per-day series for the topic is used. If no source supplied a
curve, the stored composite history from earlier runs is used instead. The
displayed percentage is `momentum × 100`.

Worked curve for wireless earbuds, eight points
`10, 12, 11, 13, 18, 20, 22, 24`:

```
earlier  = (10 + 12 + 11 + 13) / 4 = 11.5
recent   = (18 + 20 + 22 + 24) / 4 = 21
momentum = (21 − 11.5) / 11.5      = 0.826     (+82.6%)
```

### 7. Rising-query growth, when the curve is too sparse

Google also reports "rising related query" growth as a percentage that can
run from about +100% to about +25,000%, plus a `Breakout` label for anything
above 5,000% (stored as 5,000). A hard clamp would make every strong riser
show the same saturated momentum.

The percentage `g` is mapped through a saturating exponential that approaches
0.50 and never reaches it:

```
m_growth = 0.50 × ( 1 − e^( −g / 12000 ) )     if g > 0, else 0
```

| Reported growth | Mapped momentum |
|---|---|
| +100% | 0.004 |
| +5,000% (Breakout) | 0.170 |
| +10,650% | 0.294 |
| +24,750% | 0.436 |

The cap is 0.50 on purpose. This is the growth of a *related query*, not of
the topic's own curve, so it must not by itself mark the topic as surging
(surging starts at +60%, below). The topic's momentum becomes

```
momentum = max( curve momentum , m_growth )
```

### 8. Direction labels

The fractional momentum is bucketed for the report. These thresholds do not
change the numeric score; the multiplier in the next section does.

| Momentum | Label |
|---|---|
| ≥ +0.60 | surging |
| ≥ +0.15 | rising |
| between −0.15 and +0.15 | steady |
| ≤ −0.15 | cooling |
| ≤ −0.40 | falling |

The earbuds example (+0.826) is **surging**. A topic at −0.15 sits on the
cooling boundary.

### 9. Momentum multiplier

Raw momentum is not added to the score. A tiny topic with a +900% blip would
otherwise outrank something genuinely large. Momentum becomes a multiplier
clamped to `[0.70, 1.60]`:

```
momentum_factor = clamp( 1 + 0.5 × momentum ,  0.70 ,  1.60 )
```

| Momentum | Unclamped `1 + 0.5 m` | Factor used |
|---|---|---|
| +82.6% | 1.413 | 1.413 |
| +60% | 1.30 | 1.30 |
| +200% | 2.00 | 1.60 (ceiling) |
| 0 | 1.00 | 1.00 |
| −40% | 0.80 | 0.80 |
| −80% | 0.60 | 0.70 (floor) |

A surging topic can be lifted by at most 60%. A collapsing topic can be cut
by at most 30%. The level still dominates.

### 10. Agreement

Let `k` be how many sources returned a value for this topic, and `N` how many
sources returned anything in the run.

```
confidence        = k / N                         (shown as a percentage)
confidence_factor = 1 + (k − 1) × 0.12
```

`CONFIDENCE_BONUS` is 0.12. One source is a factor of 1.00 (no bonus). Two
sources is 1.12, three is 1.24, four is 1.36. The displayed confidence and
the multiplier are different quantities: confidence says "what fraction of
the live sources saw this," and the factor is the bonus applied to the score.

### 11. Composite, then scale so the leader is 100

```
raw        = level × momentum_factor × confidence_factor
composite  = raw / max(raw in this run) × 100
```

Rounded to two decimal places. Sorting is by composite descending, then by
name. Rank 1 is the hottest topic.

If the momentum and agreement multipliers were applied without this last
division, several topics could pile up against a hard cap of 100. Dividing by
the peak keeps the whole range in use and matches the "100 = hottest" reading
on the dashboard.

### 12. Rank movement

This is not part of the score. If the topic appeared in the previous run:

```
rank_delta = previous_rank − current_rank
```

Positive means it moved up the leaderboard. `None` means it is new, shown as
"new" rather than as a move of zero.

### Worked example

Three topics, only Google Trends and Reddit live (YouTube and Amazon
skipped). Weights in use: Trends 0.6154, Reddit 0.3846. Every topic is seen
by both sources, so `k = 2`, `N = 2`, `confidence = 1`, and
`confidence_factor = 1.12`.

Raw inputs:

| Topic | Trends level (mean of last week) | Trends series | Reddit engagement |
|---|---|---|---|
| Air fryer | 80 | 70, 72, 68, 74, 78, 82, 85, 88 | 120 |
| Wireless earbuds | 40 | 10, 12, 11, 13, 18, 20, 22, 24 | 30 |
| Standing desk | 20 | 30, 28, 29, 27, 26, 25, 24, 22 | 25 |

**Scale Trends.** Sorted raw values `20, 40, 80`.

```
P95 = 40 × 0.1 + 80 × 0.9 = 76
median × 5 = 200
ceiling = 76
```

```
air fryer         80 / 76 × 100 = 100     (clamped)
wireless earbuds  40 / 76 × 100 = 52.63
standing desk     20 / 76 × 100 = 26.32
```

**Scale Reddit.** Sorted `25, 30, 120`. `P95 = 111`, `median × 5 = 150`,
ceiling = 111.

```
air fryer         120 / 111 × 100 = 100   (clamped)
wireless earbuds   30 / 111 × 100 = 27.03
standing desk      25 / 111 × 100 = 22.52
```

**Level** = `0.6154 × z_trends + 0.3846 × z_reddit`.

| Topic | Level | Momentum | Factor | Raw = level × factor × 1.12 | Final score |
|---|---|---|---|---|---|
| Air fryer | 100.00 | +17.3% (rising) | 1.086 | 121.66 | **100.00** |
| Wireless earbuds | 42.78 | +82.6% (surging) | 1.413 | 67.71 | **55.65** |
| Standing desk | 24.86 | −14.9% (steady) | 0.925 | 25.77 | **21.18** |

Air fryer leads on level, so it is the peak and scores 100 even though
earbuds are surging. Earbuds' momentum multiplier (1.413 vs 1.086) closes
some of that gap: without momentum they would sit near `42.78 / 100 × 100 ≈ 43`,
and with it they land at 55.65. Standing desk is slightly down
(`(24.25 − 28.5) / 28.5 = −0.149`) but not enough to leave the steady band,
and the multiplier only trims it to 0.925.

These finals are what `rank_topics` returns for this input. Re-ranking a
different set of topics would change every number, because both the scaling
ceilings and the final division are relative to the run.

### What the math will not do

- It will not say "this product has 55.65% demand." The 55.65 is a share of
  the leader's raw score inside this run.
- It will not treat a missing source as zero demand. The source is removed
  and the other weights are renormalized.
- It will not let one viral YouTube video, or one Trends term next to a much
  bigger term, invent a +100% surge. The median, the outlier ceiling, and the
  zero-baseline rule exist for those cases.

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
├── webapp.py                # `uvicorn webapp:app`
├── requirements.txt         # 6 for the CLI, 3 more for the web app
├── .env.example             # every setting, documented
├── pdradar/
│   ├── config.py            # the only module that reads os.environ
│   ├── models.py            # Signal, TopicScore, RunResult, SourceStatus
│   ├── storage.py           # SQLite; speaks dataclasses in and out
│   ├── net.py               # rate limiting, retries, cache, circuit breaker
│   ├── normalize.py         # topic keys, product-phrase mining
│   ├── ranking.py           # scaling, momentum, agreement, composite
│   ├── pipeline.py          # orchestration
│   ├── geo.py               # Nominatim reverse geocode -> Trends geo code
│   ├── demo.py              # synthetic run for --demo
│   ├── logging_setup.py
│   ├── sources/
│   │   ├── base.py          # SourceAdapter contract + error containment
│   │   ├── google_trends.py
│   │   ├── youtube.py
│   │   ├── reddit.py
│   │   └── amazon.py
│   ├── viz/
│   │   ├── terminal.py      # rich tables, sparklines, source health
│   │   ├── dashboard.py     # chart/section builders + render entry points
│   │   └── templates/       # page.html, _body.html
│   └── web/
│       ├── app.py           # create_app() + lifespan
│       ├── routes.py        # /, /api/status, /api/snapshot, /api/near-me
│       ├── service.py       # snapshot cache, refresh lock, TTL loop
│       ├── templates/       # live.html (extends viz/templates/page.html)
│       └── static/app.js    # cold-start poll, geolocation, view swap
├── scripts/run_daily.sh
├── tests/                   # python -m unittest discover -s tests -t .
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

**The 95th-percentile clamp alone was not enough.** See the scaling step in
[Mathematics of the score](#mathematics-of-the-score). With a small sample the
95th percentile interpolates into the outlier, and the clamp silently stops
working. A unit test covers that case.

**Google Trends does not accept every ISO 3166-2 code.** Subdivision geos are
undocumented, so the allowlist in `pdradar/geo.py` was checked against the live
explore endpoint rather than assumed. `US-CA`, `GB-ENG`, `IN-MH`, `CA-ON`,
`AU-NSW`, `DE-BY`, `IT-25`, `ES-MD`, `BR-SP` and `JP-13` all work. **France
does not**: Trends still uses the pre-2016 region codes (`FR-J`, `FR-V`), and
the current codes Nominatim returns (`FR-IDF`, `FR-ARA`) are rejected with a
400. France is therefore excluded from the allowlist and resolves to country
level with a note in the UI. Anything unrecognised also falls back to the
country code, so a future change on Google's side degrades rather than breaks.

**Reddit is global even in a regional view.** There is no free geo-scoping on
the Reddit API worth trusting, so near-me runs keep Reddit worldwide and say so
in a banner instead of implying the mentions are local.

**Amazon localization is partial.** Best Sellers pages parse fine on every
mapped marketplace (`.co.uk`, `.de`, `.in`, `.ca`, `.co.jp`, `.fr`, ...), but
`completion.amazon.com` only returned autocomplete suggestions for US and CA.
Other regions get Best Sellers locally and a visible caveat rather than a
silent fall back to US suggestions.

**Nominatim blocks placeholder User-Agents.** Anything containing
`example.com` is rejected outright, which is easy to trip over while testing.
Set `NOMINATIM_CONTACT` to a real address.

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
no server. The web app inlines it once per page load too, but partial updates
(cold-start swap, near-me) send only the body fragment.

**The web app shows example data and a "loading" banner.**
The first worldwide run has not finished yet. It takes a minute or two — the
page swaps itself over when the run lands. If it never does, check the server
log: every source may be unconfigured or rate limited.

**"Demand near me" says location unavailable.**
Browsers only expose `navigator.geolocation` over HTTPS or on `localhost`, so
a plain-HTTP deployment on a LAN address will not prompt. The button disables
itself with a tooltip rather than erroring.

**A region shows fewer topics than worldwide.**
Expected. Discover mode finds whatever that geo is actually searching, and
low-volume regions surface less. Trends also compares terms in batches of
five, so a regional batch can come back mostly zeros.

---

## License

MIT — do what you like. Respect the terms of service of each data source, keep
the Amazon delays polite, and do not resell scraped data.
