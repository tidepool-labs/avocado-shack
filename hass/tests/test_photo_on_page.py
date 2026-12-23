"""AGE-7666 check 1: a new product picture has no visible box. Graham circled the edge where a photo's beige met the page's cream."""
import io
import unittest

from PIL import Image, ImageDraw

from hass import house_style as hs, newitem_render


def png(im):
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def bottle(ground, size=1024):
    """A dark bottle with a cream label."""
    im = Image.new("RGB", (size, size), ground)
    d = ImageDraw.Draw(im)
    s = size / 1024
    d.rounded_rectangle((362 * s, 150 * s, 662 * s, 900 * s), 40 * s, fill=(70, 48, 30))
    d.rectangle((392 * s, 420 * s, 632 * s, 720 * s), fill=(238, 230, 210))
    for y in range(460, 700, 40):
        d.rectangle((420 * s, y * s, 600 * s, (y + 14) * s), fill=(40, 60, 50))
    return im


class OnThePage(unittest.TestCase):
    def step(self, jpeg):
        return hs.page_step(Image.open(io.BytesIO(jpeg)))

    def row(self, check):
        return next(c for c in check["checks"] if c["name"] == "no visible box edge against the page")

    def test_the_house_render_sits_on_the_page_colour(self):
        for ground in ((250, 250, 250), (205, 208, 212), (225, 214, 196)):   # white sheet, grey bench, beige wall
            made = newitem_render.render(png(bottle(ground)))
            self.assertNotEqual(made["report"]["isolation"], "fallback")
            self.assertLessEqual(self.step(made["jpeg"]), 2, ground)
            self.assertTrue(self.row(made["check"])["ok"])

    def test_the_drawn_shadow_of_a_tall_product_ends_before_the_picture_does(self):
        # Bug found by the check: the shadow under a tall bottle ran 10 levels dark into the bottom edge.
        made = Image.open(io.BytesIO(newitem_render.render(png(bottle((250, 250, 250))))["jpeg"])).convert("RGB")
        under = [made.getpixel((400, y))[0] for y in range(770, 800)]
        self.assertLessEqual(hs.PAGE[0] - min(under[-16:]), 2)
        self.assertGreater(hs.PAGE[0] - min(under), 2)   # there still is a shadow

    def test_the_check_sees_the_box_graham_circled(self):
        old = io.BytesIO()
        bottle((254, 248, 236), 800).save(old, "JPEG", quality=90)   # the catalog's median ivory, used until now
        self.assertFalse(self.row(hs.check_image(old.getvalue(), on_page=True))["ok"])
        self.assertNotIn("no visible box edge against the page", [c["name"] for c in hs.check_image(old.getvalue())["checks"]])


if __name__ == "__main__":
    unittest.main()
