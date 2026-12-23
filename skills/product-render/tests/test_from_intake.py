"""Pictures for a photo drop: the first good photo of a product wins, a product without one is listed with the reason, nothing is made twice.

No model file needed: the renderer is replaced. Needs the picture packages, like test_product_render.py."""
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import from_intake as fi  # noqa: E402
import render  # noqa: E402

ST = render.load_style()


def product(*photos, first=None, name="Preserves <b>", **kw):
    return {"photos": list(photos), "verdict": "not on the till", "draft": {"name": name, "maker": "Smith & Co", "maker_known": False, "size": "10 oz", "photo": first or photos[0], "check": ["Organic"]}, **kw}


class FromIntake(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.inbox, self.out = self.dir / "in", self.dir / "out"
        self.inbox.mkdir()
        self.asked = []
        b = io.BytesIO()
        Image.new("RGBA", (40, 40), (200, 30, 30, 255)).save(b, "WEBP")
        self.webp = b.getvalue()

    def photos(self, **said):
        for name, words in said.items():
            (self.inbox / f"{name}.jpg").write_bytes(words.encode())

    def render(self, data, st, model, cache=None):
        words = data.decode()
        self.asked.append(words)
        if words.startswith("held"):
            raise render.Held("too small")
        fails = ["the goods are cut off by the photo"] if words.startswith("bad") else []
        return self.webp, {"style": st["version"], "photo_sha256": render.sha(data), "picture_sha256": render.sha(self.webp), "fails": fails, "background": "busy" if "busy" in words else "plain"}

    def run_all(self, *products):
        (self.dir / "report.json").write_text(json.dumps({"products": list(products), "unusable": []}))
        (self.dir / "model").write_bytes(b"m")
        args = ["--report", self.dir / "report.json", "--inbox", self.inbox, "--out", self.out, "--page", self.dir / "p.html", "--model", self.dir / "model"]
        with mock.patch.object(render, "render", self.render), mock.patch("builtins.print"):
            code = fi.main([str(a) for a in args])
        return code, (self.dir / "p.html").read_text(), sorted(p.name for p in self.out.glob("*.webp"))

    def test_the_front_comes_first_and_the_first_good_photo_wins(self):
        self.photos(a="held a", b="good b", c="good c")
        code, page, made = self.run_all(product("a.jpg", "b.jpg", "c.jpg", first="a.jpg"))
        self.assertEqual((code, self.asked, len(made)), (0, ["held a", "good b"], 1))
        self.assertIn("Picture from b.jpg", page)
        self.assertIn("a.jpg: too small", page)

    def test_a_product_without_a_good_photo_is_listed_with_every_reason(self):
        self.photos(a="held a", b="bad b", c="good c")
        code, page, made = self.run_all(product("a.jpg", "b.jpg"), product("c.jpg", name="Honey"))
        self.assertEqual((code, len(made)), (1, 1))
        for words in ("No picture yet", "a.jpg: too small", "b.jpg: the goods are cut off", "2 drafts, 1 with a picture"):
            self.assertIn(words, page)

    def test_a_second_run_makes_only_what_is_new_or_changed(self):
        self.photos(a="good a", b="good b")
        both = product("a.jpg"), product("b.jpg", name="Honey")
        self.run_all(*both)
        self.run_all(*both)
        self.assertEqual(self.asked, ["good a", "good b"])
        next(self.out.glob("*honey*.webp")).write_bytes(b"damaged")
        self.photos(a="good a, taken again")
        self.run_all(*both)
        self.assertEqual(self.asked[2:], ["good a, taken again", "good b"])
        self.photos(a="bad now")                                      # its old picture must not stay behind
        self.assertEqual(len(self.run_all(*both)[2]), 1)

    def test_a_changed_check_makes_the_picture_again_and_a_busy_photo_asks_for_a_look(self):
        self.photos(a="good busy a")
        _, page, _ = self.run_all(product("a.jpg"))
        self.assertIn("look whether a part of the pack is missing", page)
        self.assertIn("look whether a part of the pack is missing", self.run_all(product("a.jpg"))[1])      # also when it was made earlier
        self.assertEqual(len(self.asked), 1)
        with mock.patch.object(fi, "rules", lambda style: "tighter"):
            self.run_all(product("a.jpg"))
        self.assertEqual(len(self.asked), 2)
        self.photos(a="good a")
        self.assertNotIn("look whether a part", self.run_all(product("a.jpg"))[1])

    def test_a_file_name_says_the_maker_once_and_stays_the_same(self):
        one = product("a.jpg", name="Gorilla Wood Glue")
        one["draft"]["maker"] = "Gorilla"
        self.assertRegex(fi.name_of(one), r"^gorilla-wood-glue-10-oz-[0-9a-f]{6}$")
        self.assertEqual(fi.name_of(one), fi.name_of(json.loads(json.dumps(one))))
        self.assertRegex(fi.name_of(product("a.jpg", name="Fig jam")), r"^smith-co-fig-jam-10-oz-")
        self.assertNotEqual(fi.name_of(product("a.jpg")), fi.name_of(product("b.jpg")))      # two products with the same words keep two files

    def test_only_drafts_get_a_picture_and_a_name_cannot_leave_the_folder(self):
        (self.dir / "secret.jpg").write_bytes(b"good secret")
        self.photos(a="good a")
        code, page, made = self.run_all({"photos": ["a.jpg"], "verdict": "linked", "draft": None}, product("../secret.jpg", "gone.jpg"))
        self.assertEqual((code, self.asked, made), (1, [], []))
        self.assertIn("not there any more", page)

    def test_the_page_is_private_and_escapes_what_a_label_says(self):
        self.photos(a="good a")
        _, page, _ = self.run_all(product("a.jpg"))
        self.assertNotIn("Preserves <b>", page)
        self.assertIn("Preserves &lt;b&gt;", page)
        self.assertIn("The maker is new", page)
        self.assertEqual((self.dir / "p.html").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
