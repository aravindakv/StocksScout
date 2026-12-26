#!/usr/bin/env bash
# Imports company accounts or news. Run it without options to see examples.
set -euo pipefail
# Paths of files are meant from where you are, so make them absolute before changing the folder.
args=()
for a in "$@"; do [[ -f "$a" ]] && args+=("$(realpath "$a")") || args+=("$a"); done
set -- "${args[@]:---help}"
cd "$(dirname "$0")/.."
INGEST_KEY="$(sed -n 's/^INGEST_KEY=//p' .env)"
PORT="$(sed -n 's/^PORT=//p' .env)"
export INGEST_KEY SCOUT_URL="http://localhost:${PORT:-8080}"
exec .venv/bin/python -m scout.collector.imports "$@"
