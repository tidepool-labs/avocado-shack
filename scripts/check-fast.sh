#!/usr/bin/env bash
# Offline pre-review check; does not replace required CI. Use an environment
# with Ruff and the CI-pinned Pillow already installed. No browser is launched.
# Usage: bash scripts/check-fast.sh [base-ref]  (default: origin/main)
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
printf '\n== ruff ==\n'
ruff check --no-cache --select E9,F63,F7,F82 hass/ scripts/check_fast.py
python3 -B -m scripts.check_fast "$@"
