#!/usr/bin/env bash
# Run Phase 0 Scout (OpenRouter) diagnostic on *this* machine from the **repo root**.
#
#   Mac (local clone — ~/kalshi-bot does NOT exist here):
#     cd "/path/to/Trading bot" && ./scripts/run_test_scout.sh
#   EC2 (deploy dir is ~/kalshi-bot):
#     cd ~/kalshi-bot && ./scripts/run_test_scout.sh
#
# Do not nest `ssh -i ...pem` from EC2 — the .pem is on your laptop.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT"
exec "${ROOT}/venv/bin/python" "${ROOT}/scripts/test_scout.py"
