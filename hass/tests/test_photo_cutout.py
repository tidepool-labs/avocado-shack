"""AGE-7666: the new item's photo is cut out by the local renderer (setting ``photoCutout``) instead of repainted by an image model.

A small script stands in for skills/product-render: no outline model, no systemd, no Hermes. Needs Pillow.
"""
import hashlib
import importlib.util
import io
import json
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from hass import conversation, media, photo_polish
from hass.ops import photos
from hass.tests.test_conversation import SETTINGS, ConversationTestCase as _Case

try:
    from PIL import Image, ImageDraw
    from hass import house_style as hs
    from hass.tests.test_photo_polish import NO_LABEL, photo
    HAVE_PIL = True
except ImportError:  # pragma: no cover
    HAVE_PIL = False

HAVE_CV = all(importlib.util.find_spec(m) for m in ("numpy", "cv2"))

RENDERER = '''
import argparse, json, sys, time
from pathlib import Path
from PIL import Image
ap = argparse.ArgumentParser()
for name in ("--out", "--model", "--cache"):
    ap.add_argument(name, required=True)
ap.add_argument("photo")
a = ap.parse_args()
say = Path(a.model).read_text()
with open(a.cache, "a") as fh:
    fh.write("asked\\n")
if say == "slow":
    time.sleep(30)
if say == "held":
    (Path(a.out) / (Path(a.photo).stem + ".json")).write_text("{}")
    sys.exit(1)
if say == "crash":
    raise RuntimeError("a package is missing")
if say == "broken":
    sys.exit(3)
im = Image.open(a.photo).convert("RGB")
from hass.newitem_render import isolate
mask, _ = isolate(im)
im = im.convert("RGBA")
if say == "recolour":
    r, g, b, _ = im.split()
    im = Image.merge("RGBA", (b, r, g, mask))
im.putalpha(mask)
side = max(im.size)
page = Image.new("RGBA", (side, side), (0, 0, 0, 0))
page.paste(im, ((side - im.width) // 2, (side - im.height) // 2))
page.resize((1080, 1080)).save(Path(a.out) / (Path(a.photo).stem + ".webp"), lossless=True)
if say != "no note":
    (Path(a.out) / (Path(a.photo).stem + ".json")).write_text(json.dumps({"background": "busy" if say == "busy" else "plain"}))
'''


