#!/usr/bin/env bash
# Disaster recovery: restore --dry-run first; require --yes to actually restore, then doctor.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_lib.sh"

FILE="${1:-}"; shift || true
[ -n "$FILE" ] || die "usage: ops-restore.sh <backup.tar.gz> [--yes]"
APPLY=0
for arg in "$@"; do [ "$arg" = "--yes" ] && APPLY=1; done
run_json "restore dry-run" restore --from "$FILE" --dry-run >/dev/null
if [ "$APPLY" -ne 1 ]; then
  log "preview passed — re-run with --yes to restore (a pre-restore backup is created automatically)"
  exit 0
fi
run_json "restore apply" restore --from "$FILE" --yes >/dev/null
run_json "doctor" doctor >/dev/null
log "restore complete"
