#!/usr/bin/env bash
# Post-upgrade sequence: stop daemon → schema → migrate → lint → start daemon → preflight.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_lib.sh"

DRY=""
if [ "${1:-}" = "--dry-run" ]; then DRY="--dry-run"; shift; fi
if [ -z "$DRY" ]; then
  "$SKYDIVE_BIN" daemon stop --json >/dev/null 2>&1 || log "daemon stop skipped (not running)"
fi
run_json "schema" schema >/dev/null
run_json "migrate dry-run" migrate --dry-run >/dev/null
if [ -n "$DRY" ]; then
  log "upgrade dry-run complete"
  exit 0
fi
run_json "migrate apply" migrate --apply --yes >/dev/null
run_json "routine lint --all" routine lint --all >/dev/null
"$SKYDIVE_BIN" daemon start --json >/dev/null || die "daemon start failed — run: skydive-agent daemon start --json"
"$DIR/ops-preflight.sh"
