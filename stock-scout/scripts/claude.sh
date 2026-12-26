#!/usr/bin/env bash
# Lets the agents use your Claude subscription. Sign in first: claude auth login
set -euo pipefail
cd "$(dirname "$0")/.."
exec .venv/bin/python -m scout.claude.app "$@"
