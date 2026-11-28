"""scripts/hass/clover_switch.py: the attended Clover write switch (practice | live | off | status) on a COPY of host.json.
Synthetic files only; no network, no real host, the worker restart is a recorded fake.
Run: python3 -B -m unittest hass.tests.test_clover_switch -v
"""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path

from hass import editor
from hass.clover.config import from_settings
from hass.tests.test_clover_cli import MID, CliCase

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "hass" / "clover_switch.py"
_spec = importlib.util.spec_from_file_location("clover_switch", SCRIPT)
assert _spec is not None and _spec.loader is not None
switch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(switch)


class Ran:
    def __init__(self, code=0):
        self.code, self.calls = code, []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return type("Done", (), {"returncode": self.code})()


class SwitchCase(CliCase):
    def setUp(self):
        super().setUp()
        self.write_token = self.secret_dir / "production-write.token"
        fd = os.open(self.write_token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, b"FAKE-WRITE-TOKEN\n")
        os.close(fd)
        self.original = self.host.read_bytes()

    def sw(self, *argv, run=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = switch.main(list(argv) + ["--host", str(self.host)], run=run or Ran())
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        for private in (str(self.root), MID, "FAKE-WRITE-TOKEN", "production-write"):
            self.assertNotIn(private, lines[0])
        return code, json.loads(lines[0])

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
        self.sw("live", "--write-token-file", str(self.write_token))
        cfg = json.loads(self.host.read_text())
        cfg["approvals"] = "private"                                       # e.g. the site owner's own edit during the session
        self.host.write_text(json.dumps(cfg))
        code, doc = self.sw("off")
        self.assertEqual((code, doc["byteIdentical"], doc["otherKeysChanged"]), (0, False, ["approvals"]))
        after = json.loads(self.host.read_text())
        self.assertEqual(after["approvals"], "private")
        self.assertEqual(after["clover"], json.loads(self.original)["clover"])

    def test_off_restart_runs_the_worker_restart_and_reports_a_failure(self):
        self.sw("live", "--write-token-file", str(self.write_token))
        ran = Ran(0)
        self.assertEqual(self.sw("off", "--restart", run=ran)[1]["restart"], "ok")
        self.assertEqual(ran.calls, [["systemctl", "--user", "restart", "hass-worker"]])
        self.sw("practice")
        code, doc = self.sw("off", "--restart", run=Ran(1))
        self.assertEqual((code, doc["restart"]), (1, "failed"))
        self.assertEqual(self.host.read_bytes(), self.original)            # the file is back even when the restart fails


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
