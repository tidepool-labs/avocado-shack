"""Run the shelf browser contract with HASS_ROUND4_PREVIEW_URL set to a loopback render."""

import os
import subprocess
import unittest

from hass.content_model import REPO_ROOT


class RoundFourControlsBrowserTests(unittest.TestCase):
    def test_pictured_shelf_controls_and_navigation(self):
        preview = os.environ.get("HASS_ROUND4_PREVIEW_URL")
        if not preview:
            self.skipTest("HASS_ROUND4_PREVIEW_URL is unset; the private round-four render is required")

        script = REPO_ROOT / "storefront-designs/shelf/round4-controls-qa.cjs"
        result = subprocess.run(["node", str(script), preview], cwd=REPO_ROOT, capture_output=True,
                                text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
