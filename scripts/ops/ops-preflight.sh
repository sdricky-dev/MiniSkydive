#!/usr/bin/env bash
# Daily/upgrade preflight: doctor → daemon status → routine lint --all → experience doctor → audit verify.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_lib.sh"

[ "${1:-}" = "--dry-run" ] && { log "dry-run: preflight is read-only; running checks"; }
shift || true

fail=0
run_json "doctor" doctor >/dev/null || fail=1
run_json "daemon status" daemon status >/dev/null || fail=1
run_json "routine lint --all" routine lint --all >/dev/null || fail=1
run_json "experience doctor" experience doctor >/dev/null || fail=1
run_json "audit verify" audit verify >/dev/null || fail=1
if [ "$fail" -ne 0 ]; then
  die "preflight failed — inspect the failing JSON above (doctor/audit verify print hints)"
fi
log "preflight passed"
