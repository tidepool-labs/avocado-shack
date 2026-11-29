"""scripts/hass/clover_switch.py: the attended Clover write switch (practice | arm | live | off | fence | status) on a COPY of host.json.
Synthetic files only; no network, no real host; systemd is a recorded fake (worker + fence timer states).
Run: python3 -B -m unittest hass.tests.test_clover_switch -v
"""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
from unittest import mock

from hass import editor
from hass.clover.config import from_settings
from hass.tests.test_clover_cli import MID, CliCase

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "hass" / "clover_switch.py"
_spec = importlib.util.spec_from_file_location("clover_switch", SCRIPT)
assert _spec is not None and _spec.loader is not None
switch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(switch)


class FakeSystemd:
    """systemctl/systemd-run as the switch calls them. `stop_works` False = the worker ignores stop; `restart_works` False = the
    restart is rejected (the worker stays as it was); `timer` = whether hass-clover-fence.timer is active. `restart_saw` records the
    clover writeMode a restarted worker would have loaded."""

    def __init__(self, timer=True, worker=True, stop_works=True, restart_works=True, run_works=True, host_mode=lambda: None):
        self.timer, self.worker = timer, worker
        self.stop_works, self.restart_works, self.run_works = stop_works, restart_works, run_works
        self.host_mode = host_mode
        self.calls, self.restart_saw = [], []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        code, out = 0, ""
        if argv[:2] == ["systemctl", "--user"]:
            verb, unit = argv[2], argv[3]
            if verb == "is-active":
                up = self.timer if unit == "hass-clover-fence.timer" else self.worker
                code, out = (0, "active\n") if up else (3, "inactive\n")
            elif verb == "stop":
                self.worker = self.worker and not self.stop_works
            elif verb == "restart":
                if self.restart_works:
                    self.worker = True
                    self.restart_saw.append(self.host_mode())
                else:
                    code = 1
        elif argv[0] == "systemd-run":
            if self.run_works:
                self.timer = True
            else:
                code = 1
        return type("Done", (), {"returncode": code, "stdout": out})()

    def verbs(self):
        return [c[2] if c[0] == "systemctl" else c[0] for c in self.calls]


class SwitchCase(CliCase):
    def setUp(self):
        super().setUp()
        self.write_token = self.secret_dir / "production-write.token"
        fd = os.open(self.write_token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, b"FAKE-WRITE-TOKEN\n")
        os.close(fd)
        self.original = self.host.read_bytes()

    def sw(self, *argv, run=None, sleep=None):
        out = io.StringIO()
        ticks = iter(range(10**6))
        with contextlib.redirect_stdout(out):
            code = switch.main(list(argv) + ["--host", str(self.host)], run=run or self.systemd(),
                               sleep=sleep or (lambda s: None), monotonic=lambda: next(ticks))
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        for private in (str(self.root), MID, "FAKE-WRITE-TOKEN", "production-write"):
            self.assertNotIn(private, lines[0])
        return code, json.loads(lines[0])

    def systemd(self, **kw):
        return FakeSystemd(host_mode=lambda: self.clover().get("writeMode"), **kw)

    def live(self):
        code, doc = self.sw("live", "--write-token-file", str(self.write_token))
        self.assertEqual((code, doc["mode"]), (0, "live"))

    def clover(self):
        return json.loads(self.host.read_text())["clover"]

    def before(self):
        return self.host.with_name(self.host.name + ".clover-before")


