"""AGE-4166 TRIAL, not for merge: does Git's automatic maintenance race the fixture of hass/tests/test_preview_overlay.py?

Usage: python3 -u .github/trial_git_lock_probe.py [N=300] [runs of the real test module=40]   (from the repo root)
Builds the test's own fixture (init, add, commit of two files) N times each way and looks at the fixture's .git right
after the commit returns, as the test's `self.before = tree(self.wt)` does:
  as on main          no maintenance setting
  configured          `maintenance.auto false` and `gc.auto 0` in the repository before the commit
each with no load and with one busy process per core. Counts: maintenance.lock present at once, and the set of file
names under the fixture changing within the next 0.3 s. Then runs the real test module some times under load and
counts the runs that fail. Everything lives in a temporary directory that is removed at the end.
"""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

N = int(sys.argv[1]) if len(sys.argv) > 1 else 300
RUNS = int(sys.argv[2]) if len(sys.argv) > 2 else 40


def git(where, *args):
    subprocess.run(["git", "-C", str(where), *args], check=True, capture_output=True)


def names(root):
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


def fixture(base, i, configured):
    wt = base / f"wt{i}"
    (wt / "storefront-mockup" / "assets").mkdir(parents=True)
    (wt / "storefront-mockup" / "index.html").write_bytes(b"<p>tracked</p>")
    (wt / "storefront-mockup" / "assets" / "logo.png").write_bytes(b"\x89PNG fixture logo")
    git(wt, "init", "-q")
    if configured:
        git(wt, "config", "maintenance.auto", "false")
        git(wt, "config", "gc.auto", "0")
    git(wt, "add", "-A")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "fixture")
    first = names(wt)
    lock = ".git/objects/maintenance.lock" in first
    changed, end = False, time.monotonic() + 0.3
    while time.monotonic() < end and not changed:
        changed = names(wt) != first
        time.sleep(0.01)
    return lock, changed


print(subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip(), "| cores", os.cpu_count(), flush=True)
for load in (0, os.cpu_count() or 2):
    busy = [subprocess.Popen(["sh", "-c", "while :; do :; done"]) for _ in range(load)]
    try:
        for configured in (False, True):
            with tempfile.TemporaryDirectory(prefix="trial-git-lock-") as raw:
                results = [fixture(Path(raw), i, configured) for i in range(N)]
            print(f"TRIAL-GIT-LOCK load {load} busy processes, {'configured' if configured else 'as on main'}: "
                  f"{N} fixtures, maintenance.lock present at once in {sum(r[0] for r in results)}, "
                  f"file names changed within 0.3 s in {sum(r[1] for r in results)}", flush=True)
        if load:
            failed, shown = 0, False
            for _ in range(RUNS):
                done = subprocess.run([sys.executable, "-m", "unittest", "hass.tests.test_preview_overlay"],
                                      capture_output=True, text=True)
                failed += done.returncode != 0
                if done.returncode and not shown:
                    shown = True
                    print("first failing run, last lines:\n" + "\n".join(done.stderr.splitlines()[-12:])[:1500], flush=True)
            print(f"TRIAL-GIT-LOCK real module hass.tests.test_preview_overlay under load {load}: {failed} of {RUNS} runs failed", flush=True)
    finally:
        for proc in busy:
            proc.kill()
