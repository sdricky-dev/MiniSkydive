#!/usr/bin/env bash
# Machine migration: backup bundle (export) or restore bundle (--restore).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_lib.sh"

if [ "${1:-}" = "--restore" ]; then
  FILE="${2:-}"; [ -n "$FILE" ] || die "usage: ops-import-export.sh --restore <bundle.tar.gz> [--yes]"
  "$DIR/ops-restore.sh" "$FILE" "${3:-}"
else
  OUT="${1:-backups/miniskydive-$(date +%F).tar.gz}"
  run_json "backup" backup --out "$OUT" >/dev/null
  log "bundle written: $OUT — copy to target and run: ops-import-export.sh --restore $OUT"
fi
