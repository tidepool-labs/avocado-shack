"""AGE-7674: the floating product photo. Protects two promises: no photo box can show on the page, and no pixel of the
product changes beyond the shared light correction, even where the outline is wrong."""
import io
import tempfile
import unittest
from pathlib import Path

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter
except ImportError:  # pragma: no cover
    Image = None

PAGE = (247, 242, 231)


def studio(paper=(252, 246, 236), shade=0.86):
    """A label on a red box, on warm paper that darkens to the right, with a soft cast shadow. (PNG bytes, outline)"""
    im = Image.new("RGB", (600, 600), paper)
    ramp = Image.linear_gradient("L").rotate(90).resize((600, 600)).point([round(255 - v * .04) for v in range(256)])
    im = ImageChops.multiply(im, Image.merge("RGB", (ramp,) * 3))
    cast = Image.new("L", im.size, 255)
    ImageDraw.Draw(cast).ellipse((180, 430, 520, 500), fill=round(255 * shade))
    im = ImageChops.multiply(im, Image.merge("RGB", (cast.filter(ImageFilter.GaussianBlur(14)),) * 3))
    draw = ImageDraw.Draw(im)
    draw.rectangle((200, 150, 400, 460), fill=(170, 40, 30))
    draw.rectangle((220, 220, 380, 330), fill=(240, 236, 228))  # a pale label, close to the paper's own colour
    draw.text((235, 255), "REAL HONEY 12 OZ", fill=(30, 30, 30))
    outline = Image.new("L", im.size, 0)
    ImageDraw.Draw(outline).rectangle((200, 150, 400, 460), fill=255)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue(), outline


def over(webp, page=PAGE):
    im = Image.open(io.BytesIO(webp)).convert("RGBA")
    return Image.alpha_composite(Image.new("RGBA", im.size, (*page, 255)), im).convert("RGB")


@unittest.skipUnless(Image, "Pillow is not installed")
class FloatingPhoto(unittest.TestCase):
    def setUp(self):
        from hass import floating
        self.floating = floating

    def test_the_frame_is_exactly_the_page_and_the_shadow_stays(self):
        data, outline = studio()
        made = self.floating.render(data, mask=outline, page=PAGE)
        self.assertEqual(self.floating.page_contrast(made["webp"], PAGE), 0)
        im = Image.open(io.BytesIO(made["webp"]))
        self.assertEqual((im.format, im.mode, im.size), ("WEBP", "RGBA", (self.floating.SIZE,) * 2))
        self.assertEqual({im.getpixel(p)[3] for p in ((0, 0), (0, im.height - 1), (im.width - 1, 0), (im.width - 1, im.height - 1))}, {0})
        alpha = im.getchannel("A")
        box = alpha.point([255 if v > 250 else 0 for v in range(256)]).getbbox()
        beside = alpha.crop((box[2] + 6, box[3] - 40, box[2] + 60, box[3] + 10)).getextrema()[1]
        self.assertGreater(beside, 8)      # the contact shadow is there
        self.assertLess(beside, 120)       # and it is a shadow, not a solid patch

    def test_a_pale_label_is_the_same_label_whatever_the_outline_says(self):
        data, outline = studio()
        hole = outline.copy()
        ImageDraw.Draw(hole).rectangle((220, 220, 380, 330), fill=0)  # the outline wrongly calls the pale label background
        good, bad = (self.floating.render(data, mask=m, page=PAGE) for m in (outline, hole))
        self.assertLessEqual(good["report"]["max_error"], 2)
        diff = ImageChops.difference(over(good["webp"]), over(bad["webp"])).convert("L")
        label = diff.crop((round(good["report"]["left"] + 225 * good["report"]["scale"]), round(good["report"]["top"] + 240 * good["report"]["scale"]),
                           round(good["report"]["left"] + 375 * good["report"]["scale"]), round(good["report"]["top"] + 290 * good["report"]["scale"])))
        self.assertLess(sum(label.getdata()) / (label.width * label.height), 6)

    def test_product_the_outline_missed_is_kept(self):
        data, outline = studio()
        im = Image.open(io.BytesIO(data)).convert("RGB")
        ImageDraw.Draw(im).ellipse((90, 380, 180, 470), fill=(235, 140, 30))  # an orange beside the box, not in the outline
        buf = io.BytesIO()
        im.save(buf, "PNG")
        made = self.floating.render(buf.getvalue(), mask=outline, page=PAGE)
        x, y = (round(made["report"][k] + v * made["report"]["scale"]) for k, v in (("left", 135), ("top", 425)))
        red, green, blue = over(made["webp"]).getpixel((x, y))
        self.assertTrue(red > 200 and 110 < green < 160 and blue < 70, (red, green, blue))

    def test_a_photo_that_is_not_on_pale_paper_is_refused(self):
        data, outline = studio(paper=(120, 118, 110))
        with self.assertRaises(self.floating.Refused):
            self.floating.render(data, mask=outline, page=PAGE)
        with self.assertRaises(self.floating.Refused):
            self.floating.render(b"not a picture", mask=outline, page=PAGE)

    def test_the_page_colour_is_the_shop_pages_own_token(self):
        with tempfile.TemporaryDirectory() as folder:
            css = Path(folder) / "style.css"
            css.write_text(":root{--cream:#faf7ef}\nbody{--cream: #f7f2e7; --gallery-paper: #f7f2e7}\n")
            self.assertEqual(self.floating.page_colour(css), PAGE)
            css.write_text(":root{--ink:#000000}")
            with self.assertRaises(self.floating.Refused):
                self.floating.page_colour(css)

    def test_the_contrast_check_sees_a_photo_box(self):
        box = Image.new("RGBA", (300, 300), (252, 246, 236, 255))
        buf = io.BytesIO()
        box.save(buf, "WEBP", lossless=True)
        self.assertGreaterEqual(self.floating.page_contrast(buf.getvalue(), PAGE), 4)


if __name__ == "__main__":
    unittest.main()
