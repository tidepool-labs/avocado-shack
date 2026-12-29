"""Making a studio master: what may be kept, what is refused, and the true width from the print. No model: the picture and both readers are played.

Run: python3 -B -m unittest discover -s skills/product-render/tests   (needs numpy, opencv-python-headless, Pillow)
"""
import io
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
import studio_master as sm  # noqa: E402

BOX = (560, 260, 1240, 1600)
WORDS = {"lines": ["LINN'S", "NET WT 10 oz"], "unreadable": ["the line under the seal"], "quantity": "NET WT 10 oz", "quantity_clear": True, "small": [[.2, .3, .5, .35]]}
FINE = {"words_true": True, "same_product": True, "content_true": True, "type_true": True, "whole": True, "upright": True, "mark": 8.5, "faults": []}


def label(w, h):
    im = Image.new("RGB", (w, h), (178, 52, 40))
    d, rng = ImageDraw.Draw(im), np.random.default_rng(4)
    for n, y in enumerate(range(30, h - 60, 58)):
        d.text((30 + int(rng.integers(0, 60)), y), f"{n} NET WT {n * 37 % 91} oz {'ORGANIC FIG'[n % 5:]} {n * 7919 % 9973}", fill=(250, 244, 230), font_size=int(rng.integers(26, 46)))
    return im


def drawn(box=BOX):
    im = Image.new("RGB", (1800, 1800), (244, 240, 231))
    im.paste(label(680, 1340).resize((box[2] - box[0], box[3] - box[1]), Image.Resampling.LANCZOS), box[:2])
    return sm.png(im)


def outline(im, *_):
    a = np.asarray(im.convert("RGB"), np.float32)
    k = cv2.morphologyEx(np.uint8(a[..., 2] < 200), cv2.MORPH_CLOSE, np.ones((61, 61), np.uint8))
    return cv2.GaussianBlur(k.astype(np.float32), (0, 0), 1)


def shop_photo(path, f35=26):
    """The label's flat front (0.68 x 1.34) photographed from above and from the side, with the lens in the photo's data."""
    w, h, f = 2400, 3200, f35 / 36 * 3200
    turn = cv2.Rodrigues(np.float64([.42, 0, 0]))[0] @ cv2.Rodrigues(np.float64([0, .25, .03]))[0]
    corners = np.float64([[-.34, -.67, 0], [.34, -.67, 0], [.34, .67, 0], [-.34, .67, 0]]) @ turn.T + [0, 0, 2.0]
    at = np.float32([[f * x / z + w / 2, f * y / z + h / 2] for x, y, z in corners])
    m = cv2.getPerspectiveTransform(np.float32([[0, 0], [680, 0], [680, 1340], [0, 1340]]), at)
    im = Image.fromarray(cv2.warpPerspective(np.asarray(label(680, 1340)), m, (w, h), flags=cv2.INTER_AREA, borderValue=(90, 80, 70)))
    ex = Image.Exif()
    ex.get_ifd(0x8769)[0xA405] = f35
    im.save(path, quality=95, exif=ex)
    l, t, r, b = *at.min(0), *at.max(0)
    return [float(l / w), float(t / h), float(r / w), float(b / h)]


