#!/usr/bin/env bash
# Collect a redacted diagnostics bundle and print its path.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_lib.sh"

OUT="${1:-diag-$(date +%s).zip}"
run_json "diagnostics collect" diagnostics collect --out "$OUT" >/dev/null
log "diagnostics bundle written: $OUT"
