#!/usr/bin/env bash
# Failure drill: run a routine with an injection rule file in dry-run mode and inspect divergence output.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_lib.sh"

RID="${1:-}"; RULES="${2:-}"
[ -n "$RID" ] && [ -n "$RULES" ] || die "usage: ops-failure-drill.sh <routine_id> <rules.yaml> [--dry-run]"
run_json "failure drill $RID" routine run "$RID" --inject "$RULES" --dry-run
