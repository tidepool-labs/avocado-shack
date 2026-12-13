"""CI guard: the pinned Pillow is installed and can do what the house-style picture code needs.

Self-contained (no repo imports). It fails, not skips, when Pillow is missing, so a CI job that
lost the install step goes red instead of silently skipping every picture test.

Run: python3 -m unittest discover -s tests -p test_pillow_ci.py -v
"""
import os
import re
import tempfile
import unittest
from pathlib import Path

from PIL import Image  # ImportError here is the intended failure when Pillow is missing

ROOT = Path(__file__).resolve().parent.parent
# Pillow 13.0.0 is the first release outside the decoder advisories that reach the photo path
# (house_style.open_image opens sent photos with no format limit), e.g. GHSA-8g5g-8vmr-9782 (JPEG),
# GHSA-5x8w-8jj5-q52h (FlashPix) and GHSA-v9pv-5gc8-w2m6 (multi-frame); all are fixed in 13.0.0.
ADVISORY_FLOOR = (13, 0, 0)


def _version(text):
    return tuple(int(part) for part in text.split("."))


class PillowPinTest(unittest.TestCase):
    def test_ci_and_host_pins_agree_and_clear_the_advisories(self):
        ci = re.search(r'^  PILLOW_VERSION: "([0-9.]+)"$', (ROOT / ".github/workflows/check.yml").read_text(), re.M)
        host = re.search(r'pip install --only-binary=:all: "Pillow==([0-9.]+)"',
                         (ROOT / "docs/hass/PILLOW-HOST.md").read_text())
        if ci is None or host is None:
            self.fail(f"pin not found: check.yml={ci is not None} PILLOW-HOST.md={host is not None}")
        self.assertEqual(ci.group(1), host.group(1))
        self.assertGreaterEqual(_version(ci.group(1)), ADVISORY_FLOOR)


class PillowCiTest(unittest.TestCase):
    def test_pinned_version(self):
        want = os.environ.get("PILLOW_VERSION")  # set by check.yml; unset on a plain local run
        if want:
            import PIL
            self.assertEqual(PIL.__version__, want)

    def test_resize_and_save_jpeg(self):
        img = Image.new("RGB", (40, 30), (254, 248, 236))
        img = img.resize((20, 20), Image.Resampling.LANCZOS)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "probe.jpg")
            img.save(path, format="JPEG", quality=84)
            with Image.open(path) as back:
                back.load()
                self.assertEqual(back.size, (20, 20))
                self.assertEqual(back.format, "JPEG")
                self.assertEqual(back.mode, "RGB")


if __name__ == "__main__":
    unittest.main()
