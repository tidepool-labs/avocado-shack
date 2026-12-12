#!/usr/bin/env bash
# Offline pre-review check; does not replace required CI. Use an environment
# with Ruff and the CI-pinned Pillow already installed. No browser is launched.
# Usage: bash scripts/check-fast.sh [base-ref]  (default: origin/main)
# Exit: 0 pass; 1 check failed; 2 mixed index/worktree; 3 no changes;
# 4 Git error or unsupported working-file conversions.
# Do not edit the working tree while the check is running.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
exec python3 -B -m scripts.check_fast "$@"
