"""The render skill's checks must catch the faults they exist for. No model file needed: the outline is given.

Run: python3 -B -m unittest discover -s skills/product-render/tests   (needs numpy, opencv-python-headless, Pillow)
"""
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
import checks  # noqa: E402
import matte  # noqa: E402
import render  # noqa: E402

ST = render.load_style()
PAGE = np.array(ST["page_rgb"], np.float32)
BOX = (330, 200, 670, 860)


def photo(orange=False):
    """A printed box on grey-white paper that gets darker to one side, with its own cast shadow."""
    n = 1000
    im = Image.fromarray(np.dstack([np.tile(np.linspace(236, 214, n), (n, 1))] * 3).astype(np.uint8), "RGB")
    shade = Image.new("L", im.size, 0)
    ImageDraw.Draw(shade).ellipse((300, 830, 760, 890), fill=90)
    im.paste((120, 118, 112), mask=Image.fromarray(cv2.GaussianBlur(np.asarray(shade), (0, 0), 14)))
    d = ImageDraw.Draw(im)
    d.rectangle(BOX, fill=(178, 52, 40))
    for i in range(9):
        d.text((360, 260 + i * 60), f"NET WT 12 OZ ({340 + i} g) ORGANIC", fill=(250, 244, 230), font_size=16)
    if orange:
        d.ellipse((690, 700, 850, 860), fill=(238, 140, 30))
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


def outline(im, *_):
    m = Image.new("L", im.size, 0)
    ImageDraw.Draw(m).rectangle(BOX, fill=255)
    return cv2.GaussianBlur(np.asarray(m, np.float32) / 255, (0, 0), 1)


def run(data, style=ST):
    """(webp, manifest, what the checks were given)."""
    seen = {}
    real = checks.measure

    def spy(webp, *rest):
        seen["rest"] = rest
        return real(webp, *rest)

    with mock.patch.object(matte, "outline", outline), mock.patch.object(matte, "model_sha", lambda p: "0"), mock.patch.object(checks, "measure", spy):
        webp, note = render.render(data, style, "none")
    return webp, note, seen["rest"]


def changed(webp, edit):
    im = Image.open(io.BytesIO(webp)).convert("RGBA")
    edit(im)
    b = io.BytesIO()
    im.save(b, "WEBP", lossless=True, exact=True)
    return b.getvalue()


class ProductRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = photo()
        cls.webp, cls.note, cls.rest = run(cls.data)

    def verdict(self, webp):
        return checks.fails(checks.measure(webp, *self.rest), ST)

    def test_good_photo_passes_and_leaves_the_frame_bare(self):
        self.assertEqual(self.note["fails"], [])
        self.assertEqual({k: v for k, v in self.note["checks"].items() if k.startswith("frame_edge")},
                         {"frame_edge": 0, "frame_edge_180": 0, "frame_edge_390": 0, "frame_edge_430": 0})

    def test_same_photo_same_bytes(self):
        self.assertEqual(run(self.data)[0], self.webp)

    def test_changed_print_is_caught(self):
        (k, _, x), (_, _, y) = self.note["transform"]
        spot = [round(v) for v in (355 * k + x, 255 * k + y, 640 * k + x, 345 * k + y)]
        bad = changed(self.webp, lambda im: im.paste((178, 52, 40, 255), tuple(spot)))
        self.assertIn("fine print differs from the photo", self.verdict(bad))

    def test_changed_colour_is_caught(self):
        def redden(im):
            r, g, b, a = im.split()
            im.paste(Image.merge("RGBA", (r, g.point(lambda v: min(255, v + 45)), b, a)))
        self.assertIn("the product's colour differs from the photo", self.verdict(changed(self.webp, redden)))

    def test_a_visible_photo_box_is_caught(self):
        def tint(im):
            sheet = Image.new("RGBA", im.size, (240, 236, 226, 255))
            im.paste(Image.alpha_composite(sheet, im))
        self.assertIn("the picture's edge shows against the page colour", self.verdict(changed(self.webp, tint)))

    def test_an_added_shadow_is_caught(self):
        def band(im):
            foot = Image.new("RGBA", im.size, (0, 0, 0, 0))
            low = np.nonzero(np.asarray(im)[..., 3] > 200)[0].max()
            ImageDraw.Draw(foot).rectangle((330, int(low), 750, int(low) + 14), fill=(62, 46, 30, 140))
            im.paste(Image.alpha_composite(foot, im))
        self.assertIn("something dark was added under the product", self.verdict(changed(self.webp, band)))

    def test_goods_the_outline_missed_are_kept(self):
        webp, note, _ = run(photo(orange=True))
        (k, _, x), (_, _, y) = note["transform"]
        r, g, b = checks.on_page(webp, ST["page_rgb"])[round(780 * k + y), round(770 * k + x)]
        self.assertTrue(r > 200 and b < 90, (r, g, b))
        self.assertEqual(note["fails"], [])

    def test_a_part_cut_away_is_caught(self):
        with mock.patch.object(render, "missed", lambda rgb, mask: mask):
            self.assertIn("a part of the product was cut away", run(photo(orange=True))[1]["fails"])

    def test_on_a_busy_background_only_the_goods_stay(self):
        # Bug: a real photo from the shop kept wall and counter round the pack, and every check passed.
        rng = np.random.default_rng(7)
        im = np.asarray(Image.open(io.BytesIO(photo())), np.uint8).copy()
        goods = np.zeros(im.shape[:2], bool)
        goods[BOX[1]:BOX[3] + 1, BOX[0]:BOX[2] + 1] = True
        wall = cv2.resize(rng.integers(40, 250, (40, 40, 3), np.uint8), (1000, 1000), interpolation=cv2.INTER_LINEAR)
        b = io.BytesIO()
        Image.fromarray(np.where(goods[..., None], im, wall).astype(np.uint8)).save(b, "PNG")
        webp, note, rest = run(b.getvalue())
        self.assertEqual(note["background"], "busy")
        seen = np.abs(checks.on_page(webp, ST["page_rgb"]) - PAGE).max(2)
        far = cv2.dilate((rest[1] > .5).astype(np.uint8), np.ones((9, 9), np.uint8)) == 0
        self.assertLessEqual(seen[far].max(), 1)
        edge = (rest[1] > .3) & (rest[1] < .9)      # the soft edge has the pack's own red, not the wall's colours
        colour = np.asarray(Image.open(io.BytesIO(webp)).convert("RGBA"), np.float32)[..., :3][edge]
        self.assertLess(np.abs(np.median(colour, 0) - (178, 52, 40)).max(), 25)

    def test_goods_that_run_out_of_the_photo_are_held(self):
        # Bug: a bottle with half a neighbour at the photo's edge, and a carton cut off at the side, passed every check.
        with self.assertRaisesRegex(render.Held, "runs out of the photo"):
            beside = lambda im, *_: np.maximum(outline(im), np.float32(np.arange(im.width)[None] > im.width - 90) * np.float32(np.arange(im.height)[:, None] > 500))  # noqa: E731
            with mock.patch.object(matte, "outline", beside), mock.patch.object(matte, "model_sha", lambda p: "0"):
                render.render(photo(), ST, "model")

    def test_plain_paper_is_recognised(self):
        self.assertEqual(run(photo())[1]["background"], "plain")

    def test_a_held_photo_leaves_no_picture(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            Image.new("RGB", (300, 300), "white").save(d / "small.png")
            (d / "out").mkdir()
            (d / "out/small.webp").write_bytes(b"old")
            (d / "model").write_bytes(b"")
            self.assertEqual(render.main(["--out", str(d / "out"), "--model", str(d / "model"), "--cache", "", str(d / "small.png")]), 1)
            self.assertFalse((d / "out/small.webp").exists())
            self.assertEqual(json.loads((d / "out/small.json").read_text())["result"], "held")


if __name__ == "__main__":
    unittest.main()
