#!/usr/bin/env bash
# Weekly prune preview; pass --apply to actually prune experience/divergence/cache.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_lib.sh"

APPLY=""
if [ "${1:-}" = "--apply" ]; then APPLY="--apply"; shift; fi
run_json "experience prune" experience prune $APPLY >/dev/null
run_json "divergence prune" divergence prune $APPLY >/dev/null
run_json "cache frames" cache clear --what frames $APPLY >/dev/null
run_json "cache tmp" cache clear --what tmp $APPLY >/dev/null
run_json "cache ocr" cache clear --what ocr $APPLY >/dev/null
log "prune ${APPLY:+applied}${APPLY:-preview complete}"