class SessionTests(SwitchCase):
    def test_practice_then_live_then_off_returns_the_exact_bytes(self):
        code, doc = self.sw("practice")
        self.assertEqual((code, doc["result"], doc["mode"], doc["dailyWriteCap"], doc["changedKeys"]),
                         (0, "ok", "practice", 4, ["dailyWriteCap", "writeMode"]))
        self.assertEqual(from_settings(self.clover()).write_mode, "dry-run")
        self.assertEqual(self.before().read_bytes(), self.original)
        self.assertEqual(oct(self.before().stat().st_mode & 0o777), "0o600")
        self.assertEqual(self.sw("status")[1], {"result": "ok", "mode": "practice", "beforeKept": True})

        code, doc = self.sw("live", "--write-token-file", str(self.write_token))
        self.assertEqual((code, doc["mode"], doc["changedKeys"]),
                         (0, "live", ["dailyWriteCap", "liveApproved", "writeMode", "writeTokenFile", "writes"]))
        cfg = from_settings(self.clover())
        self.assertTrue(cfg.writes_allowed)
        self.assertEqual((cfg.write_mode, cfg.daily_write_cap), ("live", 4))
        self.assertEqual(self.before().read_bytes(), self.original)        # the pre-session copy is never overwritten

        code, doc = self.sw("practice")                                    # live -> practice: no live key carried over
        self.assertFalse(from_settings(self.clover()).writes_allowed)
        self.assertNotIn("writeTokenFile", self.clover())

        code, doc = self.sw("off")
        self.assertEqual((code, doc["mode"], doc["byteIdentical"], doc["otherKeysChanged"]), (0, "read-only", True, []))
        self.assertEqual(self.host.read_bytes(), self.original)
        self.assertFalse(self.before().exists())
        self.assertEqual(self.sw("status")[1], {"result": "ok", "mode": "read-only", "beforeKept": False})

    def test_off_keeps_another_owners_change_and_restores_only_the_clover_block(self):
        self.live()
        cfg = json.loads(self.host.read_text())
        cfg["approvals"] = "private"                                       # e.g. the site owner's own edit during the session
        self.host.write_text(json.dumps(cfg))
        code, doc = self.sw("off")
        self.assertEqual((code, doc["byteIdentical"], doc["otherKeysChanged"]), (0, False, ["approvals"]))
        after = json.loads(self.host.read_text())
        self.assertEqual(after["approvals"], "private")
        self.assertEqual(after["clover"], json.loads(self.original)["clover"])

    def test_an_uncertain_enable_keeps_the_copy_so_off_still_restores(self):
        # The checker's #686 RETURN 2: the rename landed, then the readback failed -> the recovery copy must stay.
        real = switch.host._replace_host

        def lands_then_fails(path, updated):
            real(path, updated)
            raise OSError("readback")
        with mock.patch.object(switch.host, "_replace_host", lands_then_fails):
            code, doc = self.sw("live", "--write-token-file", str(self.write_token))
        self.assertEqual((code, doc), (2, {"result": "refused", "reason": "OSError"}))
        self.assertEqual(self.clover()["writeMode"], "live")                # uncertain: the file did change
        self.assertEqual(self.before().read_bytes(), self.original)        # ... so the recovery copy is kept
        code, doc = self.sw("off")
        self.assertEqual((code, doc["byteIdentical"]), (0, True))
        self.assertEqual(self.host.read_bytes(), self.original)
        self.assertFalse(self.before().exists())

    def test_a_failure_before_anything_landed_leaves_nothing_behind(self):
        def fails_first(path, updated):
            raise OSError("disk")
        with mock.patch.object(switch.host, "_replace_host", fails_first):
            code, doc = self.sw("practice")
        self.assertEqual((code, doc["reason"]), (2, "OSError"))
        self.assertEqual(self.host.read_bytes(), self.original)
        self.assertFalse(self.before().exists())


class FenceTests(SwitchCase):
    def test_fence_with_the_host_lock_held_stops_the_worker_and_says_so(self):
        # The checker's #686 RETURN 1: at timer time another writer holds the host lock.
        self.live()
        fake = self.systemd()
        with editor._writer_lock(self.host.resolve().parent) as held:
            self.assertTrue(held)
            code, doc = self.sw("fence", "--wait", "3", run=fake)
        self.assertEqual((code, doc["workerStopped"], doc["restore"], doc["writeGate"]), (1, True, "busy", "closed-worker-stopped"))
        self.assertEqual(fake.verbs(), ["stop", "is-active"])            # stopped first; never restarted on live settings
        self.assertFalse(fake.worker)
        self.assertEqual(self.clover()["writeMode"], "live")
        self.assertTrue(self.before().exists())                            # recovery copy kept
        code, doc = self.sw("fence", run=fake)                             # lock free again: restore, then restart read-only
        self.assertEqual((code, doc["writeGate"], doc["workerRestarted"], doc["settings"]["byteIdentical"]), (0, "closed", True, True))
        self.assertEqual(self.host.read_bytes(), self.original)
        self.assertEqual(fake.restart_saw, [None])                         # the restarted worker loaded the read-only block

    def test_fence_waits_for_the_lock_then_restores_before_the_restart(self):
        self.live()
        fake = self.systemd()
        stack = contextlib.ExitStack()
        self.assertTrue(stack.enter_context(editor._writer_lock(self.host.resolve().parent)))
        slept = []

        def sleep(seconds):
            slept.append(seconds)
            stack.close()                                                  # the other writer finishes
        code, doc = self.sw("fence", "--wait", "30", run=fake, sleep=sleep)
        self.assertEqual((code, doc["writeGate"], slept), (0, "closed", [1]))
        self.assertEqual(fake.verbs(), ["stop", "is-active", "restart", "is-active"])
        self.assertEqual((self.host.read_bytes(), fake.restart_saw), (self.original, [None]))

    def test_a_worker_that_will_not_stop_is_never_reported_closed_while_settings_are_live(self):
        self.live()
        fake = self.systemd(stop_works=False)
        with editor._writer_lock(self.host.resolve().parent):
            code, doc = self.sw("fence", "--wait", "0", run=fake)
        self.assertEqual((code, doc["workerStopped"], doc["writeGate"]), (1, False, "unknown"))
        code, doc = self.sw("fence", run=fake)                             # restore lands -> the restart reloads read-only
        self.assertEqual((code, doc["writeGate"], fake.restart_saw), (0, "closed", [None]))

    def test_a_rejected_restart_leaves_the_worker_stopped_and_exits_1(self):
        self.live()
        code, doc = self.sw("fence", run=self.systemd(restart_works=False))
        self.assertEqual((code, doc["restore"], doc["workerRestarted"], doc["writeGate"]), (1, "ok", False, "closed-worker-stopped"))
        self.assertEqual(self.host.read_bytes(), self.original)
        self.live()
        code, doc = self.sw("fence", run=self.systemd(restart_works=False, stop_works=False))   # still the old process
        self.assertEqual((code, doc["writeGate"]), (1, "unknown"))

    def test_fence_on_a_host_that_is_already_read_only_restarts_and_closes(self):
        code, doc = self.sw("fence")
        self.assertEqual((code, doc["writeGate"], doc["settings"]), (0, "closed", {"mode": "read-only", "already": True}))
        self.assertEqual(self.host.read_bytes(), self.original)


