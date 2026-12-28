#!/usr/bin/env bash
# Downloads announcements, company accounts and the list of large, mid and small caps, and imports them.
set -euo pipefail
cd "$(dirname "$0")/.."
INGEST_KEY="$(sed -n 's/^INGEST_KEY=//p' .env)"
INDIANAPI_KEY="$(sed -n 's/^INDIANAPI_KEY=//p' .env)"
PORT="$(sed -n 's/^PORT=//p' .env)"
export INGEST_KEY INDIANAPI_KEY SCOUT_URL="http://localhost:${PORT:-8080}"
exec .venv/bin/python -m scout.collector.downloads "${@:---help}"
