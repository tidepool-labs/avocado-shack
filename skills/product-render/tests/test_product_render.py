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
from PIL import Image, ImageDraw, PngImagePlugin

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


def shelf_pair(changed=False):
    """(picture, photo, goods) in grey: the same weakly printed pack, on the page in one and before a dark shelf in the other."""
    rng = np.random.default_rng(7)
    inside = np.zeros((600, 600), bool)
    inside[100:500, 200:400] = True
    pack = 170 + 14 * np.sign(cv2.GaussianBlur(rng.normal(0, 1, (600, 600)).astype(np.float32), (0, 0), 3))
    other = 170 + 14 * np.sign(cv2.GaussianBlur(rng.normal(0, 1, (600, 600)).astype(np.float32), (0, 0), 3))
    shelf = np.where(np.arange(600)[None] % 90 < 45, 30, 90).astype(np.float32) * np.ones((600, 1), np.float32)
    shown = pack.copy()
    if changed:      # other print in a strip right at the outline
        shown[150:450, 202:230] = other[150:450, 202:230]
    return np.where(inside, shown, 240).astype(np.float32), np.where(inside, pack, shelf).astype(np.float32), inside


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

    def test_a_known_screen_capture_cannot_supply_the_picture_of_a_new_listing(self):
        # Same good pack pixels, even after the file has been renamed.
        for kind, mark in (("PNG", "Screenshot"), ("PNG", " Screen Shot "), ("JPEG", "ScreenCapture")):
            with self.subTest(kind=kind, mark=mark):
                b = io.BytesIO()
                im = Image.open(io.BytesIO(self.data))
                if kind == "PNG":
                    info = PngImagePlugin.PngInfo()
                    info.add_text("Software", mark)
                    im.save(b, kind, pnginfo=info)
                else:
                    exif = Image.Exif()
                    exif[305] = mark
                    im.save(b, kind, exif=exif)
                with self.assertRaisesRegex(render.Held, "screenshot"):
                    run(b.getvalue())
        info = PngImagePlugin.PngInfo()
        info.add_text("Software", "Photo editor")
        info.add_text("Comment", "screenshot")
        b = io.BytesIO()
        Image.open(io.BytesIO(self.data)).save(b, "PNG", pnginfo=info)
        self.assertEqual(run(b.getvalue())[0], self.webp)

    def test_phone_controls_on_a_renamed_screenshot_with_no_metadata(self):
        for light in (True, False):
            paper, ink = ("#d5e4ef", "#151515") if light else ("#171717", "white")
            for omit in ("", "time", "battery", "swipe"):
                with self.subTest(light=light, omit=omit):
                    im = Image.new("RGB", (1170, 2532), paper)
                    im.paste(Image.open(io.BytesIO(self.data)), (85, 766))
                    draw = ImageDraw.Draw(im)
                    if omit != "time":
                        draw.text((100, 44), "9:30", fill=ink, font_size=38)
                    if omit != "battery":
                        draw.rounded_rectangle((992, 53, 1072, 82), radius=7, outline=ink, width=3)
                    if omit != "swipe":
                        draw.rounded_rectangle((388, 2486, 782, 2500), radius=7, fill=ink)
                    b = io.BytesIO()
                    im.resize((900, 1948)).save(b, "JPEG", quality=85)
                    if omit:
                        self.assertEqual(render.open_photo(b.getvalue()).size, (900, 1948))
                    else:
                        with self.assertRaisesRegex(render.Held, "screenshot"):
                            render.open_photo(b.getvalue())

    def test_a_screenshot_name_holds_even_with_no_metadata_and_no_stale_output(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = root / "Screen Shot 2026-12-26 at 09.30.00.png"
            source.write_bytes(self.data)
            stale = source.with_suffix(".webp")
            stale.write_bytes(b"older picture")
            with mock.patch.object(render, "render", return_value=(self.webp, self.note)) as draw, mock.patch("builtins.print"):
                code = render.main(["--out", d, "--model", str(source), str(source)])
            self.assertEqual(code, 1)
            draw.assert_not_called()
            self.assertFalse(stale.exists())
            self.assertIn("screenshot", json.loads(source.with_suffix(".json").read_text())["fails"][0])

    def test_an_outline_the_model_guessed_on_one_side_is_held(self):
        """A cracker box lost its lower right corner in front of a shelf: 3.8 px soft. Six good packs had 1.9 at most."""
        box = np.zeros((600, 600), np.float32)
        box[100:500, 150:450] = 1
        firm = cv2.GaussianBlur(box, (0, 0), 1)
        guessed = np.where(np.arange(600)[None] > 380, cv2.GaussianBlur(box, (0, 0), 9), firm)
        self.assertLess(checks.outline(firm)[0], ST["limits"]["outline_width"])
        self.assertGreater(checks.outline(guessed)[0], ST["limits"]["outline_width"])
        self.assertLess(ST["limits"]["outline_width"], 3.8)

    def test_a_shelf_behind_the_goods_is_not_changed_print_but_other_print_at_the_outline_is(self):
        self.assertGreater(checks.detail(*shelf_pair()), .99)
        self.assertLess(checks.detail(*shelf_pair(changed=True)), ST["limits"]["label_detail"])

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

    def inside(self, name, edit, data=None):
        """The verdict when one step of the renderer itself goes wrong."""
        real = getattr(render, name)
        with mock.patch.object(render, name, lambda *a: edit(real(*a))):
            return run(data or self.data)[1]["fails"]

    def test_a_colour_change_made_by_the_renderer_is_caught(self):
        # Bug (review of #862): the picture was compared with the photo after the renderer's own changes, so these passed.
        colour, light = "the product's colour differs from the photo", "the product is much lighter or darker than in the photo"
        self.assertIn(colour, self.inside("sharpen", lambda col: np.clip(col * np.float32([1.0, 1.0, .85]), 0, 255)))
        self.assertIn(light, self.inside("sharpen", lambda col: np.clip(col * .7, 0, 255)))

        def one_corner(col):
            col = col.copy()
            col[:540, :540] = np.clip(col[:540, :540] + np.float32([-40, 25, 25]), 0, 255)
            return col
        self.assertIn(colour, self.inside("sharpen", one_corner))

    def test_print_the_renderer_wiped_is_caught(self):
        def wipe(col):
            return np.where(np.abs(col.mean(2) - col.mean(2).max())[..., None] < 60, np.float32([178, 52, 40]), col)      # pale letters painted over
        self.assertIn("fine print differs from the photo", self.inside("sharpen", wipe))

    def test_print_outside_the_outline_is_caught(self):
        # Words on a clear lid: the outline model takes the box only, the picture would lose the words.
        im = Image.open(io.BytesIO(self.data))
        d = ImageDraw.Draw(im)
        for i in range(4):
            d.text((740, 300 + i * 40), "KEEP COLD", fill=(30, 40, 60), font_size=26)
        b = io.BytesIO()
        im.save(b, "PNG")
        self.assertIn("a part of the product was cut away", run(b.getvalue())[1]["fails"])

    def test_a_piece_of_the_outline_that_is_not_shown_is_caught(self):
        def bite(mask):
            mask = mask.copy()
            mask[700:, 330:520] = 0
            return mask
        self.assertIn("a part of the product was cut away", self.inside("tidy", bite))

    def test_light_far_from_the_page_is_left_alone(self):
        # Paper that is much darker or tinted would need a big change of the pack's own colours: then the photo keeps its light.
        for tint in ((.62, .62, .62), (1.0, .93, .78)):
            im = np.asarray(Image.open(io.BytesIO(self.data)), np.float32) * np.float32(tint)
            b = io.BytesIO()
            Image.fromarray(im.astype(np.uint8)).save(b, "PNG")
            note = run(b.getvalue())[1]
            self.assertEqual(note["background"], "busy", tint)
            self.assertLess(note["checks"]["light_change"], .02)

    def test_full_and_slim_goods_look_equally_large(self):
        # Bug (Graham, 12-22): at one length for all, baskets of berries looked huge and spread-out avocados small.
        size = {}
        for name, box in (("slim", (420, 100, 580, 900)), ("square", (190, 190, 810, 810)), ("wide", (150, 380, 850, 700))):
            a = np.zeros((1000, 1000), np.float32)
            a[box[1]:box[3], box[0]:box[2]] = 1
            _, al, _, _ = render.fit(np.full((1000, 1000, 3), 200, np.float32), a, (box[0], box[2], box[1], box[3]), {**ST, "busy": True})
            ys, xs = np.nonzero(al > .5)
            size[name] = max(np.ptp(xs), np.ptp(ys)) / 1080, float(np.sqrt((al > .5).mean()))
        self.assertAlmostEqual(size["square"][1], ST["frame"]["look"], delta=.01)
        self.assertAlmostEqual(size["slim"][0], ST["frame"]["tallest"], delta=.01)
        self.assertLess(size["square"][0], size["wide"][0])

    def test_the_photos_shadow_stays_close(self):
        shown = np.asarray(Image.open(io.BytesIO(self.webp)).convert("RGBA"))[..., 3]
        goods = cv2.morphologyEx((shown > 250).astype(np.uint8), cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
        away = cv2.distanceTransform(1 - goods, cv2.DIST_L2, 5)
        self.assertGreater(shown[(away > 3) & (away < 8)].max(), 20)      # there is one
        self.assertLessEqual(shown[away > ST["near"]["fade"] + 4].max(), 2)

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

    def test_a_deep_shadow_is_not_taken_for_goods(self):
        # Bug (Graham, 12-22: the watermelon's shadow is smudgy): a dark shadow was kept whole as if it were a second product.
        im = np.asarray(Image.open(io.BytesIO(self.data)), np.float32)
        dark = np.zeros(im.shape[:2], np.float32)
        dark[800:900, 640:900] = 1
        dark = cv2.GaussianBlur(dark, (0, 0), 16)[..., None] * .68
        goods = np.zeros(im.shape[:2], bool)
        goods[BOX[1]:BOX[3] + 1, BOX[0]:BOX[2] + 1] = True
        b = io.BytesIO()
        Image.fromarray(np.where(goods[..., None], im, im * (1 - dark)).astype(np.uint8)).save(b, "PNG")
        webp, note, _ = run(b.getvalue())
        (k, _, x), (_, _, y) = note["transform"]
        shown = np.asarray(Image.open(io.BytesIO(webp)).convert("RGBA"))[..., 3]
        self.assertEqual(note["fails"], [])
        self.assertLess(shown[round(850 * k + y), round(780 * k + x)], 3)

    def test_a_shiny_line_close_to_the_goods_is_no_clear_pack(self):
        # Bug: a pouch's silver seam counted as a plastic rim, and the grey ground round the pouch was kept.
        def lines(gap):
            seen = np.full((1080, 1080, 3), 225, np.float32)
            al = np.zeros((1080, 1080), np.float32)
            al[300:800, 300:800] = 1
            for i, v in enumerate((130, 130, 255, 255, 130, 130)):      # dark, bright, dark: how a moulded edge shines
                seen[350:750, 800 + gap + i] = v
            return float(render.clear_parts(seen, al, PAGE, ST)[350:750, 805:830].mean())
        self.assertEqual(lines(6), 0)
        self.assertGreater(lines(40), .02)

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
        goods = np.asarray(Image.open(io.BytesIO(webp)).convert("RGBA"), np.float32)[..., 3] / 255
        far = cv2.dilate((checks.moved(rest[1], rest[2], ST["size"]) > .5).astype(np.uint8), np.ones((9, 9), np.uint8)) == 0
        self.assertLessEqual(seen[far].max(), 1)
        edge = (goods > .3) & (goods < .9)      # the soft edge has the pack's own red, not the wall's colours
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

    def test_recovered_rim_without_enough_paper_holds_only_that_photo(self):
        # The first outline misses the pink rim. Real recovery leaves too little paper for a second fit.
        first = np.zeros((1000, 1000), np.float32)
        first[110:890, 110:890] = 1
        im = Image.new("RGB", (1000, 1000), (236, 232, 226))
        draw = ImageDraw.Draw(im)
        draw.rectangle((110, 110, 889, 889), fill=(184, 45, 35))
        draw.text((340, 450), "CEDAR 12 oz", fill=(255, 245, 225), font_size=46)
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            im.save(d / "plain.png")
            draw.rectangle((35, 35, 964, 964), outline=(245, 135, 235), width=12)
            im.save(d / "rim.png")
            (d / "model").touch()
            out = d / "out"
            with mock.patch.object(matte, "outline", return_value=first), mock.patch.object(matte, "model_sha", return_value="0"):
                self.assertEqual(render.main(["--out", str(out), "--model", str(d / "model"), "--cache", "",
                                              str(d / "rim.png"), str(d / "plain.png")]), 1)
            held = json.loads((out / "rim.json").read_text())
            self.assertEqual(held["result"], "held")
            self.assertIn("not enough paper", held["fails"][0])
            self.assertFalse((out / "rim.webp").exists())
            self.assertEqual(json.loads((out / "plain.json").read_text())["result"], "pass")
            self.assertGreater((out / "plain.webp").stat().st_size, 0)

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
