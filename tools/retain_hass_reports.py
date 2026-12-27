"""Back up local Hass reports or advance a checkout with archive verification."""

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


def checkout_root(worktree):
    repo = worktree.resolve(strict=True)
    root = Path(os.fsdecode(git(repo, "rev-parse", "--show-toplevel").rstrip(b"\n")))
    if repo != root.resolve(strict=True):
        raise RetentionError("Use the root of the checkout to be updated.")
    return repo


def private_destination(repo, destination):
    parent = destination.parent.resolve(strict=True)
    parent_info = parent.stat()
    if not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != os.getuid() or parent_info.st_mode & 0o077:
        raise RetentionError("Use an existing owner-only destination parent outside Git repositories.")
    probe = subprocess.run(["git", "-C", str(parent), "rev-parse", "--git-dir"], capture_output=True)
    if parent.is_relative_to(repo) or probe.returncode == 0:
        raise RetentionError("Do not put the backup in a Git checkout or repository.")
    return parent / destination.name


def regular_file(path):
    if path.resolve(strict=True) != path or not stat.S_ISREG(path.lstat().st_mode):
        raise RetentionError("Expected regular report and archive files with no symlinks.")


def backup(worktree, destination):
    repo = checkout_root(worktree)
    target = private_destination(repo, destination)
    tracked = git(repo, "ls-files", "-z", "--", *REPORTS).split(b"\0")
    if sorted(tracked) != sorted([b"", *(os.fsencode(path) for path in REPORTS)]):
        raise RetentionError("Expected all 19 paths tracked; stop and reconcile the checkout before updating.")
    for path in REPORTS:
        regular_file(repo / path)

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


def advance(worktree, destination, revision):
    repo = checkout_root(worktree)
    target = os.fsdecode(git(repo, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}").strip())
    if revision != target:
        raise RetentionError("Supply the full approved commit ID, not a branch or tag.")
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    git(repo, "merge-base", "--is-ancestor", head, target)
    if git(repo, "status", "--porcelain=v1", "--untracked-files=no"):
        raise RetentionError("Reconcile tracked changes before updating.")
    # Protect changes to currently tracked report paths, including removals and renames.
    tracked = set(git(repo, "ls-tree", "-r", "--name-only", "-z", head, "--", *REPORTS).split(b"\0"))
    changed = set(git(repo, "diff", "--no-renames", "--name-only", "-z", head, target, "--", *REPORTS).split(b"\0"))
    affected = sorted(os.fsdecode(path) for path in (tracked & changed) if path)
    if affected:
        archive = private_destination(repo, destination)
        marker = archive / "COMPLETE"
        regular_file(marker)
        for path in affected:
            source, copy = repo / path, archive / path
            regular_file(source)
            regular_file(copy)
            with source.open("rb") as original, copy.open("rb") as saved:
                if not same_bytes(original, saved):
                    raise RetentionError("An affected report does not match its archive; verify a fresh backup.")
    if git(repo, "rev-parse", "HEAD").decode().strip() != head:
        raise RetentionError("HEAD moved during the check; stop and reconcile this checkout.")
    git(repo, "merge", "--ff-only", "--no-overwrite-ignore", target)
    if git(repo, "rev-parse", "HEAD").decode().strip() != target:
        raise RetentionError("Update did not reach the approved commit; inspect the checkout.")
    return len(affected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("worktree", type=Path)
    parser.add_argument("archive_directory", type=Path)
    parser.add_argument("--advance", metavar="APPROVED_FULL_SHA")
    args = parser.parse_args()
    try:
        if args.advance is not None:
            count = advance(args.worktree, args.archive_directory, args.advance)
            print(f"Advanced to the approved commit after verifying {count} affected local reports.")
            return 0
        backup(args.worktree, args.archive_directory)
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
