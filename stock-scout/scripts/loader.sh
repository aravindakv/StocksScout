#!/usr/bin/env bash
# Loads real data by itself whenever Stock Scout runs. Install it once:
#   scripts/loader.sh install      start it now and at every login to this computer
#   scripts/loader.sh status       is it running, and what did it do last
#   scripts/loader.sh log          follow what it does (Ctrl+C ends the view, not the loader)
#   scripts/loader.sh stop | start | restart
#   scripts/loader.sh uninstall
#   scripts/loader.sh run          run it in this terminal instead, for computers without systemd
set -euo pipefail
cd "$(dirname "$0")/.."
here="$PWD" name=stock-scout-loader
unit="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$name.service"
case "${1:-help}" in
  install)
    kite="$(command -v kite || true)"
    [[ -n "$kite" ]] || { echo "kite is not installed or not on PATH (docs/02-install-tools.md)"; exit 1; }
    [[ -x .venv/bin/python ]] || { echo "there is no .venv in $here (step 1)"; exit 1; }
    systemctl --user show-environment >/dev/null 2>&1 || { echo "no systemd here. Keep this open in a terminal instead: scripts/loader.sh run"; exit 1; }
    mkdir -p "$(dirname "$unit")" data/trades
    safe() { printf '%s' "${1//%/%%}"; } # systemd reads % as a placeholder
    cat > "$unit" <<UNIT
[Unit]
Description=Stock Scout: loads real data while the containers run
StartLimitIntervalSec=0

[Service]
WorkingDirectory=$(safe "$here")
Environment="PATH=$(safe "$(dirname "$kite"):/usr/local/bin:/usr/bin:/bin")" "KITE_BIN=$(safe "$kite")"
ExecStart="$(safe "$here/.venv/bin/python")" -m scout.collector.loader
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
UNIT
    systemctl --user daemon-reload
    systemctl --user enable "$name"
    systemctl --user restart "$name"
    echo "The loader runs. From now on, docker compose up is enough. Once a day: kite auth login" ;;
  status) systemctl --user --no-pager --lines=15 status "$name" ;;
  log) exec journalctl --user -u "$name" -n 50 -f ;;
  start | stop | restart) systemctl --user "$1" "$name" ;;
  uninstall)
    systemctl --user disable --now "$name" || true
    rm -f "$unit"
    systemctl --user daemon-reload ;;
  run) exec .venv/bin/python -m scout.collector.loader ;;
  *) sed -n '2,9p' scripts/loader.sh ;;
esac
