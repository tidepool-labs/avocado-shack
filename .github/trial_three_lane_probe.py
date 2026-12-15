"""AGE-4166 TRIAL, not for merge: why did hass.tests.test_ci_shards three-lane test end with no shard record?

Run 49452548387, hass shard 5: FileNotFoundError on record-sibling/0.json. The test reads the record before it looks
at the run's exit code, so the log holds no cause. This probe repeats the test's own steps (its setUp, the third
module, the third commit, ci_shards run --workers 3) and keeps what the test throws away: exit code and both streams.

Usage: python3 -u .github/trial_three_lane_probe.py [N=120]   (from the repo root)
Ways, each N times with one busy process per core and N times idle:
  as on main      the fixture as the test builds it
  no maintenance  the same, with Git's automatic maintenance switched off through the environment
  two lanes       the older two-lane scenario as on main (is it exposed too?)
Counts runs with no record, prints the first three failures of each way. Everything lives in temporary directories.
"""
import collections
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.getcwd())
from hass.tests import test_ci_shards as t  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 120
OFF = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "maintenance.auto", "GIT_CONFIG_VALUE_0": "false",
       "GIT_CONFIG_KEY_1": "gc.auto", "GIT_CONFIG_VALUE_1": "0"}


def one(lanes, off):
    """One fixture and one run. Returns (kind, detail): kind is 'ok' or a short failure class."""
    saved = {k: os.environ.get(k) for k in OFF}
    if off:
        os.environ.update(OFF)
    case = t.ParallelRunTest("test_three_lanes_each_get_their_own_checkout_and_temporary_root")
    case.setUp()
    try:
        if lanes == 3:
            case.names.append("test_c")
            (case.root / "hass" / "tests" / "test_c.py").write_text(t.PARALLEL_MODULE, encoding="utf-8")
            for args in (("add", "-A"), ("commit", "-q", "-m", "third module")):
                subprocess.run(["git", "-C", str(case.root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                *args], check=True, capture_output=True)
        lock_before = (case.root / ".git" / "objects" / "maintenance.lock").exists()
        rec = case.root.parent / "record-probe"
        began = time.monotonic()
        try:
            run = subprocess.run([sys.executable, "-B", str(case.root / "hass" / "tests" / "ci_shards.py"), "run",
                                  "--shard", "0", "--workers", str(lanes), "--record-dir", str(rec)],
                                 cwd=case.root, capture_output=True, text=True, timeout=60,
                                 env={**os.environ, "CI20_TEST_ROOT": str(case.shared), "CI20_SCENARIO": "sibling",
                                      "HASS_PLAN": __import__("json").dumps({"tier": "full", "shards": [case.names]})})
        except subprocess.TimeoutExpired as error:
            return "timeout", f"lock_before={lock_before} {str(error.stderr)[-600:]}"
        took = time.monotonic() - began
        detail = (f"exit {run.returncode} in {took:.1f}s lock_before={lock_before} "
                  f"record={(rec / '0.json').exists()} markers={sorted(p.name for p in case.shared.iterdir())}\n"
                  f"stderr tail:\n{run.stderr[-1800:]}\nstdout tail:\n{run.stdout[-700:]}")
        if not (rec / "0.json").exists():
            return "no record", detail
        if run.returncode:
            return "record, exit %d" % run.returncode, detail
        listed = subprocess.run(["git", "-C", str(case.root), "worktree", "list"], capture_output=True, text=True).stdout
        status = subprocess.run(["git", "-C", str(case.root), "status", "--porcelain"], capture_output=True, text=True).stdout
        if len(listed.splitlines()) != 1 or status:
            return "left behind", f"worktrees:\n{listed}status:\n{status}"
        return "ok", f"{took:.1f}"
    finally:
        case.doCleanups()
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


print(subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip(), "| cores", os.cpu_count(),
      "| python", sys.version.split()[0], flush=True)
for load in (os.cpu_count() or 2, 0):
    busy = [subprocess.Popen(["sh", "-c", "while :; do :; done"]) for _ in range(load)]
    try:
        for label, lanes, off in (("as on main", 3, False), ("no maintenance", 3, True), ("two lanes", 2, False)):
            kinds, shown, seconds = collections.Counter(), 0, []
            for _ in range(N):
                kind, detail = one(lanes, off)
                kinds[kind] += 1
                if kind == "ok":
                    seconds.append(float(detail))
                elif shown < 3:
                    shown += 1
                    print(f"--- {label}, load {load}: {kind}\n{detail}\n---", flush=True)
            seconds.sort()
            print(f"TRIAL-THREE-LANE load {load} busy processes, {label}: {N} runs, {dict(sorted(kinds.items()))}, "
                  f"ok run seconds median {seconds[len(seconds) // 2] if seconds else 'n/a'} "
                  f"max {seconds[-1] if seconds else 'n/a'}", flush=True)
    finally:
        for proc in busy:
            proc.kill()
