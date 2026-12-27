"""Operator-only, local backup of the reports removed by PR #996."""

import argparse
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys


REPORTS = (
    "reports/hass-chaos/CHAOS-REPORT.md",
    "reports/hass-chaos/FIX-PLAN.md",
    "reports/hass-chaos/cards/approve-yes-please-t2.png",
    "reports/hass-chaos/cards/edit-no-wait-t2.png",
    "reports/hass-chaos/cards/edit-source-miners-t2.png",
    "reports/hass-chaos/cards/intake-glue-caption-t1.png",
    "reports/hass-chaos/cards/intake-jam-organic-t1.png",
    "reports/hass-chaos/cards/intake-nonfood-candle-t1.png",
    "reports/hass-chaos/transcripts-compact.txt",
    "reports/hass-chaos/transcripts-full.txt",
    "reports/hass-chaos/transcripts-text-openers.txt",
    "reports/hermes-handoff/OWNER_AND_PRODUCT_BRIEF.txt",
    "reports/hermes-handoff/archive-verification.json",
    "reports/hermes-handoff/migration-api-verification.json",
    "reports/hiking-club/catalog-hike-installed-20261028.json",
    "reports/hiking-club/catalog-hike-qa-20261028.json",
    "reports/hiking-club/map-private-installation-20261027.json",
    "reports/hiking-club/map-upgrade-qa-20261027.json",
    "reports/hiking-club/qa-20261027.json",
)


class RetentionError(Exception):
    pass


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL)


def same_bytes(source, copy):
    source.seek(0)
    copy.seek(0)
    while True:
        chunk = source.read(65536)
        if chunk != copy.read(65536):
            return False
        if not chunk:
            return True


def backup(worktree, destination):
    repo = worktree.resolve(strict=True)
    root = Path(os.fsdecode(git(repo, "rev-parse", "--show-toplevel").rstrip(b"\n")))
    if repo != root.resolve(strict=True):
        raise RetentionError("Use the root of the checkout to be updated.")
    parent = destination.parent.resolve(strict=True)
    parent_info = parent.stat()
    if not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != os.getuid() or parent_info.st_mode & 0o077:
        raise RetentionError("Use an existing owner-only destination parent outside Git repositories.")
    probe = subprocess.run(["git", "-C", str(parent), "rev-parse", "--git-dir"], capture_output=True)
    if parent.is_relative_to(repo) or probe.returncode == 0:
        raise RetentionError("Do not put the backup in a Git checkout or repository.")
    target = parent / destination.name
    tracked = git(repo, "ls-files", "-z", "--", *REPORTS).split(b"\0")
    if sorted(tracked) != sorted([b"", *(os.fsencode(path) for path in REPORTS)]):
        raise RetentionError("Expected all 19 paths tracked; stop and reconcile the checkout before updating.")
    for path in REPORTS:
        source = repo / path
        if source.resolve(strict=True) != source or not stat.S_ISREG(source.lstat().st_mode):
            raise RetentionError("Expected regular report files with no symlinks.")

    target.mkdir(mode=0o700)  # exclusive: never overwrite a prior or incomplete backup
    os.umask(0o077)
    for path in REPORTS:
        dest = target / path
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(repo / path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise RetentionError("A report changed type; stop without updating.")
            with dest.open("x+b") as copy:
                shutil.copyfileobj(source, copy)
                copy.flush()
                if not same_bytes(source, copy):
                    raise RetentionError("A backup file did not match the working file.")
    (target / "COMPLETE").touch(exist_ok=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("worktree", type=Path)
    parser.add_argument("new_backup_directory", type=Path)
    args = parser.parse_args()
    try:
        backup(args.worktree, args.new_backup_directory)
    except RetentionError as exc:
        print(f"Backup not verified; do not update. {exc}", file=sys.stderr)
        return 1
    except (OSError, subprocess.CalledProcessError):
        print("Backup not verified; do not update. Check the inputs and use a new destination for any retry.",
              file=sys.stderr)
        return 1
    print(f"Verified {len(REPORTS)} local report copies; COMPLETE written. Checkout unchanged.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
