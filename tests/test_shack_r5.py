"""Run the private preview's date and rotation contracts in ordinary CI."""

from pathlib import Path
import subprocess
import unittest


class ShackDisplayTests(unittest.TestCase):
    def test_preview_rotation(self):
        root = Path(__file__).resolve().parents[1]
        source = root / "storefront-designs/shack-r5"
        result = subprocess.run(["node", "--test", str(source / "display.test.cjs")],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
