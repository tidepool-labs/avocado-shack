"""The switch that connects the Clover write key in host.json (scripts/hass/clover_write_switch.py). Fake key files, no network.

Run: python3 -B -m unittest hass.tests.test_clover_write_switch -v
"""
import contextlib
import importlib.util
import io
import json
import os
import stat
from pathlib import Path
from unittest import mock

from hass import host
from hass.clover import admission, credential
from hass.clover.config import from_settings
from hass.clover.journal import Journal
from hass.tests.test_clover_host import SecretCase

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/hass/clover_write_switch.py"
spec = importlib.util.spec_from_file_location("clover_write_switch", SCRIPT)
assert spec and spec.loader
switch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(switch)


class WriteSwitch(SecretCase):
    def setUp(self):
        super().setUp()
        self.write_key = self.secret_dir / "write.token"
        self.write_key.write_text("fixture only, not a key")
        self.write_key.chmod(0o600)
        self.path = Path(self.host_json(clover=self.block(lowStockThreshold=3)))
        self.journal = Journal(str(self.repo.state), from_settings(self.block()))
        self.assertTrue(admission._put(self.journal, "FENCE"))
        for name in ("load_token", "load_write_token"):   # lstat only: a key is never opened
            patch = mock.patch.object(credential, name, side_effect=AssertionError("opened"))
            patch.start()
            self.addCleanup(patch.stop)

    def run_it(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = switch.main([argv[0], "--host", str(self.path), *argv[1:]])
        self.assertNotIn(str(self.secret_dir), out.getvalue())
        return code, json.loads(out.getvalue())

    def on(self, *more, key=None):
        return self.run_it("on", "--write-token-file", str(key or self.write_key), *more)

    def doc(self):
        return json.loads(self.path.read_text())

    def test_on_changes_five_fields_and_keeps_a_copy(self):
        before = self.path.read_bytes()
        code, out = self.on()
        self.assertEqual((code, out["result"], out["changes"]), (0, "preview", list(switch.FIELDS)))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.on("--apply")[1]["result"], "on")
        old, new = json.loads(before), self.doc()
        self.assertEqual({k: v for k, v in new.items() if k != "clover"}, {k: v for k, v in old.items() if k != "clover"})
        self.assertEqual(new["clover"], {**old["clover"], "writeTokenFile": str(self.write_key), "writes": True, "liveApproved": True,
                                         "writeMode": "live", "dailyWriteCap": 5})
        self.assertTrue(from_settings(host.load_host(self.path)["clover"]).writes_allowed)
        copies = list(self.path.parent.glob("host.json.bak-clover-writes-*"))
        self.assertEqual([c.read_bytes() for c in copies], [before])
        self.assertEqual({stat.S_IMODE(os.stat(p).st_mode) for p in (self.path, *copies)}, {0o600})
        self.assertEqual(self.on("--apply")[1]["result"], "no-change")
        self.assertEqual(self.on("--cap", "25", "--apply")[1]["changes"], ["dailyWriteCap"])

    def test_off_keeps_what_a_later_release_wrote(self):
        before = self.doc()
        self.on("--apply")
        later = {**self.doc(), "runtimeCommit": "a" * 40}   # every release rewrites this file
        self.path.write_text(json.dumps(later))
        self.assertEqual(self.run_it("off", "--apply")[1]["result"], "off")
        self.assertEqual(self.doc(), {**before, "runtimeCommit": "a" * 40})
        self.assertFalse(from_settings(self.doc()["clover"]).writes_allowed)

    def test_refusals_change_nothing(self):
        linked = self.secret_dir / "linked.token"
        os.link(self.token, linked)
        loose = self.secret_dir / "loose.token"
        loose.write_text("fixture")
        loose.chmod(0o644)
        before = self.path.read_bytes()
        for word, argv, key in (("write-key-same-as-read-key", (), self.token), ("write-key-same-as-read-key", (), linked), ("write-key-mode", (), loose),
                                ("write-key-missing", (), self.secret_dir / "none.token"), ("cap", ("--cap", "26"), None), ("cap", ("--cap", "0"), None)):
            with self.subTest(word=word, argv=argv):
                self.assertEqual(self.on("--apply", *argv, key=key), (2, {"result": "refused", "problem": word}))
        (admission.gate_dir(self.journal) / "FENCE").unlink()   # a till session may be open
        self.assertEqual(self.on("--apply"), (2, {"result": "refused", "problem": "fence"}))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([p.name for p in self.path.parent.glob("*clover-writes*")], [])
        self.path.chmod(0o644)
        self.assertEqual(self.on("--apply"), (2, {"result": "refused", "problem": ["host"]}))

    def test_an_invalid_result_or_a_change_meanwhile_is_not_written(self):
        self.path.write_text(json.dumps({**self.doc(), "approvals": "typo"}))
        before = self.path.read_bytes()
        self.assertEqual(self.on("--apply"), (2, {"result": "refused", "problem": ["approvals"]}))
        self.assertEqual(self.path.read_bytes(), before)
        self.path.write_text(json.dumps({**self.doc(), "approvals": "hold"}))
        real = host.load_host

        def released(part):
            self.path.write_text(json.dumps({**self.doc(), "runtimeCommit": "b" * 40}))
            return real(part)
        with mock.patch.object(host, "load_host", released):
            self.assertEqual(self.on("--apply"), (2, {"result": "refused", "problem": "changed-meanwhile"}))
        self.assertEqual((self.doc()["runtimeCommit"], "writes" in self.doc()["clover"]), ("b" * 40, False))