class Master(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name)
        self.job = {"name": "jam", "product": "Fig preserves", "photo": str(self.dir / "shop.jpg"), "box": shop_photo(self.dir / "shop.jpg")}
        p = mock.patch.object(matte, "outline", outline)
        p.start()
        self.addCleanup(p.stop)
        self.prompts, self.asked = [], []

    def make(self, words=WORDS, check=lambda n: FINE, unseen=lambda n: [], picture=drawn, tries=3):
        def draw(prompt, pictures, form):
            self.prompts.append(prompt)
            self.aid = Image.open(io.BytesIO(pictures[1])).size
            return picture()

        def read(question, pictures, form):
            kind = "words" if form is sm.WORDS_FORM else "check" if form is sm.CHECK_FORM else "unseen"
            self.asked.append(kind)
            n = self.asked.count(kind)
            return words if kind == "words" else check(n) if kind == "check" else {"invented": unseen(n)}
        return sm.make(self.job, draw, read, self.dir / "work", "none", None, tries)

    def test_a_quantity_nobody_can_read_means_no_picture(self):
        r = self.make(words=WORDS | {"quantity": "NET WT ? OZ", "quantity_clear": False})
        self.assertEqual((r["result"], self.prompts), ("held", []))
        self.assertIn("quantity", r["why"])

    def test_a_refused_try_is_made_again_with_its_faults_and_the_good_one_is_kept_for_good(self):
        wrong = FINE | {"words_true": False, "faults": ["the weight says 11 oz, the photo 10 oz"]}
        r = self.make(check=lambda n: wrong if n == 1 else FINE)
        self.assertEqual((r["result"], len(r["tries"])), ("kept", 2))
        self.assertEqual(self.aid[0], 1040)      # the small places enlarged, not the photo again
        self.assertNotIn("11 oz", self.prompts[0])
        self.assertIn("11 oz", self.prompts[1])
        before = (self.dir / "work/jam/master.png").read_bytes()
        self.assertEqual(sm.sha(before), r["lock"]["master_sha256"])
        self.assertEqual(self.make()["lock"], r["lock"])
        self.assertEqual((len(self.prompts), (self.dir / "work/jam/master.png").read_bytes()), (2, before))

    def test_a_pack_that_looks_fuller_than_in_the_photo_is_refused_whatever_the_mark(self):
        """A clear box of greens: the image model fills the gaps between the stems, all else is right."""
        r = self.make(check=lambda n: FINE | {"content_true": False, "faults": ["more leaves left of the label"]}, tries=2)
        self.assertEqual((r["result"], len(r["tries"])), ("held", 2))
        self.assertIn("more leaves left of the label", self.prompts[1])
        self.assertFalse((self.dir / "work/jam/master.png").exists())

    def test_a_line_in_another_typeface_is_refused_whatever_the_mark(self):
        """Every word is right, but the plain letters of the package came back with serifs: a false label."""
        r = self.make(check=lambda n: FINE | {"type_true": False, "faults": ["product name in serif letters"]}, tries=2)
        self.assertEqual((r["result"], len(r["tries"])), ("held", 2))
        self.assertIn("product name in serif letters", self.prompts[1])
        self.assertFalse((self.dir / "work/jam/master.png").exists())

    def test_print_no_photo_shows_is_refused_whatever_the_mark(self):
        r = self.make(unseen=lambda n: ["CALIFORNIA under the seal"], tries=2)
        self.assertEqual((r["result"], len(r["tries"])), ("held", 2))
        self.assertFalse((self.dir / "work/jam/master.png").exists())
        self.assertIn("CALIFORNIA", self.prompts[1])

    def test_the_width_comes_from_the_print_of_a_slanted_photo(self):
        r = self.make(picture=lambda: drawn((526, 260, 1274, 1600)))      # drawn 10 percent too wide
        self.assertEqual((r["result"], r["width_measured"]), ("kept", True))
        self.assertAlmostEqual(r["lock"]["width"], 1 / 1.1, delta=.012)
        with Image.open(self.job["photo"]) as photo:
            self.assertIsNone(sm.print_width(photo, Image.open(io.BytesIO(drawn())), None))      # no lens data: not measured, never guessed

    def test_a_round_pack_is_not_measured_as_a_flat_one(self):
        self.job["round"] = True
        r = self.make(picture=lambda: drawn((526, 260, 1274, 1600)))
        self.assertEqual((r["width_measured"], r["lock"]["width"]), (False, 1.0))

    def test_another_photo_does_not_take_over_old_work(self):
        self.make(check=lambda n: FINE | {"mark": 5}, tries=1)
        self.job["box"] = [.1, .1, .9, .9]
        with self.assertRaises(ValueError):
            self.make()


    def test_a_second_run_for_the_same_product_is_refused_while_the_first_draws(self):
        """Two runs that both see no record would each keep a master of their own."""
        second = []

        def picture():
            if not second:
                second.append("tried")
                with self.assertRaises(BlockingIOError):
                    self.make()
            return drawn()
        r = self.make(picture=picture)
        self.assertEqual((second, r["result"]), (["tried"], "kept"))
        self.assertEqual(sm.sha((self.dir / "work/jam/master.png").read_bytes()), r["lock"]["master_sha256"])
        self.assertEqual(self.make(), r)      # afterwards the kept one, nothing drawn


if __name__ == "__main__":
    unittest.main()
