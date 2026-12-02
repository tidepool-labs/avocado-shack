"""Regression coverage for the report-only repository privacy scan."""

import contextlib
import importlib.util
import io
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[2] / "tools/check_public_tree.py"
SPEC = importlib.util.spec_from_file_location("check_public_tree", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
scanner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scanner)


class HostPathScannerTest(unittest.TestCase):
    def test_box_values_match_but_ci_home_and_lookalikes_do_not(self):
        # A stale hard-coded list misses today's machine, while a prefix-only rule overmatches.
        home = str(Path("/") / "home" / "fixture.person")
        runner = str(Path("/") / "home" / "runner")
        host = ".".join(("fixture-node", "local", "invalid"))
        patterns = scanner.host_path_patterns(home, host)
        with tempfile.TemporaryDirectory() as directory:
            document = Path(directory) / "report.txt"
            document.write_text(
                f"path: {home}/report.md\n"
                f"host: {host.upper()}\n"
                "alternate: fixture-node.sample.ts.net\n"
                f"CI: {runner}/work\n"
                f"lookalike: {home}-other/report.md\n"
                f"lookalike: {host}.example\n",
                encoding="utf-8",
            )
            command = ["git", "grep", "--no-index", "--no-color", "-I", "-n", "-i", "-E"]
            for pattern in patterns:
                command.extend(["-e", pattern])
            matched = subprocess.check_output([*command, "--", document.name], cwd=directory, text=True)
        self.assertEqual([line.split(":", 2)[1] for line in matched.splitlines()], ["1", "2", "3"])
        self.assertEqual(scanner.host_path_patterns(runner, ""), [])

    def test_short_local_hostname_keeps_tailnet_coverage(self):
        # Kernel nodenames can be short; switching off DNS must not lose tailnet matches.
        patterns = scanner.host_path_patterns("", "fixture-node")
        matches = subprocess.run(
            ["grep", "-iE", patterns[0]],
            input="FIXTURE-NODE\nfixture-node.sample.ts.net\nfixture-node.example\nfixture-node-other\n",
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(matches.stdout.splitlines(), ["FIXTURE-NODE", "fixture-node.sample.ts.net"])

    def test_count_interprets_git_status_and_does_not_request_content(self):
        # A clean scan is exit 1 from grep; a real scan error must never look clean.
        with patch.object(scanner.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, b"2\n3\n", b"")
            self.assertEqual(scanner.count_findings(Path("."), ["pattern"]), 5)
            command = run.call_args.args[0]
            self.assertIn("-h", command)
            self.assertIn("-c", command)
            self.assertEqual(command[-2:], ["HEAD", "--"])
            run.return_value = subprocess.CompletedProcess([], 1, b"", b"")
            self.assertEqual(scanner.count_findings(Path("."), ["pattern"]), 0)
            run.return_value = subprocess.CompletedProcess([], 128, b"", b"private error details")
            with self.assertRaises(subprocess.CalledProcessError):
                scanner.count_findings(Path("."), ["pattern"])

    def test_positive_count_is_report_only(self):
        # A positive result must not block the report-only job or expose raw matches.
        output = io.StringIO()
        with (
            patch.object(socket, "gethostname", return_value="synthetic.invalid") as local_hostname,
            patch.object(scanner.subprocess, "check_output", side_effect=AssertionError("must not run hostname -f")),
            patch.object(scanner, "count_findings", return_value=7) as scan,
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(scanner.main(), 0)
        local_hostname.assert_called_once_with()
        self.assertEqual(scan.call_args.args[1][-1], scanner.host_path_patterns("", "synthetic.invalid")[0])
        self.assertEqual(output.getvalue(), "Public tree privacy scan: 7 matching text lines (report only).\n")
