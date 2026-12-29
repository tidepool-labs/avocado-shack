"""Studio pictures: a kept master always gives the same shop picture, whole and well placed. No model file needed: the model's outline is given.

Run: python3 -B -m unittest discover -s skills/product-render/tests   (needs numpy, opencv-python-headless, Pillow)
"""
import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import matte  # noqa: E402
import studio  # noqa: E402

ST = studio.load_style()
BOX, BAR = (560, 220, 1240, 1620), (200, 560, 1600, 1180)


def master(box):
    """A printed pack on a plain studio ground with a soft shadow under it."""
    im = Image.new("RGB", (1800, 1800), (244, 240, 231))
    shade = Image.new("L", im.size, 0)
    ImageDraw.Draw(shade).ellipse((box[0] - 18, box[3] - 25, box[2] + 18, box[3] + 40), fill=70)
    im.paste((150, 142, 130), mask=Image.fromarray(cv2.GaussianBlur(np.asarray(shade), (0, 0), 20)))
    d = ImageDraw.Draw(im)
    d.rectangle(box, fill=(178, 52, 40))
    for y in range(box[1] + 90, box[3] - 160, 110):
        d.text((box[0] + 60, y), f"NET WT 12 OZ ({y} g) ORGANIC", fill=(250, 244, 230), font_size=34)
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


def model(box, bite=0):
    """The outline model's answer; ``bite``: so many px of the pack's foot are lost, as with 181 and 185."""
    def outline(im, *_):
        m = Image.new("L", im.size, 0)
        ImageDraw.Draw(m).rectangle((*box[:3], box[3] - bite), fill=255)
        return cv2.GaussianBlur(np.asarray(m, np.float32) / 255, (0, 0), 1)
    return mock.patch.object(matte, "outline", outline)


def body(webp):
    """(top, foot, height) of the pack in the picture, as shares."""
    ys = np.nonzero((np.asarray(Image.open(io.BytesIO(webp)).convert("RGBA"))[..., 3] > 200).any(1))[0]
    return ys.min() / 1080, (ys.max() + 1) / 1080, (ys.max() + 1 - ys.min()) / 1080


class Studio(unittest.TestCase):
    def test_a_foot_the_model_cut_away_comes_back(self):
        with model(BOX):
            whole, note = studio.finish(master(BOX), ST, "none")
        self.assertEqual((note["fails"], note["outline_from"]), ([], "model"))
        with model(BOX, bite=110):
            mended, note = studio.finish(master(BOX), ST, "none")
        self.assertEqual((note["fails"], note["outline_from"]), ([], "ground"))
        for a, b in zip(body(whole), body(mended)):
            self.assertAlmostEqual(a, b, delta=.006)

    def test_low_packs_stand_together_above_the_line_of_the_tall_ones(self):
        """A bar on the jars' line leaves half its tile empty above it."""
        feet = {}
        for name, box in (("bar", BAR), ("flat", (200, 760, 1600, 1180)), ("tall", BOX)):
            with model(box):
                feet[name] = body(studio.finish(master(box), ST, "none")[0])[1]
        self.assertAlmostEqual(feet["bar"], ST["frame"]["low"], delta=.004)
        self.assertAlmostEqual(feet["flat"], feet["bar"], delta=.004)
        self.assertGreater(feet["tall"], feet["bar"] + .08)

    def test_bare_ground_under_a_round_clear_corner_goes(self):
        def box(im, *_):
            m = Image.new("L", im.size, 0)
            ImageDraw.Draw(m).rectangle(BOX, fill=255)      # the outline squares the corner off
            return cv2.GaussianBlur(np.asarray(m, np.float32) / 255, (0, 0), 1)
        im = Image.new("RGB", (1800, 1800), (244, 240, 231))
        ImageDraw.Draw(im).rounded_rectangle(BOX, 60, fill=(120, 150, 110))
        b = io.BytesIO()
        im.save(b, "PNG")
        with mock.patch.object(matte, "outline", box):
            square, round_ = (np.asarray(Image.open(io.BytesIO(studio.finish(b.getvalue(), ST, "none", clear=c)[0])).convert("RGBA")).astype(int) for c in (False, True))
        pale = lambda a: int(((a[..., 3] > 242) & (a[..., :3].min(2) > 215)).sum())  # noqa: E731
        self.assertGreater(pale(square), 200)
        self.assertLess(pale(round_), pale(square) * .6)      # the upper corners are not its business

    def test_loose_goods_keep_the_models_outline(self):
        """The ground's outline would fetch back what the model left out: right for a pack's foot, wrong for shadow between roots."""
        with model(BOX, bite=110):
            _, note = studio.finish(master(BOX), ST, "none", loose=True)
        self.assertEqual(note["outline_from"], "model")

    def test_width_corrects_the_proportion_and_names_the_kept_master(self):
        def ratio(webp):
            a = np.asarray(Image.open(io.BytesIO(webp)).convert("RGBA"))[..., 3] > 200
            return np.ptp(np.nonzero(a.any(0))[0]) / np.ptp(np.nonzero(a.any(1))[0])
        outline = lambda im, *_: cv2.GaussianBlur((np.asarray(im.convert("RGB"), np.float32)[..., 1] < 100).astype(np.float32), (0, 0), 1)  # noqa: E731
        plain = Image.new("RGB", (1800, 1800), (244, 240, 231))
        ImageDraw.Draw(plain).rectangle(BOX, fill=(178, 52, 40))
        b = io.BytesIO()
        plain.save(b, "PNG")
        with mock.patch.object(matte, "outline", outline):
            as_is, wider = (studio.finish(b.getvalue(), ST, "none", width=w) for w in (1.0, 1.1))
        self.assertAlmostEqual(ratio(wider[0]) / ratio(as_is[0]), 1.1, delta=.01)
        self.assertEqual(wider[1]["master_sha256"], hashlib.sha256(b.getvalue()).hexdigest())

    def test_the_larger_of_two_sizes_looks_larger(self):
        with model(BAR):
            small, large = (body(studio.finish(master(BAR), ST | {"frame": ST["frame"] | {"widest": 2}}, "none", None, s)[0])[2] for s in (.94, 1.1))
        self.assertAlmostEqual(large / small, 1.1 / .94, delta=.02)

    def test_same_master_same_bytes_and_another_master_is_refused(self):
        with tempfile.TemporaryDirectory() as t, model(BOX), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            t = Path(t)
            (t / "m.png").write_bytes(master(BOX))
            lock = {"products": {"pack": {"master": str(t / "m.png"), "master_sha256": hashlib.sha256(master(BOX)).hexdigest()}}}
            (t / "lock.json").write_text(json.dumps(lock))
            run = lambda out: studio.main(["--out", str(t / out), "--lock", str(t / "lock.json"), "--model", str(t / "m.png")])  # noqa: E731
            self.assertEqual((run("a"), run("b")), (0, 0))
            self.assertEqual((t / "a/pack.webp").read_bytes(), (t / "b/pack.webp").read_bytes())
            with studio.release.only_writer(t / "a"):      # another run is writing there
                self.assertEqual(run("a"), 2)
            (t / "m.png").write_bytes(master(BAR))
            self.assertEqual(run("c"), 2)
            self.assertFalse((t / "c").exists())


if __name__ == "__main__":
    unittest.main()
