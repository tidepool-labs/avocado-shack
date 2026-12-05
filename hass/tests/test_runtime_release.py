"""AVB-04 transaction tests: real temporary Git runtime, fake service boundary.

No live services, host configuration, credentials or records are opened.
"""
import contextlib
from collections.abc import Callable
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from hass import runtime_release as release

CHILDREN: list[subprocess.Popen] = []  # fixture "service" processes, reaped per test
REAL_BOOT = release.boot_id()


def reap_children():
    while CHILDREN:
        child = CHILDREN.pop()
        child.kill()
        child.wait()


class FixtureRelease(release.Release):
    """Keep actual Git/file operations; simulate ONLY external service/test tools."""
    def __init__(self, args, failures=()):
        super().__init__(args)
        self.failures = list(failures)
        self.calls = []
        self.active = True
        self.restarts = "0"
        self.health_state = "inactive"
        self.pending_hook: Callable[[str], None] | None = None
        self.pending_output = ("outbox_unsent 0\nrelay_unacked 0\ncard_receipt_pending 0\n"
                               "inbound_pending 0\nPASS install_pending_work")
        self.pending_commands = []
        self.use_store_checker = False
        self.checkouts = []
        # Backup unit model: runs are (invocation, exec start us, exec exit us, job id) on
        # the real monotonic clock; the journal is rendered from them.
        self.backup_idle = "inactive"
        self.backup_prior = "9" * 32
        self.backup_invocation = "b" * 32
        self.backup_runs = [(self.backup_prior, 1, 2, 7)]  # an earlier run, before this one asked
        self.backup_extra = 0  # further complete runs inside this run's start call
        self.journal_lag = 0  # reads before the done record is visible
        self.journal_extra: list[dict] = []
        # Service model: a REAL child process forked at "start" is each unit's main PID,
        # so the kernel start time is real. launch_pid overrides it (e.g. a pre-pin fork).
        self.main_pid = 0
        self.launch_pid: int | None = None
        self.exec_pid: str | None = None
        self.unit_invocation = "a" * 32
        self.launch_reads = 0
        self.launch_hook: Callable[[int], None] | None = None

    def fork(self):
        child = subprocess.Popen(["sleep", "600"], stdin=subprocess.DEVNULL)
        CHILDREN.append(child)
        return child.pid

    def backup_run(self, invocation):
        start = release.monotonic_us()
        while release.monotonic_us() < start + 3:
            pass
        self.backup_runs.append((invocation, start + 1, start + 2, 40 + len(self.backup_runs)))

    def journal(self):
        boot = REAL_BOOT.replace("-", "")
        lines = []
        for n, (inv, start, end, job) in enumerate(self.backup_runs):
            base = {"_BOOT_ID": boot, "USER_UNIT": release.BACKUP, "JOB_TYPE": "start", "JOB_ID": str(job),
                    "USER_INVOCATION_ID": inv}
            lines.append(dict(base, __MONOTONIC_TIMESTAMP=str(start)))
            lines.append({"_BOOT_ID": boot, "_SYSTEMD_INVOCATION_ID": inv, "__MONOTONIC_TIMESTAMP": str(end)})
            if n < len(self.backup_runs) - 1 or self.journal_lag <= 0:
                lines.append(dict(base, JOB_RESULT="done", __MONOTONIC_TIMESTAMP=str(end + 1)))
        self.journal_lag -= 1
        return "\n".join(json.dumps(line) for line in lines + self.journal_extra)

    def command(self, label, argv, cwd=None, timeout=60, codes=(0,), *, strip=True):
        self.calls.append(label)
        if self.pending_hook:
            self.pending_hook(label)
        if self.failures and label == self.failures[0]:
            self.failures.pop(0)
            if label == "stop":
                self.active = False  # partial stop still requires rollback
            raise release.Refused(label)
        if str(argv[0]) == "git":
            if argv[3:5] == ["checkout", "--detach"]:
                self.checkouts.append(argv[-1])
            return super().command(label, argv, cwd=cwd, timeout=timeout, codes=codes, strip=strip)
        if label == "stop":
            self.active = False
        elif label == "start":
            self.active = True
            pin = self.witness.get("pinned_boottime_ns")
            if self.write_attempted and pin is not None:  # a real start forks well after the pin
                while time.clock_gettime_ns(time.CLOCK_BOOTTIME) < pin + 2 * release.TICK_NS:
                    pass
            self.main_pid = self.fork()
        elif label == "unit-state":
            return "active" if self.active else "inactive"
        elif label == "restart-count":
            return self.restarts
        elif label == "health-idle":
            return self.health_state
        elif label in ("backup-timer",):
            return "active"
        elif label == "backup-before":
            return f"ActiveState={self.backup_idle}\nInvocationID={self.backup_prior}"
        elif label == "backup":
            self.backup_run(self.backup_invocation)
            for n in range(self.backup_extra):
                self.backup_run(f"{n + 1:x}" * 32)
        elif label == "backup-result":
            inv, start, end, _ = self.backup_runs[-1]
            return (f"Result=success\nActiveState=inactive\nExecMainStatus=0\nInvocationID={inv}\n"
                    f"ExecMainStartTimestampMonotonic={start}\nExecMainExitTimestampMonotonic={end}")
        elif label == "backup-journal":
            return self.journal()
        elif label == "unit-launch":
            self.launch_reads += 1
            if self.launch_hook:
                self.launch_hook(self.launch_reads)
            pid = self.launch_pid if self.launch_pid is not None else self.main_pid
            return (f"ActiveState={'active' if self.active else 'inactive'}\nInvocationID={self.unit_invocation}\n"
                    f"MainPID={pid}\nExecMainPID={self.exec_pid if self.exec_pid is not None else pid}\n"
                    f"NRestarts={self.restarts}")
        elif label == "selftest":
            return "HASS-SELFTEST fixture pass=10 warn=0 fail=0 skip=1"
        elif label == "inbox":
            return '{"pending": 0}'
        elif label == "pending-work":
            if self.active or self.health_state != "inactive":
                raise AssertionError("pending work read before quiescence")
            self.pending_commands.append(argv)
            if self.use_store_checker:
                return super().command(label, argv, cwd=cwd, timeout=timeout, codes=codes, strip=strip)
            return self.pending_output.strip() if strip else self.pending_output
        elif label == "host-check":
            if json.loads(release.private_read(self.a.host))["runtimeCommit"] != self.git("rev-parse", "HEAD"):
                raise release.Refused("host-check")
        return ""


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="release-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.rt = self.root / "runtime"
        self.rt.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.rt / "version.txt").write_text("old\n")
        self.git("add", "version.txt")
        self.git("commit", "-q", "-s", "-m", "old")
        self.old = self.git("rev-parse", "HEAD")
        (self.rt / "version.txt").write_text("new\n")
        self.git("commit", "-q", "-s", "-a", "-m", "new")
        self.new = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.new)
        self.git("checkout", "-q", "--detach", self.old)
        self.host = self.root / "host.json"
        self.state = self.root / "state" / "state"
        self.state.mkdir(parents=True)
        for path in (self.state / "inbox.sqlite3", self.state / "conversation.sqlite3", self.root / "relay.sqlite3"):
            release.private_write(path, b"fixture store")
        self.before = (json.dumps({"runtimeCommit": self.old, "approvals": "hold", "secretFile": "NEVER-OPEN",
                                   "state": str(self.state), "interpreter": {"model": "fixture"}}) + "\n").encode()
        release.private_write(self.host, self.before)
        self.args = release.arguments(["--runtime", str(self.rt), "--host", str(self.host),
            "--state-root", str(self.root / "state"), "--receipts", str(self.root / "receipts"),
            "--python", sys.executable, "--target", self.new, "--expected-old", self.old, "--apply", "--attended"])
        self.out = io.StringIO()
        self.addCleanup(patch.stopall)
        self.addCleanup(reap_children)
        patch("sys.stdin.isatty", return_value=True).start()
        patch("hass.runtime_release.time.sleep").start()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.rt), *args], stderr=subprocess.DEVNULL, text=True).strip()

    def run_release(self, failures=()):
        obj = FixtureRelease(self.args, failures)
        with contextlib.redirect_stdout(self.out):
            code = obj.run()
        return obj, code

    def receipt(self, obj):
        return json.loads(release.private_read(obj.run_dir / "receipt.json"))

    def phase(self, obj):
        return self.receipt(obj)["phase"]

    def assert_old(self):
        self.assertEqual(self.git("rev-parse", "HEAD"), self.old)
        self.assertEqual(release.private_read(self.host), self.before)
        self.assertEqual((self.rt / "version.txt").read_text(), "old\n")

    def test_success_real_git_and_pin_only(self):
        obj, code = self.run_release()
        self.assertEqual(code, 0)
        self.assertEqual(self.phase(obj), "released")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.new)
        expected = json.loads(self.before)
        expected["runtimeCommit"] = self.new
        self.assertEqual(json.loads(release.private_read(self.host)), expected)
        self.assertEqual(release.private_read(obj.run_dir / "host.before"), self.before)
        self.assertTrue(obj.active)
        self.assertFalse(obj.stage.exists())
        self.assertLess(obj.calls.index("tests"), obj.calls.index("stop"))
        self.assertLess(obj.calls.index("backup-result"), obj.calls.index("stop"))
        # Clean release must use the actual host/store roles, not a copied relay
        # beside the editor state. Fixture command rejects any active reader.
        command, = obj.pending_commands
        self.assertEqual(Path(command[2]).name, "install_pending_work.py")
        self.assertEqual(command[3:], ["--complete", "--inbox", self.state / "inbox.sqlite3",
                         "--conversation", self.state / "conversation.sqlite3",
                         "--relay", self.host.parent / "relay.sqlite3"])
        self.assertLess(obj.calls.index("health-idle"), obj.calls.index("pending-work"))
        self.assertEqual(obj.checkouts, [self.new])
        self.assertEqual((obj.run_dir / "host.before").stat().st_mode & 0o777, 0o600)
        self.assertNotIn("NEVER-OPEN", self.out.getvalue())
        self.assertNotIn("NEVER-OPEN", (obj.run_dir / "receipt.json").read_text())

    def test_receipt_witness_orders_pin_before_launch_on_one_clock(self):
        obj, code = self.run_release()
        self.assertEqual(code, 0)
        witness = json.loads(release.private_read(obj.run_dir / "receipt.json"))["witness"]
        self.assertEqual((witness["backup_invocation"], witness["backup_job"]), ("b" * 32, 41))
        self.assertEqual(witness["boot_id"], release.boot_id())
        for unit in release.UNITS[:2]:
            self.assertEqual(witness["units"][unit]["invocation"], "a" * 32)
            self.assertGreater(witness["units"][unit]["launch_boottime_min_ns"], witness["pinned_boottime_ns"])
        self.assertLess(obj.calls.index("backup-journal"), obj.calls.index("stop"))

    def rolls_back(self, obj, *, wall=None):
        with contextlib.ExitStack() as stack:
            if wall is not None:
                stack.enter_context(patch("hass.runtime_release.time.time", return_value=wall))
            stack.enter_context(contextlib.redirect_stdout(self.out))
            self.assertEqual(obj.run(), 1)
        self.assertEqual(self.phase(obj), "rolled-back")
        self.assert_old()

    def test_pre_pin_fork_rolls_back_whatever_systemd_or_wall_clock_say(self):
        # A REAL process forked before the pin (e.g. a start that raced the switch) is
        # the unit's main PID; the fixture reports nothing else that could order it.
        # The kernel's own fork time decides, even with the wall clock far ahead.
        obj = FixtureRelease(self.args)
        def hook(label):
            if label == "stop" and obj.launch_pid is None:
                obj.launch_pid = obj.fork()
        obj.pending_hook = hook
        self.rolls_back(obj, wall=4e9)
        self.assertIn("unit-launch", obj.calls)
        # The test process itself is the oldest possible fork.
        obj = FixtureRelease(self.args)
        obj.launch_pid = os.getpid()
        self.rolls_back(obj)

    def test_unstable_or_unproven_main_process_rolls_back(self):
        def swap_pid(obj):
            def hook(reads):
                if reads == 2:
                    obj.launch_pid = obj.fork()  # main PID changed between the two snapshots
            return hook
        for case in ("boot", "invocation", "zero-invocation", "pid-zero", "exec-pid", "gone", "swap"):
            with self.subTest(case=case):
                obj = FixtureRelease(self.args)
                with contextlib.ExitStack() as stack:
                    if case == "boot":
                        boots = iter([REAL_BOOT, REAL_BOOT])
                        stack.enter_context(patch("hass.runtime_release.boot_id",
                                                  side_effect=lambda: next(boots, "other-boot")))
                    elif case == "invocation":
                        obj.unit_invocation = "n/a"
                    elif case == "zero-invocation":
                        obj.unit_invocation = "0" * 32
                    elif case == "pid-zero":
                        obj.launch_pid = 0
                    elif case == "exec-pid":
                        obj.exec_pid = "1"
                    elif case == "gone":
                        child = subprocess.Popen(["true"])
                        child.wait()
                        obj.launch_pid = child.pid  # exited: no kernel start time to read
                    else:
                        obj.launch_hook = swap_pid(obj)
                    self.rolls_back(obj)
                self.assertEqual("unit-launch" in obj.calls, case != "boot")

    def test_backup_not_proven_this_runs_refuses_before_stop(self):
        def later_run(obj):
            def hook(label):
                if label == "backup-result":
                    obj.backup_run("c" * 32)  # timer/manual run after this run's start returned
            return hook
        cases = {"null-id": dict(backup_invocation="0" * 32), "bad-id": dict(backup_invocation="B" * 32),
                 "same-as-before": dict(backup_invocation="9" * 32), "busy": dict(backup_idle="activating"),
                 "second-run-inside": dict(backup_extra=1), "journal-never": dict(journal_lag=99),
                 "journal-other-run": dict(journal_extra=[{"_BOOT_ID": release.boot_id().replace("-", ""),
                                                           "_SYSTEMD_INVOCATION_ID": "d" * 32,
                                                           "__MONOTONIC_TIMESTAMP": str(2 ** 62)}]),
                 "swapped-after-result": "hook"}
        for case, settings in cases.items():
            with self.subTest(case=case):
                obj = FixtureRelease(self.args)
                if settings == "hook":
                    obj.pending_hook = later_run(obj)
                else:
                    for key, value in settings.items():
                        setattr(obj, key, value)
                with contextlib.redirect_stdout(self.out):
                    self.assertEqual(obj.run(), 1)
                self.assertNotIn("stop", obj.calls)
                self.assertNotIn("backup_invocation", obj.witness)
                self.assert_old()

    def test_backup_journal_lag_is_waited_for(self):
        obj = FixtureRelease(self.args)
        obj.journal_lag = 3
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(obj.run(), 0)
        self.assertEqual(obj.calls.count("backup-journal"), 4)
        self.assertEqual(obj.witness["backup_invocation"], "b" * 32)

    def test_backup_job_joined_by_another_requester_is_recorded_as_shared(self):
        # A timer/manual start queued after the idle read but before this run's request
        # reaches systemd: systemd merges both into ONE start job and ONE run inside this
        # run's window. That is still the fresh backup this run waited for, so it releases,
        # but the receipt must not claim sole ownership.
        obj = FixtureRelease(self.args)
        joined = []
        def timer_queues_first(label):
            if label == "backup":
                joined.append("timer")  # merged: no second job, no second run
        obj.pending_hook = timer_queues_first
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(obj.run(), 0)
        self.assertEqual(joined, ["timer"])
        witness = json.loads(release.private_read(obj.run_dir / "receipt.json"))["witness"]
        self.assertEqual((witness["backup_invocation"], witness["backup_job"]), ("b" * 32, 41))
        self.assertEqual(witness["backup_scope"], "requested-and-waited; start job may be shared")
        self.assertNotIn("owner", json.dumps(witness))
        # A run that starts its OWN job after this run's start returned still refuses
        # before any stop: see "swapped-after-result" in the test above.

    def test_default_plan_opens_no_private_files_or_services(self):
        self.args.apply = False
        self.host.unlink()
        obj, code = self.run_release()
        self.assertEqual(code, 0)
        self.assertTrue(all(c in ("git", "detached") for c in obj.calls))
        self.assertFalse(self.args.receipts.exists())
        self.assertIn("plan-only", self.out.getvalue())

    def test_non_tty_refuses_before_any_service(self):
        with patch("sys.stdin.isatty", return_value=False):
            with self.assertRaisesRegex(release.Refused, "attended"):
                self.run_release()
        self.assert_old()
        self.assertFalse(self.args.receipts.exists())

    def test_missing_attended_refuses(self):
        self.args.attended = False
        with self.assertRaisesRegex(release.Refused, "attended"):
            self.run_release()
        self.assert_old()

    def test_unattended_releases_without_a_terminal(self):
        """G 2026-12-05: unattended installs with automatic rollback; the same gates run, only the TTY is not needed."""
        self.args.attended, self.args.unattended = False, True
        with patch("sys.stdin.isatty", return_value=False):
            obj, code = self.run_release()
        self.assertEqual((code, self.phase(obj), self.receipt(obj)["mode"]), (0, "released", "unattended"))
        self.assertEqual(self.git("rev-parse", "HEAD"), self.new)
        self.assertLess(obj.calls.index("tests"), obj.calls.index("stop"))
        self.assertLess(obj.calls.index("backup-result"), obj.calls.index("stop"))

    def test_unattended_failed_target_check_rolls_back_and_records_why(self):
        self.args.attended, self.args.unattended = False, True
        obj, seen = FixtureRelease(self.args), []
        def hook(label):
            if label == "selftest":
                seen.append(label)
                if len(seen) == 2: raise release.Refused("selftest")
        obj.pending_hook = hook
        with patch("sys.stdin.isatty", return_value=False), contextlib.redirect_stdout(self.out):
            self.assertEqual(obj.run(), 1)
        receipt = self.receipt(obj)
        self.assertEqual((receipt["phase"], receipt["mode"], receipt["failed_step"], receipt["refusal_reason"]),
                         ("rolled-back", "unattended", "target-selftest", "selftest"))
        self.assert_old()

    def test_attended_and_unattended_together_are_a_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            release.arguments(["--target", "a" * 40, "--expected-old", "b" * 40, "--apply", "--attended", "--unattended"])

    def test_pre_stop_failures_never_switch_or_stop(self):
        for label in ("selftest", "host-check", "inbox", "acceptance", "tests", "backup-before", "backup",
                      "backup-result", "backup-journal"):
            with self.subTest(label=label):
                obj, code = self.run_release([label])
                self.assertEqual(code, 1)
                self.assertNotIn("stop", obj.calls)
                self.assert_old()

    def test_refused_staging_keeps_private_diagnostics_without_switching(self):
        obj, code = self.run_release(["tests"])
        self.assertEqual(code, 1)
        receipt = self.receipt(obj)
        self.assertEqual(receipt["phase"], "refused")
        self.assertEqual(receipt["refusal_reason"], "tests")
        self.assertEqual(receipt["failed_step"], "staging-tests")
        assert obj.run_dir and obj.pending and obj.stage
        log = json.loads(release.private_read(obj.run_dir / "run.log"))
        self.assertEqual(log, {key: receipt[key] for key in ("failed_step", "refusal_reason")})
        self.assertNotIn("backup", obj.calls)
        self.assertNotIn("stop", obj.calls)
        self.assertFalse(obj.pending.exists())
        self.assertFalse(obj.stage.exists())
        self.assert_old()

    def test_refusal_before_reading_host_still_records_phase(self):
        obj = FixtureRelease(self.args)
        with patch.object(release, "private_read", side_effect=release.Refused("private-file")), \
                patch.object(release, "optional_private_read", return_value=None), contextlib.redirect_stdout(self.out):
            self.assertEqual(obj.run(), 1)
        receipt = self.receipt(obj)
        self.assertEqual(receipt["phase"], "refused")
        self.assertEqual(receipt["refusal_reason"], "private-file")
        self.assertEqual(receipt["failed_step"], "host-preimage")
        self.assertIsNone(receipt["host_before_sha256"])
        assert obj.pending
        self.assertFalse(obj.pending.exists())
        self.assert_old()

    def test_partial_stop_failure_rolls_back(self):
        obj, code = self.run_release(["stop"])
        self.assertEqual(code, 1)
        self.assertEqual(self.phase(obj), "rolled-back")
        self.assert_old()
        self.assertTrue(obj.active)
        self.assertEqual(obj.checkouts, [])

    def test_late_pending_refuses_without_writes_and_recovers_original_services(self):
        # The active inbox baseline is empty. A late relay/outbox refusal must
        # not switch, or rewrite already-correct host bytes as "rollback".
        for scenario in ("checker-exit", "partial", "decorated-pass", "missing-counter", "repeated-counter", "pending-receipt"):
            with self.subTest(scenario=scenario):
                obj = FixtureRelease(self.args, ["pending-work"] if scenario == "checker-exit" else [])
                if scenario == "partial":
                    obj.pending_output = obj.pending_output.replace("PASS", "PARTIAL PASS")
                elif scenario == "decorated-pass":
                    obj.pending_output += " \n"
                elif scenario == "missing-counter":
                    obj.pending_output = obj.pending_output.replace("relay_unacked 0\n", "")
                elif scenario == "repeated-counter":
                    obj.pending_output = obj.pending_output.replace("relay_unacked 0", "outbox_unsent 0")
                elif scenario == "pending-receipt":
                    obj.pending_output = obj.pending_output.replace("card_receipt_pending 0", "card_receipt_pending 1")
                write = release.private_write
                def deny_host_replacement(path, data):
                    if path == self.host:
                        self.fail("a refusal attempted to replace the host file")
                    write(path, data)
                identity = self.host.stat().st_ino
                with patch.object(release, "private_write", side_effect=deny_host_replacement) as writes, \
                        contextlib.redirect_stdout(self.out):
                    self.assertEqual(obj.run(), 1)
                self.assertNotIn(self.host, [call.args[0] for call in writes.call_args_list])
                self.assertEqual(obj.checkouts, [])
                self.assertEqual(self.phase(obj), "rolled-back")
                self.assertEqual(self.host.stat().st_ino, identity)
                self.assert_old()
                self.assertTrue(obj.active)
                assert obj.pending is not None
                self.assertFalse(obj.pending.exists())

    def test_inbox_baseline_cannot_use_a_different_state_root(self):
        self.args.state_root = self.root / "stale"
        obj, code = self.run_release()
        self.assertEqual(code, 1)
        self.assertNotIn("inbox", obj.calls)
        self.assertNotIn("stop", obj.calls)
        self.assert_old()

    def test_wrong_or_aliased_store_refuses_before_checker_open(self):
        # A clean stale relay with the same basename is not the effective one.
        relay = self.host.parent / "relay.sqlite3"
        relay.rename(self.state / relay.name)
        obj, code = self.run_release()
        self.assertEqual((code, obj.pending_commands, obj.checkouts), (1, [], []))
        self.assertTrue(obj.active)
        os.link(self.state / "inbox.sqlite3", relay)
        obj, code = self.run_release()
        self.assertEqual((code, obj.pending_commands, obj.checkouts), (1, [], []))
        self.assert_old()
        self.assertTrue(obj.active)

    def test_prewrite_recovery_that_cannot_restart_retains_marker(self):
        obj, code = self.run_release(["pending-work", "start"])
        self.assertEqual(code, 2)
        self.assertEqual(self.phase(obj), "rollback-failed")
        self.assertEqual(obj.checkouts, [])
        self.assertFalse(obj.active)
        assert obj.pending is not None
        self.assertTrue(obj.pending.exists())
        self.assert_old()

    def test_drift_during_stopped_checker_is_not_overwritten_or_restarted(self):
        obj = FixtureRelease(self.args)
        drift = self.before.replace(b'"hold"', b'"private"')
        def hook(label):
            if label == "pending-work":
                release.private_write(self.host, drift)
        obj.pending_hook = hook
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(obj.run(), 2)
        self.assertEqual(obj.checkouts, [])
        self.assertEqual(release.private_read(self.host), drift)
        self.assertNotIn("start", obj.calls)
        self.assertFalse(obj.active)
        self.assertEqual(self.phase(obj), "rollback-failed")

    def check_new_work_survives_failed_release(self, store, table):
        # Use the real checker on three disposable stores. They are idle at the
        # forward switch. Only the new version ever sees this bit of work.
        paths = {"inbox": self.state / "inbox.sqlite3", "relay": self.host.parent / "relay.sqlite3",
                 "conversation": self.state / "conversation.sqlite3"}
        schemas = {"inbox": "CREATE TABLE inbound (state TEXT)", "conversation": "CREATE TABLE outbox (sent_at TEXT)",
                   "relay": "CREATE TABLE relay (acked_at TEXT); CREATE TABLE card_receipt (state TEXT)"}
        for role, path in paths.items():
            path.write_bytes(b"")  # replace setUp's non-SQLite placeholder
            with contextlib.closing(sqlite3.connect(path)) as db:
                db.executescript(schemas[role])
        obj = FixtureRelease(self.args)
        obj.use_store_checker = True
        def hook(label):
            if label == "selftest" and obj.write_attempted and not obj.rollback_mode:
                self.assertTrue(obj.active)
                with contextlib.closing(sqlite3.connect(paths[store])) as db, db:
                    db.execute(f"INSERT INTO {table} VALUES ('pending')")
                raise release.Refused("selftest")
        obj.pending_hook = hook
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(obj.run(), 2)
        self.assertEqual(self.phase(obj), "rollback-failed")
        assert obj.pending is not None
        self.assertTrue(obj.pending.exists())
        self.assertEqual(len(obj.pending_commands), 2)
        self.assertEqual(obj.checkouts, [self.new])
        self.assertEqual(self.git("rev-parse", "HEAD"), self.new)
        self.assertEqual(json.loads(release.private_read(self.host))["runtimeCommit"], self.new)
        self.assertFalse(obj.active)
        self.assertEqual(obj.calls.count("start"), 1)
        with contextlib.closing(sqlite3.connect(paths[store])) as db:
            self.assertEqual(db.execute(f"SELECT state FROM {table}").fetchall(), [("pending",)])

    def test_new_card_receipt_blocks_automatic_downgrade(self):
        self.check_new_work_survives_failed_release("relay", "card_receipt")

    def test_new_inbound_reply_blocks_automatic_downgrade(self):
        self.check_new_work_survives_failed_release("inbox", "inbound")

    def test_start_failure_restores_bytes_head_and_services(self):
        obj, code = self.run_release(["start"])
        self.assertEqual(code, 1)
        self.assertEqual(self.phase(obj), "rolled-back")
        self.assertEqual(obj.checkouts, [self.new, self.old])
        self.assert_old()
        self.assertTrue(obj.active)

    def failed_selftest_with_disconnected_output(self, *, pending):
        obj = FixtureRelease(self.args)
        disconnected = False

        class ReleaseOutput(io.StringIO):
            def write(self, data):
                if disconnected:
                    raise BrokenPipeError("fixture: output consumer disconnected")
                return super().write(data)

        def hook(label):
            nonlocal disconnected
            if label == "selftest" and obj.write_attempted and not obj.rollback_mode:
                self.assertTrue(obj.active)
                disconnected = True
                if pending:
                    obj.pending_output = obj.pending_output.replace("card_receipt_pending 0", "card_receipt_pending 1")
                raise release.Refused("selftest")

        obj.pending_hook = hook
        with contextlib.redirect_stdout(ReleaseOutput()):
            code = obj.run()
        self.assertTrue(disconnected)
        self.assertEqual(len(obj.pending_commands), 2)
        return obj, code

    def test_disconnected_output_does_not_prevent_rollback(self):
        obj, code = self.failed_selftest_with_disconnected_output(pending=False)
        self.assertEqual((code, self.phase(obj)), (1, "rolled-back"))
        self.assertEqual(self.receipt(obj)["refusal_reason"], "selftest")
        self.assert_old()
        self.assertTrue(obj.active)
        assert obj.pending is not None
        self.assertFalse(obj.pending.exists())

    def test_disconnected_output_cannot_skip_pending_work_stop(self):
        obj, code = self.failed_selftest_with_disconnected_output(pending=True)
        self.assertEqual((code, self.phase(obj)), (2, "rollback-failed"))
        self.assertEqual(self.receipt(obj)["refusal_reason"], "selftest")
        self.assertIn("emergency-stop", obj.calls)
        self.assertFalse(obj.active)
        assert obj.pending is not None
        self.assertTrue(obj.pending.exists())
        self.assertEqual(obj.checkouts, [self.new])

    def hangup_during_failed_release(self, *, pending):
        obj = FixtureRelease(self.args)
        signal = release.signal
        hup, term = signal.SIGHUP, signal.SIGTERM
        old_hup, old_term = signal.getsignal(hup), signal.getsignal(term)
        hung_up = False

        def hook(label):
            nonlocal hung_up
            if label == "selftest" and obj.write_attempted and not obj.rollback_mode:
                self.assertTrue(obj.active)
                # Do not deliver a fatal signal to the test runner on a regression.
                self.assertEqual(signal.getsignal(hup), signal.SIG_IGN)
                signal.raise_signal(hup)
                hung_up = True
                if pending:
                    obj.pending_output = obj.pending_output.replace("card_receipt_pending 0", "card_receipt_pending 1")
                raise release.Refused("selftest")

        obj.pending_hook = hook
        try:
            signal.signal(hup, signal.SIG_DFL)
            with patch.object(release, "arguments", return_value=self.args), \
                    patch.object(release, "Release", return_value=obj), contextlib.redirect_stdout(self.out):
                code = release.main([])
        finally:
            signal.signal(hup, old_hup)
            signal.signal(term, old_term)
        self.assertTrue(hung_up, "release did not survive terminal hangup")
        self.assertEqual(len(obj.pending_commands), 2)
        return obj, code

    def test_terminal_hangup_does_not_prevent_rollback(self):
        obj, code = self.hangup_during_failed_release(pending=False)
        self.assertEqual((code, self.phase(obj)), (1, "rolled-back"))
        self.assert_old()
        self.assertTrue(obj.active)
        assert obj.pending is not None
        self.assertFalse(obj.pending.exists())

    def test_terminal_hangup_does_not_skip_pending_work_stop(self):
        obj, code = self.hangup_during_failed_release(pending=True)
        self.assertEqual((code, self.phase(obj)), (2, "rollback-failed"))
        self.assertFalse(obj.active)
        assert obj.pending is not None
        self.assertTrue(obj.pending.exists())
        self.assertEqual(obj.checkouts, [self.new])

    def add_target_with_new_files(self):
        """A target that also adds files (one nested), so a partial checkout can leave untracked files."""
        self.git("checkout", "-q", "--detach", self.new)
        (self.rt / "added.txt").write_text("added\n")
        (self.rt / "pkg" / "deep").mkdir(parents=True)
        (self.rt / "pkg" / "deep" / "mod.py").write_text("x = 1\n")
        self.git("add", "added.txt", "pkg/deep/mod.py")
        self.git("commit", "-q", "-s", "-m", "newer")
        target = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", target)
        self.git("checkout", "-q", "--detach", self.old)
        self.args.target = target
        return target

    def interrupted_checkout(self, foreign=None, target=None, partial=None):
        """Checkout child killed part-way: some target bytes written, HEAD still old, index lock left."""
        target = target or self.add_target_with_new_files()
        test = self

        def default_partial():
            (test.rt / "version.txt").write_text("new\n")
            (test.rt / "pkg" / "deep").mkdir(parents=True)
            (test.rt / "pkg" / "deep" / "mod.py").write_text("x =")

        class Interrupted(FixtureRelease):
            def command(self, label, argv, cwd=None, timeout=60, codes=(0,), *, strip=True):
                if str(argv[0]) == "git" and argv[3:] == ["checkout", "--detach", target]:
                    self.checkouts.append(target)
                    (partial or default_partial)()
                    (Path(test.git("rev-parse", "--absolute-git-dir")) / "index.lock").write_bytes(b"")
                    if foreign:
                        (test.rt / foreign).write_text("operator file\n")
                    raise KeyboardInterrupt
                return super().command(label, argv, cwd=cwd, timeout=timeout, codes=codes, strip=strip)

        obj = Interrupted(self.args)
        with contextlib.redirect_stdout(self.out):
            code = obj.run()
        return obj, code, target

    def ignored_target_file(self):
        """Old ignores build/; target force-tracks build/gen.txt. Re-pins old/host to the ignoring commit."""
        (self.rt / ".gitignore").write_text("build/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-s", "-m", "ignore build")
        self.old = self.git("rev-parse", "HEAD")
        (self.rt / "build").mkdir()
        (self.rt / "build" / "gen.txt").write_text("generated\n")
        self.git("add", "-f", "build/gen.txt")
        self.git("commit", "-q", "-s", "-m", "track generated file")
        target = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", target)
        self.git("checkout", "-q", "--detach", self.old)
        self.assertFalse((self.rt / "build").exists())
        self.before = self.before.replace(json.loads(self.before)["runtimeCommit"].encode(), self.old.encode())
        release.private_write(self.host, self.before)
        self.args.expected_old, self.args.target = self.old, target
        return target

    def test_interrupted_checkout_removes_ignored_target_only_file(self):
        target = self.ignored_target_file()
        def partial():
            (self.rt / "build").mkdir()
            (self.rt / "build" / "gen.txt").write_text("gene")
        obj, code, _ = self.interrupted_checkout(target=target, partial=partial)
        self.assertEqual(code, 1)
        self.assertEqual(self.phase(obj), "rolled-back")
        self.assertEqual(obj.checkouts, [target, self.old])
        self.assert_old()
        self.assertFalse((self.rt / "build").exists())
        self.assertEqual(self.git("status", "--porcelain", "--ignored", "--untracked-files=all"), "")
        self.assertTrue(obj.active)

    def test_preexisting_ignored_file_at_target_path_refuses_before_checkout(self):
        self.ignored_target_file()
        (self.rt / "build").mkdir()
        (self.rt / "build" / "gen.txt").write_text("operator build output\n")
        obj, code = self.run_release()
        self.assertEqual(code, 1)
        self.assertEqual(obj.checkouts, [])
        self.assertEqual(self.phase(obj), "rolled-back")
        self.assertEqual((self.rt / "build" / "gen.txt").read_text(), "operator build output\n")
        self.assert_old()
        self.assertTrue(obj.active)

    def test_preexisting_index_lock_refuses_before_checkout_and_is_kept(self):
        lock = Path(self.git("rev-parse", "--absolute-git-dir")) / "index.lock"
        obj = FixtureRelease(self.args)
        def hook(label):
            if label == "pending-work":
                obj.pending_hook = None
                lock.write_bytes(b"")  # another Git process appears while services are stopped
        obj.pending_hook = hook
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(obj.run(), 1)
        self.assertEqual(obj.checkouts, [])
        self.assertTrue(lock.exists())
        self.assertEqual(self.phase(obj), "rolled-back")
        self.assert_old()

    def test_interrupted_checkout_recovers_old_head_and_files(self):
        obj, code, target = self.interrupted_checkout()
        self.assertEqual(code, 1)
        self.assertEqual(self.phase(obj), "rolled-back")
        self.assertEqual(obj.checkouts, [target, self.old])
        self.assert_old()
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")
        self.assertFalse((self.rt / "added.txt").exists())
        self.assertFalse((self.rt / "pkg").exists())
        self.assertFalse((Path(self.git("rev-parse", "--absolute-git-dir")) / "index.lock").exists())
        self.assertTrue(obj.active)
        assert obj.pending is not None
        self.assertFalse(obj.pending.exists())

    def test_interrupted_checkout_with_foreign_change_is_left_stopped(self):
        obj, code, _ = self.interrupted_checkout(foreign="operator-notes.txt")
        self.assertEqual(code, 2)
        self.assertEqual(self.phase(obj), "rollback-failed")
        self.assertEqual((self.rt / "operator-notes.txt").read_text(), "operator file\n")
        # Refused before any recovery checkout: partial bytes stay for the operator.
        self.assertEqual((self.rt / "version.txt").read_text(), "new\n")
        self.assertEqual(release.private_read(self.host), self.before)
        self.assertFalse(obj.active)
        assert obj.pending is not None
        self.assertTrue(obj.pending.exists())

    def test_completed_checkout_with_owned_edit_still_recovers(self):
        target = self.add_target_with_new_files()
        obj = FixtureRelease(self.args)
        def hook(label):
            if label == "start":
                obj.pending_hook = None
                (self.rt / "pkg" / "deep" / "mod.py").write_text("half-written\n")
                raise release.Refused("start")
        obj.pending_hook = hook
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(obj.run(), 1)
        self.assertEqual(obj.checkouts, [target, self.old])
        self.assertEqual(self.phase(obj), "rolled-back")
        self.assert_old()
        self.assertFalse((self.rt / "pkg").exists())
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")

    def test_post_switch_validation_failure_restores(self):
        for failure in ("selftest", "host-check"):
            with self.subTest(failure=failure):
                obj = FixtureRelease(self.args)
                seen = 0
                def hook(label):
                    nonlocal seen
                    if label == failure:
                        seen += 1
                        if seen == 2:
                            raise release.Refused(failure)
                obj.pending_hook = hook
                with contextlib.redirect_stdout(self.out):
                    self.assertEqual(obj.run(), 1)
                self.assertEqual(self.phase(obj), "rolled-back")
                self.assertEqual(self.receipt(obj)["failed_step"], f"target-{failure}")
                self.assert_old()

    def test_interrupt_during_start_rolls_back(self):
        obj = FixtureRelease(self.args)
        def hook(label):
            if label == "start":
                obj.pending_hook = None
                raise KeyboardInterrupt
        obj.pending_hook = hook
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(obj.run(), 1)
        self.assertEqual(self.phase(obj), "rolled-back")
        self.assert_old()

    def test_post_switch_exception_text_is_not_a_refusal_reason(self):
        for error in (RuntimeError("fixture private child output"), release.Refused("fixture-private-value")):
            with self.subTest(error=type(error).__name__):
                obj = FixtureRelease(self.args)
                console = io.StringIO()

                def hook(label):
                    if label == "selftest" and obj.write_attempted and not obj.rollback_mode:
                        raise error

                obj.pending_hook = hook
                with contextlib.redirect_stdout(console), contextlib.redirect_stderr(console):
                    self.assertEqual(obj.run(), 1)
                self.assertEqual(self.phase(obj), "rolled-back")
                self.assertEqual(self.receipt(obj)["refusal_reason"], "interrupted-or-error")
                self.assertIn("RELEASE refused interrupted-or-error\n", console.getvalue())
                self.assertNotIn(str(error), console.getvalue())
                assert obj.run_dir is not None
                self.assertNotIn(str(error), (obj.run_dir / "receipt.json").read_text())
                self.assertNotIn(str(error), (obj.run_dir / "run.log").read_text())
                self.assert_old()

    def test_rollback_failure_is_not_success(self):
        obj, code = self.run_release(["start", "stop"])
        self.assertEqual(code, 2)
        self.assertEqual(self.phase(obj), "rollback-failed")
        self.assertEqual(self.receipt(obj)["refusal_reason"], "start")
        self.assertEqual(self.receipt(obj)["failed_step"], "target-start")
        self.assertFalse(obj.active)
        self.args.expected_old, self.args.target = self.new, self.old
        with self.assertRaisesRegex(release.Refused, "unfinished-release"):
            self.run_release()

    def test_host_edit_is_not_overwritten(self):
        obj = FixtureRelease(self.args)
        changed = self.before.replace(b'"hold"', b'"private"')
        def hook(label):
            if label == "stop":
                obj.pending_hook = None
                release.private_write(self.host, changed)
        obj.pending_hook = hook
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(obj.run(), 2)
        self.assertEqual(release.private_read(self.host), changed)
        self.assertFalse(obj.active)
        self.assertEqual(self.phase(obj), "rollback-failed")

    def test_dirty_runtime_refused_without_changes(self):
        (self.rt / "untracked").write_text("keep")
        with self.assertRaisesRegex(release.Refused, "runtime-identity"):
            self.run_release()
        self.assertEqual((self.rt / "untracked").read_text(), "keep")
        self.assert_old()

    def test_wrong_expected_head_refused(self):
        self.args.expected_old = "a" * 40
        with self.assertRaisesRegex(release.Refused, "runtime-identity"):
            self.run_release()
        self.assert_old()

    def test_branch_runtime_refused(self):
        self.git("checkout", "-q", "-b", "do-not-detach")
        with self.assertRaisesRegex(release.Refused, "not-detached"):
            self.run_release()
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), "do-not-detach")

    def on_named_old(self):
        self.git("checkout", "-q", "-b", "retained-runtime")
        self.args.expected_old_ref = "refs/heads/retained-runtime"
        # Deliberately not on origin/main, like the retained deployed runtime.
        self.git("commit", "-q", "-s", "--allow-empty", "-m", "local runtime")
        self.old = self.args.expected_old = self.git("rev-parse", "HEAD")
        self.before = (json.dumps(dict(json.loads(self.before), runtimeCommit=self.old)) + "\n").encode()
        release.private_write(self.host, self.before)

    def undo_args(self, obj):
        self.args.undo_from = obj.run_dir.name
        self.args.expected_old_ref = None
        self.args.expected_old, self.args.target = self.new, self.old

    def test_named_branch_is_restored_after_failed_start(self):
        self.on_named_old()
        obj, code = self.run_release(("start",))
        self.assertEqual(code, 1)
        self.assertEqual(self.phase(obj), "rolled-back")
        self.assert_old()
        self.assertEqual(self.git("symbolic-ref", "HEAD"), self.args.expected_old_ref)
        self.assertTrue(obj.active)

    def test_undo_only_restores_the_completed_release_preimage(self):
        self.on_named_old()
        ref = self.args.expected_old_ref
        forward, code = self.run_release()
        self.assertEqual(code, 0)
        self.assertEqual(self.git("rev-parse", ref), self.old)
        self.assertNotIn("refusal_reason", self.receipt(forward))
        self.undo_args(forward)
        backward, code = self.run_release()
        self.assertEqual(code, 0)
        self.assertEqual(self.phase(backward), "released")
        self.assertNotIn("refusal_reason", self.receipt(backward))
        self.assert_old()
        self.assertEqual(self.git("symbolic-ref", "HEAD"), ref)
        self.assertTrue(backward.active)
        self.assertTrue(backward.pending_commands)

    def test_failed_undo_restores_new_pin_and_detached_checkout(self):
        self.on_named_old()
        ref = self.args.expected_old_ref
        forward, code = self.run_release()
        self.assertEqual(code, 0)
        forward_host = release.private_read(self.host)
        self.undo_args(forward)
        backward, code = self.run_release(("start",))
        self.assertEqual(code, 1)
        self.assertEqual(self.phase(backward), "rolled-back")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.new)
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("symbolic-ref", "-q", "HEAD")
        self.assertEqual(self.git("rev-parse", ref), self.old)
        self.assertEqual(release.private_read(self.host), forward_host)
        self.assertTrue(backward.active)

    def test_failed_undo_finalization_preserves_prior_undo(self):
        self.on_named_old()
        forward, code = self.run_release()
        self.assertEqual(code, 0)
        prior = release.private_read(forward.last_release)
        assert forward.pending is not None
        self.undo_args(forward)
        unlink = Path.unlink
        injected = False

        def fail_once(path, *args, **kwargs):
            nonlocal injected
            if not injected and path == forward.pending and release.private_read(forward.last_release) != prior:
                injected = True
                raise OSError("fixture: pending cleanup failed after updating the last marker")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_once):
            failed, code = self.run_release()
        self.assertTrue(injected)
        self.assertEqual(code, 1)
        self.assertEqual(self.phase(failed), "rolled-back")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.new)
        self.assertEqual(release.private_read(forward.last_release), prior)
        self.assertFalse(forward.pending.exists())
        _, code = self.run_release()
        self.assertEqual(code, 0)
        self.assert_old()

    def test_failed_first_release_finalization_restores_absent_last_marker(self):
        self.on_named_old()
        pending = self.rt / ".git" / "runtime-release.pending"
        last = self.rt / ".git" / "runtime-release.last"
        unlink = Path.unlink
        injected = False

        def fail_once(path, *args, **kwargs):
            nonlocal injected
            if not injected and path == pending and last.is_file():
                injected = True
                raise OSError("fixture: pending cleanup failed after updating the last marker")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_once):
            failed, code = self.run_release()
        self.assertTrue(injected)
        self.assertEqual(code, 1)
        self.assertEqual(self.phase(failed), "rolled-back")
        self.assert_old()
        self.assertFalse(pending.exists())
        self.assertFalse(last.exists())

    def test_undo_refuses_moved_branch_without_resetting_it(self):
        self.on_named_old()
        ref = self.args.expected_old_ref
        forward, code = self.run_release()
        self.assertEqual(code, 0)
        self.undo_args(forward)
        self.git("update-ref", ref, self.new, self.old)
        with self.assertRaisesRegex(release.Refused, "runtime-branch-drift"):
            self.run_release()
        self.assertEqual(self.git("rev-parse", ref), self.new)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.new)

    def test_undo_refuses_non_latest_receipt_or_bad_host_preimage(self):
        self.on_named_old()
        forward, code = self.run_release()
        self.assertEqual(code, 0)
        self.undo_args(forward)
        active_receipt = self.args.undo_from
        stale = self.args.receipts / "run-aaaaaaaa"
        stale.mkdir(mode=0o700)
        self.args.undo_from = stale.name
        with self.assertRaisesRegex(release.Refused, "undo-not-last-release"):
            self.run_release()
        self.args.undo_from = active_receipt
        assert forward.run_dir is not None
        release.private_write(forward.run_dir / "host.before", self.before + b"\n")
        with self.assertRaisesRegex(release.Refused, "undo-host-preimage"):
            self.run_release()
        self.assertEqual(self.git("rev-parse", "HEAD"), self.new)

    def test_undo_refuses_host_edit_before_stopping(self):
        self.on_named_old()
        forward, code = self.run_release()
        self.assertEqual(code, 0)
        self.undo_args(forward)
        current = release.private_read(self.host) + b"\n"
        release.private_write(self.host, current)
        obj, code = self.run_release()
        self.assertEqual(code, 1)
        self.assertIn("undo-host-changed", self.out.getvalue())
        self.assertNotIn("stop", obj.calls)
        self.assertEqual(release.private_read(self.host), current)

    def test_undo_does_not_switch_while_new_card_receipt_is_pending(self):
        self.on_named_old()
        forward, code = self.run_release()
        self.assertEqual(code, 0)
        self.undo_args(forward)
        undo = FixtureRelease(self.args)
        undo.pending_output = undo.pending_output.replace("card_receipt_pending 0", "card_receipt_pending 1")
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(undo.run(), 1)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.new)
        self.assertTrue(undo.active)
        self.assertEqual(undo.checkouts, [])

    def test_target_not_on_main_refused(self):
        self.git("update-ref", "refs/remotes/origin/main", self.old)
        with self.assertRaises(release.Refused):
            self.run_release()
        self.assert_old()

    def test_noop_refused(self):
        self.args.target = self.old
        with self.assertRaisesRegex(release.Refused, "no-move"):
            self.run_release()

    def test_host_pin_mismatch_no_service_stop(self):
        release.private_write(self.host, self.before.replace(self.old.encode(), self.new.encode()))
        obj, code = self.run_release()
        self.assertEqual(code, 1)
        self.assertNotIn("stop", obj.calls)

    def test_shared_receipt_lock_refuses(self):
        self.args.receipts.mkdir(mode=0o700)
        lock_path = Path(self.git("rev-parse", "--absolute-git-dir")) / "runtime-release.lock"
        with open(lock_path, "wb") as lock:
            release.fcntl.flock(lock, release.fcntl.LOCK_EX | release.fcntl.LOCK_NB)
            with self.assertRaisesRegex(release.Refused, "locked"):
                self.run_release()
        self.assert_old()

    def test_pending_marker_blocks_alternate_receipt_root(self):
        pending = Path(self.git("rev-parse", "--absolute-git-dir")) / "runtime-release.pending"
        release.private_write(pending, b"interrupted-run\n")
        self.args.receipts = self.root / "alternate"
        with self.assertRaisesRegex(release.Refused, "unfinished-release"):
            self.run_release()
        self.assert_old()

    def test_inbox_nonzero_or_invalid_report_refuses(self):
        for report in ('{"pending":1}', '{"pending":false}', '{}', '[]', 'not JSON'):
            with self.subTest(report=report):
                obj = FixtureRelease(self.args)
                command = obj.command
                def with_report(label, argv, **kwargs):
                    return report if label == "inbox" else command(label, argv, **kwargs)
                with patch.object(obj, "command", side_effect=with_report), contextlib.redirect_stdout(self.out):
                    self.assertEqual(obj.run(), 1)
                self.assertNotIn("stop", obj.calls)
                self.assert_old()

    def test_selftest_missing_or_failed_summary_refuses(self):
        for output in ('', 'HASS-SELFTEST x pass=1 warn=0 fail=1 skip=0',
                       'HASS-SELFTEST x pass=1 warn=0 fail=0 skip=0\nbad tail'):
            with self.subTest(output=output):
                obj = FixtureRelease(self.args)
                command = obj.command
                def with_output(label, argv, **kwargs):
                    return output if label == "selftest" else command(label, argv, **kwargs)
                with patch.object(obj, "command", side_effect=with_output), contextlib.redirect_stdout(self.out):
                    self.assertEqual(obj.run(), 1)
                self.assertNotIn("stop", obj.calls)
                self.assert_old()

    def test_receipt_mode_refuses(self):
        self.args.receipts.mkdir(mode=0o755)
        self.args.receipts.chmod(0o755)
        with self.assertRaisesRegex(release.Refused, "receipt-directory"):
            self.run_release()

    def test_active_health_service_prevents_switch(self):
        obj = FixtureRelease(self.args)
        obj.health_state = "active"
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(obj.run(), 2)
        self.assert_old()
        self.assertFalse(obj.active)

    def test_time_budget_reserves_rollback(self):
        obj = FixtureRelease(self.args)
        def hook(label):
            if label == "backup-result":
                obj.deadline = time.monotonic() + 10
        obj.pending_hook = hook
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(obj.run(), 1)
        self.assertNotIn("stop", obj.calls)
        self.assert_old()

    def timed_staging(self, acceptance, tests, work_seconds=0, fail_start=False):
        """Virtual staging children still go through the production timeout guard."""
        clock = [100.0]
        real_popen = subprocess.Popen
        budgets = []
        recovery = []
        with patch("hass.runtime_release.time.monotonic", side_effect=lambda: clock[0]):
            obj = FixtureRelease(self.args)
        fixture_command = obj.command

        class StageChild:
            pid = 123456789  # killpg is mocked; never signal a real process
            returncode = 0

            def __init__(self, duration):
                self.duration = duration

            def communicate(self, timeout=None):
                if timeout is not None:
                    budgets.append(timeout)
                    clock[0] += min(self.duration, timeout)
                    if self.duration > timeout:
                        raise subprocess.TimeoutExpired("fixture-stage", timeout)
                return "", ""

        def popen(argv, **kwargs):
            if argv[-1] in ("hass/acceptance.py", "hass/tests/run_parallel.py"):
                return StageChild(acceptance if argv[-1] == "hass/acceptance.py" else tests)
            return real_popen(argv, **kwargs)

        def command(label, argv, cwd=None, timeout=60, codes=(0,), *, strip=True):
            if label in ("acceptance", "tests"):
                obj.calls.append(label)
                return release.Release.command(obj, label, argv, cwd=cwd, timeout=timeout, codes=codes, strip=strip)
            if label == "backup-result":
                clock[0] += work_seconds
            if label == "start" and fail_start and not obj.rollback_mode:
                raise release.Refused("start")
            if label == "stop" and obj.rollback_mode:
                recovery.append(obj.deadline - clock[0])
            return fixture_command(label, argv, cwd=cwd, timeout=timeout, codes=codes, strip=strip)

        obj.command = command
        with patch("hass.runtime_release.time.monotonic", side_effect=lambda: clock[0]), \
                patch("hass.runtime_release.subprocess.Popen", side_effect=popen), \
                patch("hass.runtime_release.os.killpg") as killpg, \
                contextlib.redirect_stdout(self.out):
            code = obj.run()
        return obj, code, budgets, recovery, killpg

    def test_1000_second_staging_has_own_shared_budget(self):
        budget = release.STAGING_BUDGET_SECONDS
        obj, code, budgets, _, killpg = self.timed_staging(130, 870)
        self.assertEqual(code, 0)
        self.assertEqual(budgets, [budget, budget - 130])
        self.assertEqual(self.phase(obj), "released")
        killpg.assert_not_called()

    def test_measured_host_staging_fits_shared_budget(self):
        # H74: on this host acceptance.py took 971 s and run_parallel.py 1944 s, 2915 s in total
        # (corrected runner, service venv, Node 22, six shards). The old 1800 s cap refused before backup.
        self.assertEqual(release.STAGING_BUDGET_SECONDS, 5400)
        acceptance, tests = 971, 1944
        self.assertGreaterEqual(release.STAGING_BUDGET_SECONDS, int(1.5 * (acceptance + tests)))
        obj, code, budgets, _, killpg = self.timed_staging(acceptance, tests)
        self.assertEqual(code, 0)
        self.assertEqual(budgets, [release.STAGING_BUDGET_SECONDS, release.STAGING_BUDGET_SECONDS - acceptance])
        self.assertEqual(self.phase(obj), "released")
        killpg.assert_not_called()

    def test_staging_timeout_refuses_before_downtime(self):
        budget = release.STAGING_BUDGET_SECONDS
        for acceptance, tests in ((budget + 1, 0), (130, budget - 129), (1049, budget - 1048)):
            with self.subTest(acceptance=acceptance, tests=tests):
                obj, code, budgets, _, killpg = self.timed_staging(acceptance, tests)
                self.assertEqual(budgets[0], budget)
                self.assertEqual(code, 1)
                self.assertNotIn("stop", obj.calls)
                self.assertNotIn("backup", obj.calls)
                self.assertTrue(obj.active)
                self.assert_old()
                killpg.assert_called_once_with(123456789, release.signal.SIGKILL)

    def test_staging_timeout_removes_the_children_scratch(self):
        # Real processes: run_parallel's shard writes a fixture into its TMPDIR, then the
        # staging budget expires and the whole process group is SIGKILLed, so neither the
        # test's nor run_parallel's own cleanup runs. The release process removes the tree.
        files = {
            "hass/__init__.py": "",
            "hass/tests/__init__.py": "",
            "hass/acceptance.py": "",
            "hass/tests/run_parallel.py": Path(release.__file__).with_name("tests").joinpath(
                "run_parallel.py").read_text(),
            "hass/tests/test_slow.py": (
                "import os, tempfile, time, unittest\n"
                "class Slow(unittest.TestCase):\n"
                "    def test_leaves_scratch(self):\n"
                "        fd, path = tempfile.mkstemp(prefix='fixture-')\n"
                "        with open(os.environ['HASS_FIXTURE_MARK'], 'w') as mark:\n"
                "            mark.write(path)\n"
                "        time.sleep(120)\n"
            ),
        }
        for name, text in files.items():
            (self.rt / name).parent.mkdir(parents=True, exist_ok=True)
            (self.rt / name).write_text(text)
        self.git("checkout", "-q", "--detach", self.new)
        self.git("add", "hass")
        self.git("commit", "-q", "-s", "-m", "slow staging")
        target = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", target)
        self.git("checkout", "-q", "--detach", self.old)
        self.args.target = target
        outer = self.root / "outer-tmp"
        outer.mkdir()
        mark = self.root / "mark"
        obj = FixtureRelease(self.args)
        fixture_command = obj.command

        def command(label, argv, cwd=None, timeout=60, codes=(0,), *, strip=True):
            if label in ("acceptance", "tests"):
                obj.calls.append(label)
                return release.Release.command(obj, label, argv, cwd=cwd, timeout=timeout, codes=codes, strip=strip)
            return fixture_command(label, argv, cwd=cwd, timeout=timeout, codes=codes, strip=strip)

        obj.command = command
        with patch.dict(os.environ, {"TMPDIR": str(outer), "HASS_FIXTURE_MARK": str(mark)}), \
                patch.object(tempfile, "tempdir", None), \
                patch.object(release, "STAGING_BUDGET_SECONDS", 8), \
                contextlib.redirect_stdout(self.out):
            code = obj.run()
        self.assertEqual(code, 1)
        self.assertIn("RELEASE refused tests-timeout", self.out.getvalue())
        self.assertNotIn("stop", obj.calls)
        self.assert_old()
        fixture = Path(mark.read_text())  # the shard really wrote its scratch before the kill
        self.assertTrue(fixture.is_relative_to(outer), fixture)
        self.assertFalse(fixture.exists())
        self.assertEqual(os.listdir(outer), [])
        self.assertIsNone(obj.stage_tmp)

    def test_staging_does_not_enlarge_switch_or_recovery_budget(self):
        obj, code, _, _, _ = self.timed_staging(130, 870, work_seconds=721)
        self.assertEqual(code, 1)
        self.assertIn("insufficient-switch-budget", self.out.getvalue())
        self.assertNotIn("stop", obj.calls)
        self.assert_old()
        # Exactly 180 seconds remaining still admits switching; failure then gets
        # a fresh 180-second recovery budget, not the staging or normal budget.
        obj, code, _, recovery, _ = self.timed_staging(130, 870, work_seconds=720, fail_start=True)
        self.assertEqual(code, 1)
        self.assertEqual(recovery, [180])
        self.assertEqual(self.phase(obj), "rolled-back")
        self.assert_old()

    def test_real_cli_plan(self):
        argv = [sys.executable, str(Path(release.__file__).resolve()), "--target", self.new,
                "--expected-old", self.old, "--runtime", str(self.rt)]
        result = subprocess.run(argv, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["result"], "plan-only")
        self.assert_old()


