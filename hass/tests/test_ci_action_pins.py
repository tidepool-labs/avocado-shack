"""The check workflow uses reviewed commits for external actions."""
from pathlib import Path
import re
import unittest

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/check.yml"


class CheckActionPins(unittest.TestCase):
    def test_external_steps_are_pinned_to_full_commit_ids(self):
        external = 0
        for number, line in enumerate(WORKFLOW.read_text(encoding="utf-8").splitlines(), 1):
            match = re.fullmatch(r"""\s*(?:-\s+)?["']?uses["']?\s*:\s*(.*?)\s*""", line)
            if not match:
                continue
            target = match[1].partition("#")[0].strip().strip("'\"")
            if target.startswith("./"):
                continue
            external += 1
            with self.subTest(line=number):
                self.assertRegex(target, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
        self.assertGreater(external, 0, "the check workflow must exercise this test")


if __name__ == "__main__":
    unittest.main()
