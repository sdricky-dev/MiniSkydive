#!/usr/bin/env bash
# Quarantine triage: list quarantined routines, show evidence, verify gates, suggest next commands.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_lib.sh"

out=$(run_json "quarantine status" routine quarantine status)
ids=$(printf '%s' "$out" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("\n".join(i["routine_id"] for i in d["data"]["items"]))')
if [ -z "$ids" ]; then log "no quarantined routines"; exit 0; fi
while IFS= read -r rid; do
  [ -z "$rid" ] && continue
  log "=== triage $rid ==="
  run_json "show $rid" routine show "$rid" >/dev/null || true
  run_json "divergences $rid" divergence list --routine "$rid" --since 7d >/dev/null || true
  run_json "verify $rid" routine verify "$rid" >/dev/null || log "verify failed for $rid — fix gates before lifting"
  printf '[ops] next: skydive-agent routine proposal from-divergence %s <divergence_id> | skydive-agent routine quarantine lift %s --reason "reviewed"\n' "$rid" "$rid" >&2
done <<< "$ids"
