#!/usr/bin/env bash
#
# Recurring radar run, suitable for cron or launchd.
#
# cron (every day at 08:15):
#   15 8 * * * /path/to/ProductDemandRadar/scripts/run_daily.sh >> /tmp/radar-cron.log 2>&1
#
# launchd (macOS): see the README for a ready-made plist.
#
# Why a wrapper: cron runs with a minimal environment and an arbitrary working
# directory, so we resolve the project root ourselves and use the venv's
# interpreter directly rather than relying on `source activate`.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

PYTHON="$PROJECT_ROOT/.venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
    PYTHON="$(command -v python3)"
fi

# Keywords to track on every run. Override with: KEYWORDS="a, b" ./run_daily.sh
KEYWORDS="${KEYWORDS:-wireless earbuds, air fryer, robot vacuum, standing desk}"
DAYS="${DAYS:-30}"

echo "[$(date '+%Y-%m-%d %H:%M:%S')] ProductDemandRadar starting"

# --quiet suppresses the terminal report (nobody reads it in a cron log) but
# still writes the database, the dashboard and the JSON snapshot.
"$PYTHON" main.py \
    --keywords "$KEYWORDS" \
    --days "$DAYS" \
    --quiet \
    --output "data/reports/latest.html" \
    --json "data/reports/latest.json"

status=$?
echo "[$(date '+%Y-%m-%d %H:%M:%S')] finished with exit code $status"
exit $status
