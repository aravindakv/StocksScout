#!/usr/bin/env bash
# Writes a compressed database dump to backups/ and keeps the newest 14.
#   scripts/backup.sh
#   scripts/backup.sh restore backups/scout-20260105-1830.dump
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ "${1:-}" == "restore" ]]; then
  file="${2:?name the dump to restore}"
  [[ -f "$file" ]] || { echo "no such file: $file" >&2; exit 1; }
  read -r -p "Replace ALL data in the database with $file? Type yes: " answer
  [[ "$answer" == "yes" ]] || { echo "nothing changed"; exit 1; }
  docker compose stop gateway marketdata screener agents worker
  docker compose exec -T postgres pg_restore -U postgres -d scout --clean --if-exists --single-transaction < "$file"
  docker compose up -d
  exit 0
fi

umask 077 # the dump contains your holdings
mkdir -p backups
file="backups/scout-$(date +%Y%m%d-%H%M%S).dump"
docker compose exec -T postgres pg_dump -U postgres -d scout --format=custom > "$file.part"
mv "$file.part" "$file" # a dump that failed half way never gets the final name
ls -1t backups/scout-*.dump | tail -n +15 | xargs -r rm --
echo "wrote $file ($(du -h "$file" | cut -f1))"
