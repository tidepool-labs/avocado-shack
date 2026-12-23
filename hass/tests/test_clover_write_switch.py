"""The switch that connects the Clover write key in host.json (scripts/hass/clover_write_switch.py). Fake key files, no network.

Run: python3 -B -m unittest hass.tests.test_clover_write_switch -v
"""
import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

from hass import editor, host, release_journal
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
        runtime = tempfile.TemporaryDirectory(prefix="switch-runtime-")   # stands for the installed runtime
        self.addCleanup(runtime.cleanup)
        subprocess.run(["git", "init", "-q", runtime.name], check=True)
        for target, name, value in ((switch, "ROOT", Path(runtime.name)), (host, "runtime_problem", lambda cfg, root: root != Path(runtime.name))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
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

    def test_one_writer_of_host_json_at_a_time(self):
        """A release, `host.py mode` and a second switch each keep the others out, for `on` and for `off`."""
        self.assertEqual(self.on("--apply")[1]["result"], "on")
        before, busy = self.path.read_bytes(), (2, {"result": "refused", "problem": "busy"})
        for lock in (switch._release_lock, lambda: editor._writer_lock(self.path.parent)):   # as the release and host.py hold them
            with lock() as held:
                self.assertTrue(held)
                self.assertEqual(self.run_it("off", "--apply"), busy)
                self.assertEqual(self.on("--cap", "9", "--apply"), busy)
                self.assertEqual(self.run_it("off")[1]["result"], "preview")
        self.assertEqual(self.path.read_bytes(), before)
        real, tried = host.load_host, []

        def meanwhile(part):   # the others try while `off` is between its read and its replace
            if part != self.path and not tried:
                tried.append(self.on("--cap", "9", "--apply"))
                tried.append(host.set_mode(self.path, "hold"))
                with switch._release_lock() as held:
                    tried.append(held)
            return real(part)
        with mock.patch.object(host, "load_host", meanwhile):
            self.assertEqual(self.run_it("off", "--apply")[1]["result"], "off")
        self.assertEqual(tried, [busy, {"result": "busy"}, False])
        self.assertFalse(from_settings(self.doc()["clover"]).writes_allowed)

    def test_never_together_with_the_demo_lock(self):
        """Demo first: `on` is refused, by the marker alone and by host.json alone; `off` still works. Writes first: the demo lock is refused."""
        marker = self.path.parent / release_journal.DEMO_MARKER
        marker.write_text("x")
        before = self.path.read_bytes()
        for argv in ((), ("--apply",)):
            self.assertEqual(self.on(*argv), (2, {"result": "refused", "problem": "demo-lock"}))
        self.assertEqual(self.path.read_bytes(), before)
        marker.unlink()
        plain = self.doc()
        self.path.write_text(json.dumps({**plain, "demoLock": {"id": "demo-1", "tree": "a" * 40, "activation": "b" * 32}}))
        self.assertEqual(self.on("--apply"), (2, {"result": "refused", "problem": "demo-lock"}))
        self.path.write_text(json.dumps(plain))
        self.assertEqual(self.on("--apply")[1]["result"], "on")
        with self.assertRaises(host.Refuse) as refused, mock.patch.object(host, "_writer_tree", return_value="a" * 40):
            host.set_demo_lock(self.path, True, "demo-1")
        self.assertEqual(refused.exception.out["reason"], "clover-writes")
        marker.write_text("x")
        self.assertEqual(self.run_it("off", "--apply")[1]["result"], "off")

    def test_apply_only_from_the_installed_runtime(self):
        before = self.path.read_bytes()
        with mock.patch.object(host, "runtime_problem", return_value=True):
            self.assertEqual(self.on("--apply"), (2, {"result": "refused", "problem": "not-the-runtime"}))
        self.assertEqual(self.path.read_bytes(), before)

    def test_the_documented_commands_parse(self):
        doc = (SCRIPT.parents[2] / "docs/hass/CLOVER.md").read_text().split("## Write go-live (AGE-7674)")[1].split("\n## ")[0]
        commands = [c.split("clover_write_switch.py ")[1].split() for c in doc.split("`")[1::2] if "clover_write_switch.py " in c]
        self.assertEqual(len(commands), 3)
        with mock.patch.object(switch, "run", return_value={}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual([switch.main(c) for c in commands], [0, 0, 0])

    def test_an_invalid_result_or_a_change_meanwhile_is_not_written(self):
        self.path.write_text(json.dumps({**self.doc(), "approvals": "typo"}))
        before = self.path.read_bytes()
        self.assertEqual(self.on("--apply"), (2, {"result": "refused", "problem": ["approvals"]}))
        self.assertEqual(self.path.read_bytes(), before)
        self.path.write_text(json.dumps({**self.doc(), "approvals": "hold"}))
        real = host.load_host

        def released(part):
            if part == self.path:
                return real(part)
            self.path.write_text(json.dumps({**self.doc(), "runtimeCommit": "b" * 40}))
            return real(part)
        with mock.patch.object(host, "load_host", released):
            self.assertEqual(self.on("--apply"), (2, {"result": "refused", "problem": "changed-meanwhile"}))
        self.assertEqual((self.doc()["runtimeCommit"], "writes" in self.doc()["clover"]), ("b" * 40, False))
