"""Phone links feature the product photo without changing grid or desktop geometry."""
import os
from pathlib import Path
import subprocess
import unittest

from hass.content_model import REPO_ROOT


@unittest.skipUnless(os.environ.get('PLAYWRIGHT_MODULE'), 'PLAYWRIGHT_MODULE is not set')
class MobileItemGeometry(unittest.TestCase):
    def test_only_linked_phone_cards_use_full_width_photo_above_title(self):
        script = Path(__file__).with_name('fixtures') / 'shop_mobile_item_geometry.cjs'
        result = subprocess.run(['node', str(script), str(REPO_ROOT / 'storefront-mockup')],
                                capture_output=True, text=True, timeout=80)
        self.assertEqual(result.returncode, 0, result.stderr)
