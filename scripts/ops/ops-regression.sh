#!/usr/bin/env bash
# Run `routine verify` for every verified routine; exit non-zero if any gate fails.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_lib.sh"

[ "${1:-}" = "--dry-run" ] && { log "dry-run: regression is read-only"; shift || true; }

out=$(run_json "routine list" routine list --status verified)
ids=$(printf '%s' "$out" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("\n".join(i["id"] for i in d["data"]["items"]))')
[ -z "$ids" ] && { log "no verified routines"; exit 0; }
fail=0
while IFS= read -r rid; do
  [ -z "$rid" ] && continue
  if ! run_json "verify $rid" routine verify "$rid" >/dev/null; then
    log "regression failed for $rid — run: skydive-agent routine verify $rid --json"
    fail=1
  fi
done <<< "$ids"
[ "$fail" -eq 0 ] || exit 1
