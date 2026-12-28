#!/usr/bin/env bash
# Daily sync. Any options are passed on, for example: scripts/sync.sh --demo
set -euo pipefail
cd "$(dirname "$0")/.."
# Take the two values this script needs instead of loading every secret into the environment.
INGEST_KEY="$(sed -n 's/^INGEST_KEY=//p' .env)"
PORT="$(sed -n 's/^PORT=//p' .env)"
STOCKS="$(sed -n 's/^STOCKS=//p' .env)"
export INGEST_KEY STOCKS SCOUT_URL="http://localhost:${PORT:-8080}"
exec .venv/bin/python -m scout.collector.sync "$@"
