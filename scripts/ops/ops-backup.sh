#!/usr/bin/env bash
# Daily backup with 14-file rotation (backups/miniskydive-YYYY-MM-DD.tar.gz).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_lib.sh"

BACKUP_DIR="${BACKUP_DIR:-backups}"
KEEP="${KEEP:-14}"
DRY=""
if [ "${1:-}" = "--dry-run" ]; then DRY="--dry-run"; shift; fi
mkdir -p "$BACKUP_DIR"
out="$BACKUP_DIR/miniskydive-$(date +%F).tar.gz"
run_json "backup" backup --out "$out" $DRY >/dev/null
if [ -z "$DRY" ]; then
  ls -1t "$BACKUP_DIR"/miniskydive-*.tar.gz 2>/dev/null | tail -n +$((KEEP + 1)) | while IFS= read -r old; do
    log "rotate: removing $old"
    rm -f -- "$old"
  done
  log "backup written: $out"
else
  log "backup dry-run complete (no file written)"
fi
