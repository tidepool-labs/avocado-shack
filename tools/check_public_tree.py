"""Count host paths and machine identities in committed text without printing matches."""

import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys


def host_path_patterns(home: str, hostname: str) -> list[str]:
    home_path = PurePosixPath(home)
    patterns = []
    # The standard hosted CI home is not a private workstation path.
    if home_path.is_absolute() and len(home_path.parts) > 1 and home_path.parts != ("/", "home", "runner"):
        patterns.append(re.escape(str(home_path)) + r"($|[^a-zA-Z0-9_.-])")
    if hostname:
        short, dot, _ = hostname.partition(".")
        host = re.escape(hostname)
        if dot:
            host = rf"({host}|{re.escape(short)}\.[a-zA-Z0-9-]+\.ts\.net)"
        patterns.append(r"(^|[^a-zA-Z0-9_.-])" + host + r"($|[^a-zA-Z0-9_.-])")
    return patterns


def count_findings(root: Path, patterns: list[str]) -> int:
    if not patterns:
        return 0
    command = ["git", "grep", "--no-textconv", "-I", "-h", "-c", "-i", "-E"]
    for pattern in patterns:
        command.extend(["-e", pattern])
    # Scan blobs, not the working tree, and never read untracked files or follow symlinks.
    result = subprocess.run([*command, "HEAD", "--"], cwd=root, capture_output=True, check=False)
    if result.returncode == 1 and not result.stderr:
        return 0
    result.check_returncode()
    return sum(int(line) for line in result.stdout.splitlines())


def main() -> int:
    try:
        hostname = subprocess.check_output(["hostname", "-f"], stderr=subprocess.DEVNULL, text=True).strip()
    except (OSError, subprocess.SubprocessError):
        hostname = ""
    patterns = host_path_patterns(os.environ.get("HOME", ""), hostname)
    try:
        count = count_findings(Path(__file__).resolve().parents[1], patterns)
    except (OSError, ValueError, subprocess.SubprocessError):
        # Error text can include the actual patterns or private paths.
        print("Public tree privacy scan incomplete: unable to scan the requested tree.", file=sys.stderr)
        return 2
    print(f"Public tree privacy scan: {count} matching text lines (report only).")
    if not hostname:
        print("Public tree privacy scan incomplete: hostname unavailable.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
