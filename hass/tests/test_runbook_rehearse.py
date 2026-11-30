"""Attended run-sheet rehearsal: scripts/hass/runbook_rehearse.py (static layer + REHEARSAL line + bind-fail stop).

Synthetic run sheets only; no network, no temp folders outside the test's own.
"""
import contextlib
import hashlib
import importlib.util
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hass.content_model import REPO_ROOT

SCRIPT = REPO_ROOT / "scripts" / "hass" / "runbook_rehearse.py"
spec = importlib.util.spec_from_file_location("runbook_rehearse", SCRIPT)
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)

T = "7b447b5295c92f6fd278a0cb4033c2d625975fd3"
GOOD = (f"T = main {T}\nOLD = `bdaea3e4379bb3140cbad970b4f34d2d160c249f`\n"
        "RR=`python3 tools-7b447b52/receipt_read.py`\n| Cutoff | Step | Command |\n|---|---|---|\n"
        "| 07:30 | 0. START | `touch $S`; `systemd-run --on-calendar='2026-11-30 09:30:00 America/Los_Angeles' /usr/bin/touch $S` |\n"
        "| 07:40 | 2. Install T | `runtime_release.py --apply --attended --target T`; RELEASED-VERIFIED = `OB post` PASS, "
        "install_backup_receipt ok |\n"
        "| 08:55 | 5. Window | `$P admit <code> --minutes 5`; `$P open --cutoff 2026-11-30T09:05:00-08:00`; release.sessionEnd fixed |\n"
        "| 09:05 | 6. Readback | `RR --change-id <cid> --paths` ordinary public URL and probe agree; `resolve <cid> --as live` only "
        "after paths_all_ok |\n")


class Rehearse(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def plan(self, text):
        path = Path(self.tmp.name) / "plan.md"
        path.write_text(text, encoding="utf-8")
        return path

    def call(self, path):
        out = io.StringIO()
        boom = mock.Mock(side_effect=AssertionError("child process started"))
        with contextlib.redirect_stdout(out), mock.patch.object(subprocess, "run", boom), \
                mock.patch.object(subprocess, "Popen", boom), mock.patch.object(os, "system", boom), \
                mock.patch.object(os, "fork", boom):
            code = rr.main(["runbook_rehearse.py", str(path)])
        return code, out.getvalue().splitlines(), boom

    def expected_line(self, path, passes, fails):
        harness = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()[:12]
        plan = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
        return f"REHEARSAL {harness} {plan} {passes}/{fails} 0/{len(rr.PROBES)}"

    def test_good_sheet_passes_static_rules_and_declares_unrun_probes(self):
        path = self.plan(GOOD)
        code, lines, _ = self.call(path)
        self.assertEqual(code, 0)
        self.assertEqual(lines[-1], self.expected_line(path, len(rr.RULES), 0))
        self.assertEqual(len(rr.PROBES), 7)

    def test_no_bound_target_stops_with_exit_2_before_any_child(self):
        path = self.plan(GOOD.replace(f"T = main {T}", "T = main 7b447b52 (short pin is prose)"))
        code, lines, boom = self.call(path)
        self.assertEqual(code, 2)
        boom.assert_not_called()
        self.assertTrue(lines[-1].startswith("REHEARSAL "), lines[-1])
        self.assertTrue(lines[-1].endswith(" 0/7"), lines[-1])
        self.assertTrue(any("not run: no T bound" in line for line in lines))

    def test_probes_are_only_asked_for_once_t_is_bound(self):
        with mock.patch.object(rr, "run_probes", wraps=rr.run_probes) as probes:
            rr.run(self.plan(GOOD.replace(f"T = main {T}", "")))
            probes.assert_not_called()
            rr.run(self.plan(GOOD))
            probes.assert_called_once()

    def test_a_returned_class_turns_the_sheet_red(self):
        path = self.plan(GOOD.replace("`$P open --cutoff 2026-11-30T09:05:00-08:00`", "`rm $S`"))
        code, lines, _ = self.call(path)
        self.assertEqual(code, 1)
        self.assertIn("FAIL     RB3 OPENING-CLEARS-STOP", "\n".join(lines))
        fails = sum(1 for line in lines if line.startswith("FAIL "))
        self.assertEqual(lines[-1], self.expected_line(path, len(rr.RULES) - fails, fails))

    def test_line_names_this_plan_digest(self):
        a, b = self.plan(GOOD), Path(self.tmp.name) / "other.md"
        b.write_text(GOOD + "\nnote\n", encoding="utf-8")
        line_a, line_b = rr.rehearsal_line(a, []), rr.rehearsal_line(b, [])
        self.assertNotEqual(line_a.split()[2], line_b.split()[2])
        self.assertEqual(line_a.split()[1], line_b.split()[1])


if __name__ == "__main__":
    unittest.main()
