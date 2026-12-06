#!/usr/bin/env bash
# Thin shell around tools/validation_runner.py (P1 unified local runner).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONPATH="${ROOT}${PYTHONPATH:+:${PYTHONPATH}}"
cd "$ROOT"
exec python3 "$ROOT/tools/validation_runner.py" "$@"