@unittest.skipUnless(HAVE_PIL, "needs Pillow")
class Cutout(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.root = self.dir / "media"
        (self.dir / "render.py").write_text("import sys\nsys.path.insert(0, %r)\n" % str(Path(media.__file__).parents[1]) + RENDERER)
        self.sha = media.store_original(self.root, photo("jar-white-sheet"), received_at="2026-12-22T20:00:00-08:00", source="test")["sha256"]
        words = mock.patch.object(photo_polish, "words", NO_LABEL)
        words.start()
        self.addCleanup(words.stop)

    def cutter(self, say="ok", **kw):
        (self.dir / "model").write_text(say)
        return photo_polish.CutoutTransport(sys.executable, str(self.dir / "model"), str(self.dir / "asked"), **{"scope": (), "script": self.dir / "render.py", **kw})

    def test_the_photo_itself_floats_on_the_page_and_passes_the_gate(self):
        self.assertEqual(photo_polish.run(self.root, self.sha, transport=self.cutter()), "ok")
        with Image.open(io.BytesIO(photo_polish.polished(self.root, self.sha))) as im:
            self.assertEqual(im.size, (800, 800))
            self.assertLessEqual(hs.page_step(im), 2)
        self.assertEqual(photo_polish.decision(self.root, self.sha)["model"], "skills/product-render")      # not the image model's name
        with mock.patch.object(photo_polish.HermesTransport, "_invoke") as asked:      # and no image model was asked
            photo_polish.run(self.root, self.sha, transport=self.cutter(), attempt=1)
        asked.assert_not_called()

    def test_a_cutout_goes_through_the_same_gate_as_an_edit(self):
        self.assertIn(photo_polish.run(self.root, self.sha, transport=self.cutter("recolour")), ("colour", "match"))
        self.assertIsNone(photo_polish.polished(self.root, self.sha))

    def test_a_cutout_from_a_busy_place_is_only_ever_shown_to_the_owner(self):
        """Every check passes, also with a corner gone; the picture may reach a card that asks for a look, never the site by itself."""
        for n, say in enumerate(("busy", "no note")):
            with self.subTest(say):
                self.assertEqual(photo_polish.run(self.root, self.sha, transport=self.cutter(say), attempt=n), "look")
                got = photo_polish.decision(self.root, self.sha, attempt=n)
                self.assertEqual((got["use"], photo_polish.retryable(got)), ("house", False))
                self.assertIsNone(photo_polish.polished(self.root, self.sha, attempt=n))
                self.assertIsNotNone(photo_polish.to_check(self.root, self.sha, attempt=n))
        settings = {"mediaRoot": str(self.root), "houseRender": True, "photo_polish": True}
        shown = photo_polish.to_check(self.root, self.sha)
        for asks in (False, True):
            chosen, _, _ = photos._installation_picture({**settings, "photoOwnerCheck": asks}, self.sha, style=True, owner_fallback=True)
            self.assertEqual(getattr(chosen, "data", None) == shown, asks)

    @unittest.skipUnless(HAVE_CV, "needs numpy and opencv, like the renderer")
    def test_the_real_renderer_with_a_clean_bite_in_a_busy_photo(self):
        """No stand-in: the shipped script on its shipped path. Only the outline is given (as a kept one), with a corner of the pack missing."""
        im = Image.effect_noise((1000, 1000), 90).convert("RGB").resize((40, 40)).resize((1000, 1000), Image.Resampling.NEAREST)
        ImageDraw.Draw(im).rectangle((300, 200, 700, 850), fill=(178, 52, 40))
        src, whole, bitten = self.dir / "p.png", Image.new("L", im.size), Image.new("L", im.size)
        im.save(src)
        for mask in (whole, bitten):
            ImageDraw.Draw(mask).rectangle((300, 200, 700, 850), fill=255)
        ImageDraw.Draw(bitten).rectangle((600, 200, 700, 300), fill=0)
        (self.dir / "model").write_text("not opened")
        script = photo_polish.CutoutTransport.SCRIPT
        kept = re.search(r'MODEL_SHA = "([0-9a-f]{12})', (script.parent / "matte.py").read_text())[1]
        for name, mask in (("whole", whole), ("bitten", bitten)):
            cache = self.dir / name
            cache.mkdir()
            mask.save(cache / f"{hashlib.sha256(src.read_bytes()).hexdigest()}-{kept}.png")
            said = photo_polish.CutoutTransport(sys.executable, str(self.dir / "model"), str(cache), scope=())(src, self.dir / name / "out.img", 60)
            self.assertEqual(said, {"ok": True, "code": "ok", "look": True}, name)

    def test_the_renderer_is_where_the_setting_looks_for_it(self):
        script = photo_polish.CutoutTransport.SCRIPT
        text = script.read_text("utf-8")
        for flag in ("--out", "--model", "--cache", '"background": "busy"'):
            self.assertIn(flag, text)

    def test_every_failure_falls_back_and_only_a_held_photo_is_not_tried_again(self):
        for n, (say, code, again) in enumerate((("held", "held", False), ("crash", "no-cutout", True), ("broken", "no-cutout", True), ("slow", "timeout", True))):
            with self.subTest(say):
                self.assertEqual(photo_polish.run(self.root, self.sha, transport=self.cutter(say), attempt=n, timeout=3 if say == "slow" else 60), code)
                got = photo_polish.decision(self.root, self.sha, attempt=n)
                self.assertEqual((got["use"], photo_polish.retryable(got)), ("house", again))
                self.assertNotEqual(photo_polish.plain_reason(code), "")
        self.assertIn("clearer photo", photo_polish.plain_reason("held"))

    def test_it_never_runs_without_its_own_memory_cap(self):
        with mock.patch.object(photo_polish.subprocess, "run", side_effect=FileNotFoundError) as run:
            got = self.cutter(scope=photo_polish.CutoutTransport.SCOPE)(self.dir / "p.jpg", self.dir / "out.img", 5)
        self.assertEqual((got["code"], run.call_count), ("no-cutout", 1))      # no systemd-run: not tried bare
        command = run.call_args[0][0]
        self.assertEqual(command[0], "systemd-run")
        self.assertIn("--scope", command)
        self.assertTrue(any(c.startswith("MemoryMax=") for c in command))

    def test_photos_sent_together_take_turns_and_waiting_counts(self):
        cutter, busy, most, now = self.cutter(), [], [], threading.Lock()

        def run(*a, **kw):
            with now:
                busy.append(1)
                most.append((len(busy), kw["timeout"]))
            time.sleep(.3)
            Path(a[0][a[0].index("--out") + 1], "p.json").write_text("{}")
            with now:
                busy.pop()
            return mock.Mock(returncode=1)
        with mock.patch.object(photo_polish.subprocess, "run", run):
            said = []
            crowd = [threading.Thread(target=lambda: said.append(cutter(self.dir / "p.jpg", self.dir / "o", 20)["code"])) for _ in range(3)]
            [t.start() for t in crowd]
            [t.join(20) for t in crowd]
            self.assertEqual((said, [n for n, _ in most]), (["held"] * 3, [1, 1, 1]))
            self.assertLess(min(t for _, t in most), 19.6)      # the last one had waited for two
            with photo_polish.CutoutTransport._turn:
                self.assertEqual(cutter(self.dir / "p.jpg", self.dir / "o", .1)["code"], "timeout")
        self.assertEqual(len(most), 3)

    def test_a_missing_model_or_script_is_said_without_starting_anything(self):
        for kw in ({"script": self.dir / "gone.py"}, {}):
            cutter = self.cutter(**kw)
            if not kw:
                (self.dir / "model").unlink()
            with mock.patch.object(photo_polish.subprocess, "run") as run:
                self.assertEqual(cutter(self.dir / "p.jpg", self.dir / "o", 5)["code"], "no-cutout")
            run.assert_not_called()

    def test_an_item_without_a_photo_still_asks_the_image_model(self):
        with mock.patch.object(photo_polish.HermesTransport, "generate", return_value={"ok": False, "code": "auth"}) as asked:
            self.assertEqual(self.cutter().generate("p", self.dir / "o", 5)["code"], "auth")
        asked.assert_called_once()

    def test_the_setting_is_off_by_default_and_checked(self):
        good = {"python": "/v/python3", "model": "/m.onnx", "cache": "/c"}
        self.assertIsNone(photo_polish.cutout_problem(None, False))
        self.assertIsNone(photo_polish.cutout_problem(good, True))
        for value, polish in ((good, False), (True, True), ({}, True), ({**good, "more": "/x"}, True), ({**good, "model": "m.onnx"}, True), ({**good, "cache": 3}, True)):
            self.assertTrue(photo_polish.cutout_problem(value, polish), value)


class Setting(_Case):
    GOOD = {"python": "/v/python3", "model": "/m.onnx", "cache": "/c"}

    def test_a_conversation_uses_the_cutout_only_when_it_is_set(self):
        self.assertIsNone(self.conv.polish_transport)                                   # absent: the image model, as before
        self.assertNotIn("photoCutout", self.conv.settings)
        on = {**SETTINGS, "houseRender": True, "photo_polish": True}
        self.set_settings({**on, "photoCutout": self.GOOD})
        got = self.open().polish_transport
        self.assertIsInstance(got, photo_polish.CutoutTransport)
        self.assertEqual((got.python, got.model, got.cache, got.scope[0]), ("/v/python3", "/m.onnx", "/c", "systemd-run"))
        for bad in ({**SETTINGS, "photoCutout": self.GOOD}, {**on, "photoCutout": True}):
            self.set_settings(bad)
            with self.assertRaisesRegex(conversation.ConfigError, "photoCutout"):
                self.open()


if __name__ == "__main__":
    unittest.main()
