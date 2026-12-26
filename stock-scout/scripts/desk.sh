#!/usr/bin/env bash
# Opens the order desk. Sign in to Kite first: kite auth login
set -euo pipefail
cd "$(dirname "$0")/.."
exec .venv/bin/python -m scout.desk.app
