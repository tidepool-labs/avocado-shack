"""Synthetic checkouts exercise the exact report-retention helper and an ordinary update."""

from pathlib import Path
import runpy
import shlex
import subprocess
import sys
import tempfile
import unittest

HELPER = Path(__file__).resolve().parents[2] / "tools" / "retain_hass_reports.py"
REPORTS = runpy.run_path(str(HELPER))["REPORTS"]


class RetainHassReportsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.private = Path(temporary.name).resolve()
        self.backup = self.private / "archive"
        self.repo = self.private / "checkout"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "synthetic@example.invalid")
        self.git("config", "user.name", "Synthetic fixture")
        self.data = {name: f"sample {i}\n".encode() + bytes([i, 0]) for i, name in enumerate(REPORTS)}
        for name, content in self.data.items():
            report = self.repo / name
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_bytes(content)
        self.git("add", "--", *REPORTS)
        self.git("commit", "-qm", "tracked synthetic reports")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], stderr=subprocess.STDOUT)

    def retain(self, destination=None):
        return subprocess.run([sys.executable, "-B", str(HELPER), str(self.repo),
                               str(destination or self.backup)], capture_output=True, text=True)

    def test_backup_survives_an_ordinary_fast_forward(self):
        base = self.git("rev-parse", "HEAD").decode().strip()
        self.git("switch", "-qc", "report-removal")
        self.git("rm", "-q", "--", *REPORTS)
        (self.repo / ".gitignore").write_text("\n".join(REPORTS) + "\n")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "stop tracking synthetic reports")
        self.git("switch", "-qc", "existing-clean-checkout", base)
        self.assertEqual(self.git("status", "--porcelain"), b"")
        result = self.retain()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("status", "--porcelain"), b"")
        self.git("merge", "--ff-only", "report-removal")
        self.assertEqual(self.git("ls-files", "--", *REPORTS), b"")
        self.assertTrue((self.backup / "COMPLETE").is_file())
        for name, content in self.data.items():
            with self.subTest(name=name):
                self.assertFalse((self.repo / name).exists())
                self.assertEqual((self.backup / name).read_bytes(), content)
                self.assertEqual((self.backup / name).stat().st_mode & 0o077, 0)

        # Execute the runbook's undo command, not a separately hardcoded safe command.
        doc = HELPER.parents[1] / "docs/hass/REPORT-RETENTION.md"
        command, = (part for part in doc.read_text().split("`") if part.startswith("git switch "))
        git, *args = shlex.split(command)
        self.assertEqual((git, args[:2], args[-1]), ("git", ["switch", "--detach"], "APPROVED_OLD_SHA"))
        self.assertIn(args[2:-1], ([], ["--no-overwrite-ignore"]))
        args[-1] = base
        name = REPORTS[0]
        later = self.repo / name
        later.parent.mkdir(parents=True, exist_ok=True)
        later.write_bytes(b"synthetic report created after update")
        self.git("check-ignore", "--", name)
        with self.assertRaises(subprocess.CalledProcessError):
            self.git(*args)
        self.assertEqual(later.read_bytes(), b"synthetic report created after update")
        self.assertEqual(self.git("ls-files", "--", name), b"")
        later.rename(self.private / "saved-later-report")
        self.git(*args)
        self.assertEqual(later.read_bytes(), self.data[name])

    def test_copies_local_edits_and_does_not_overwrite_existing_backup(self):
        name = REPORTS[0]
        working = self.repo / name
        working.write_bytes(b"synthetic local edit")
        result = self.retain()
        self.assertEqual(result.returncode, 0, result.stderr)
        working.write_bytes(b"a later edit")
        result = self.retain()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("do not update", result.stderr)
        self.assertEqual((self.backup / name).read_bytes(), b"synthetic local edit")
        self.assertEqual(working.read_bytes(), b"a later edit")

    def test_fails_before_writing_a_backup_for_missing_source_or_unsafe_destination(self):
        for invalid in (self.repo / "inside", self.private / "shared" / "archive"):
            with self.subTest(invalid=invalid):
                if invalid.parent != self.repo:
                    invalid.parent.mkdir(mode=0o755)
                    invalid.parent.chmod(0o755)
                self.assertNotEqual(self.retain(invalid).returncode, 0)
                self.assertFalse(invalid.exists())
        source = self.repo / REPORTS[-1]
        source.unlink()
        self.assertNotEqual(self.retain().returncode, 0)
        self.assertFalse(self.backup.exists())
        source.symlink_to(self.repo / REPORTS[0])
        self.assertNotEqual(self.retain().returncode, 0)
        self.assertFalse(self.backup.exists())


if __name__ == "__main__":
    unittest.main()