class PrimitiveTests(unittest.TestCase):
    def test_bad_commit_literal_refused(self):
        for value in ("HEAD", "a" * 39, "A" * 40, "a" * 40 + "\n", "--help"):
            with self.subTest(value=value), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                release.arguments(["--target", value, "--expected-old", "b" * 40])

    def test_host_duplicates_and_nonfinite_refused(self):
        for data in (b'{"runtimeCommit":"a","runtimeCommit":"a"}', b'{"runtimeCommit":"a","x":NaN}'):
            with self.assertRaises(release.Refused):
                release.host_pin(data, "a", "b")

    def test_private_reader_refuses_symlink_and_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "host"
            path.write_text("do-not-expose")
            path.chmod(0o644)
            with self.assertRaises(release.Refused):
                release.private_read(path)
            path.chmod(0o600)
            link = Path(tmp) / "link"
            link.symlink_to(path)
            with self.assertRaises(OSError):
                release.private_read(link)
            self.assertEqual(release.private_read(path), b"do-not-expose")

    def test_real_command_failure_does_not_expose_output(self):
        args = release.arguments(["--target", "a" * 40, "--expected-old", "b" * 40])
        obj = release.Release(args)
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "fail.py"
            script.write_text('import sys\nprint("PRIVATE-SENTINEL")\nsys.exit(1)\n')
            with self.assertRaisesRegex(release.Refused, "probe") as exc:
                obj.command("probe", [sys.executable, script])
            self.assertNotIn("PRIVATE-SENTINEL", str(exc.exception))

    def test_failed_or_inconsistent_unit_query_never_proves_state(self):
        args = release.arguments(["--target", "a" * 40, "--expected-old", "b" * 40])
        for active, text, code in ((True, "active", 3), (False, "inactive", 0), (True, "inactive", 0)):
            with self.subTest(active=active, text=text, code=code), tempfile.TemporaryDirectory() as tmp:
                script = Path(tmp) / "unit.py"
                script.write_text(f'import sys\nprint({text!r})\nsys.exit({code})\n')
                obj = release.Release(args)
                command = obj.command
                def query(label, argv, **kwargs):
                    self.assertEqual(label, "unit-state")  # never invoke a live systemctl
                    return command(label, [sys.executable, script], **kwargs)
                obj.command = query
                with self.assertRaisesRegex(release.Refused, "unit-state"):
                    obj.units(active)

    def test_real_command_timeout(self):
        args = release.arguments(["--target", "a" * 40, "--expected-old", "b" * 40])
        obj = release.Release(args)
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "wait.py"
            script.write_text('import time\ntime.sleep(60)\n')
            with self.assertRaisesRegex(release.Refused, "probe-timeout"):
                obj.command("probe", [sys.executable, script], timeout=0.05)


if __name__ == "__main__":
    unittest.main()