class ArmTests(SwitchCase):
    def test_live_is_refused_until_the_fence_timer_is_armed(self):
        fake = self.systemd(timer=False)
        code, doc = self.sw("live", "--write-token-file", str(self.write_token), run=fake)
        self.assertEqual((code, doc), (2, {"result": "refused", "reason": "no-fence"}))
        self.assertEqual(self.host.read_bytes(), self.original)
        self.assertFalse(self.before().exists())
        code, doc = self.sw("arm", "--at", "2026-11-29 09:25", run=fake)
        self.assertEqual((code, doc["armed"], doc["at"]), (0, True, "2026-11-29 09:25"))
        run_call = next(c for c in fake.calls if c[0] == "systemd-run")
        self.assertEqual(run_call[:5], ["systemd-run", "--user", "--unit", "hass-clover-fence", "--on-calendar=2026-11-29 09:25:00"])
        self.assertEqual(run_call[run_call.index(str(SCRIPT)) + 1:], ["fence", "--host", str(self.host.resolve())])
        self.assertEqual(self.sw("live", "--write-token-file", str(self.write_token), run=fake)[0], 0)

    def test_arm_refuses_a_bad_time_never_replaces_an_armed_fence_and_reports_a_failed_arm(self):
        self.assertEqual(self.sw("arm", "--at", "09:25", run=self.systemd(timer=False))[1], {"result": "refused", "reason": "at"})
        self.assertEqual(self.sw("arm", "--at", "2026-11-29 09:25", run=self.systemd(timer=True))[1],
                         {"result": "refused", "reason": "already-armed"})
        code, doc = self.sw("arm", "--at", "2026-11-29 09:25", run=self.systemd(timer=False, run_works=False))
        self.assertEqual((code, doc["armed"], doc["reason"]), (1, False, "systemd-run"))


class RefusalTests(SwitchCase):
    def assert_refused(self, word, *argv):
        code, doc = self.sw(*argv)
        self.assertEqual((code, doc), (2, {"result": "refused", "reason": word}))
        self.assertEqual(self.host.read_bytes(), self.original)
        self.assertFalse(self.before().exists())

    def test_live_needs_a_separate_safe_write_token_file_checked_by_stat_only(self):
        self.assert_refused("write-token-file", "live")
        self.assert_refused("write-token-file", "live", "--write-token-file", "relative.token")
        self.assert_refused("write-token-is-read-token", "live", "--write-token-file", str(self.token_file))
        os.chmod(self.write_token, 0o644)
        self.assert_refused("write-token-mode", "live", "--write-token-file", str(self.write_token))
        self.assert_refused("write-token-missing", "live", "--write-token-file", str(self.secret_dir / "none.token"))

    def test_bad_cap_off_without_a_session_and_a_host_that_is_not_read_only(self):
        self.assert_refused("cap", "practice", "--cap", "0")
        self.assert_refused("no-before-copy", "off")
        self.write_host(clover=self.block(writeMode="dry-run"))
        self.original = self.host.read_bytes()
        self.assert_refused("not-read-only", "practice")
        self.write_host(clover=None)
        self.original = self.host.read_bytes()
        self.assert_refused("not-configured", "practice")

    def test_a_held_host_writer_lock_refuses_without_change(self):
        with editor._writer_lock(self.host.resolve().parent) as held:
            self.assertTrue(held)
            self.assert_refused("busy", "practice")


if __name__ == "__main__":
    import unittest
    unittest.main()
