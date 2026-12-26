#!/usr/bin/env bash
# Offline pre-review check; does not replace required CI. Use an environment
# with Ruff and the CI-pinned Pillow already installed. No browser is launched.
# Usage: bash scripts/check-fast.sh [base-ref]  (default: origin/main)
# Exit: 0 pass; 1 check failed; 2 mixed index/worktree; 3 no changes;
# 4 Git error, symlinked inputs or unsupported working-file conversions.
# Do not edit the working tree while the check is running.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
# The Python runner cannot check its own inputs before it has been imported.
for path in scripts scripts/__init__.py scripts/check-fast.sh scripts/check_fast.py; do
    if [[ -L "$path" ]]; then
        printf 'RESULT REFUSE-GIT exit=4: symlink on a check input: %s\n' "$path" >&2
        exit 4
    fi
done
exec python3 -B -m scripts.check_fast "$@"
