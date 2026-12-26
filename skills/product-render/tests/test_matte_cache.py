"""Outline cache recovery with synthetic pixels and no model file."""
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import matte  # noqa: E402


def fake_session():
    run = mock.Mock(return_value=[np.full((1, 1, 4, 4), .6, np.float32)])
    return SimpleNamespace(get_inputs=lambda: [SimpleNamespace(name="pixels")], run=run)


class MatteCache(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)
        self.im = Image.new("RGB", (16, 12), "white")
        self.key = hashlib.sha256(self.im.tobytes()).hexdigest()
        self.kept = self.cache / f"{self.key}-{matte.MODEL_SHA[:12]}.png"

    def seed(self, kind):
        if kind == "absent":
            return
        size = (8, 8) if kind == "wrong_size" else self.im.size
        Image.new("L", size, 76).save(self.kept)
        if kind == "truncated":
            data = self.kept.read_bytes()
            # Keep the header and dimensions intact, but cut inside the pixel data.
            self.kept.write_bytes(data[:data.index(b"IDAT") + 5])

    def outline(self):
        return matte.outline(self.im, "fixture.onnx", self.cache, self.key)

    def test_cache_hit_and_recovery(self):
        for kind in ("healthy", "absent", "wrong_size", "truncated"):
            with self.subTest(kind=kind):
                self.kept.unlink(missing_ok=True)
                self.seed(kind)
                stand_in = fake_session()
                level = 76 if kind == "healthy" else 153
                expected = np.full((self.im.height, self.im.width), level / 255, np.float32)
                with mock.patch.object(matte, "session", return_value=stand_in) as session:
                    np.testing.assert_array_equal(self.outline(), expected)
                    np.testing.assert_array_equal(self.outline(), expected)
                if kind == "healthy":
                    session.assert_not_called()
                    stand_in.run.assert_not_called()
                else:
                    session.assert_called_once_with("fixture.onnx")
                    stand_in.run.assert_called_once()

    def test_model_failure_does_not_remove_damaged_entry(self):
        self.seed("truncated")
        previous = self.kept.read_bytes()
        with mock.patch.object(matte, "session", side_effect=OSError("model failed")):
            with self.assertRaisesRegex(OSError, "model failed"):
                self.outline()
        self.assertEqual(self.kept.read_bytes(), previous)

    def test_replace_failure_does_not_remove_damaged_entry(self):
        self.seed("truncated")
        previous = self.kept.read_bytes()
        with mock.patch.object(matte, "session", return_value=fake_session()):
            with mock.patch.object(matte.os, "replace", side_effect=OSError("replace failed")):
                with self.assertRaisesRegex(OSError, "replace failed"):
                    self.outline()
        self.assertEqual(self.kept.read_bytes(), previous)
