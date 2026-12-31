#!/usr/bin/env bash
# Shared helpers for scripts/ops/*.sh (thin wrappers around `skydive-agent ... --json`).
set -euo pipefail

SKYDIVE_BIN="${SKYDIVE_BIN:-skydive-agent}"
VERBOSE="${VERBOSE:-0}"
if [ -z "${PYTHON_BIN:-}" ]; then
  if command -v python3 >/dev/null 2>&1; then PYTHON_BIN="python3"; else PYTHON_BIN="python"; fi
fi

log() { printf '[ops] %s\n' "$*" >&2; }
die() { printf '[ops] ERROR: %s\n' "$*" >&2; exit 1; }

# run_json NAME ARGS... : run `skydive-agent ARGS... --json`, verify envelope ok=true.
run_json() {
  local name="$1"; shift
  local out
  if [ "$VERBOSE" = "1" ]; then log "run: $SKYDIVE_BIN $* --json"; fi
  if ! out=$("$SKYDIVE_BIN" "$@" --json); then
    printf '[ops] FAIL %s\n%s\n' "$name" "$out" >&2
    return 1
  fi
  if ! printf '%s' "$out" | "$PYTHON_BIN" -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get("ok") else 1)'; then
    printf '[ops] FAIL %s\n%s\n' "$name" "$out" >&2
    return 1
  fi
  printf '[ops] OK %s\n' "$name" >&2
  printf '%s' "$out"
}
