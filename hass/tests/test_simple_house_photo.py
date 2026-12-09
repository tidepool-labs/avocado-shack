"""AGE-2408: on the simple path a new product photo goes through the house-style pipeline before its card is made.

G 12-09: "We should send the pic through the same style pipeline to ensure every new item is presented on the website in
the same way as the others in the gallery". With ``houseRender`` + ``photo_polish`` on:
- a new product card waits (bounded) for the photo's styled picture, so yes publishes the styled JPEG, not the phone photo
  (before: the clean-up started only after the card was made, so it was always settled "not ready in time");
- a change-photo card for a product whose phone photo is already live publishes the styled picture under its own name
  (before: refused, "already on the website the way it came"); the raw file stays, undo puts the old picture back.
The image model is a stub transport and the fidelity gate a stub verdict; everything else is the real Conversation,
simple route, editor and photos.install on the throwaway repo (hass.tests.test_simple_brain harness). No network.
Run: python3 -B -m unittest hass.tests.test_simple_house_photo -v
"""
import hashlib
import io
import json
import time
import unittest
from pathlib import Path
from unittest import mock

from hass import photo_polish
from hass.tests import test_item_add_dispatch as base
from hass.tests.test_simple_brain import MILK, TWO, Brain, Photos, act
from hass.skills import testkit

try:
    from PIL import Image
    HAVE_PIL = True
except ImportError:  # pragma: no cover
    HAVE_PIL = False

ON = {"houseRender": True, "photo_polish": True}


def styled_jpeg():
    out = io.BytesIO()
    Image.new("RGB", (800, 800), (245, 240, 230)).save(out, "JPEG", quality=90)
    return out.getvalue()


class SlowEdit:
    """The image edit: answers after ``delay`` seconds (the real one takes about a minute), as the Hermes transport does."""

    def __init__(self, delay=1.0):
        self.delay, self.calls = delay, 0

    def __call__(self, src, out, timeout=photo_polish.TIMEOUT_S):
        self.calls += 1
        time.sleep(self.delay)
        with open(out, "wb") as fh:
            fh.write(b"edited")
        return {"ok": True, "code": "ok"}


@unittest.skipUnless(HAVE_PIL, "Pillow is not installed")
class HousePhoto(unittest.TestCase):
    def setUp(self):
        self.styled = styled_jpeg()
        patcher = mock.patch.object(photo_polish, "gate", return_value={"ok": True, "code": "ok", "jpeg": self.styled})
        patcher.start()
        self.addCleanup(patcher.stop)

    def chat(self, *raws, settings=None):
        chat = base.Chat([base.JAR, base.BAG], None, {"itemIntake": True, "approvalNeedsCode": True, **(settings or {})})
        chat.base_commits = int(testkit._git(chat.kit.wt, "rev-list", "--count", "HEAD"))
        chat.conv.photos = chat.photos = Photos()
        chat.conv.simple_brain = brain = Brain(*raws)
        chat.conv.brain_mode = "simple"
        chat.conv.polish_transport = self.edit = SlowEdit()
        self.addCleanup(chat.close)
        return chat, brain

    def say(self, chat, text, *photos):
        from hass.tests.test_simple_brain import Simple
        return Simple.say(self, chat, text, *photos)

    def product(self, chat, name):
        products = json.loads((chat.kit.wt / "hass/content/products.json").read_text())["products"]
        return next(p for p in products if p["name"] == name)

    def picture(self, chat, product):
        return (chat.kit.wt / "storefront-mockup" / product["image"]).read_bytes()

    def card(self, chat):
        (card,) = [d for d in chat.drafts() if d["state"] == "proposed"]
        return card

    def test_new_product_card_waits_for_the_styled_picture_and_yes_publishes_it(self):
        chat, _ = self.chat(MILK, settings=ON)
        disposition, said = self.say(chat, TWO, base.JAR)
        self.assertEqual(disposition, "proposed", said)
        self.assertEqual(self.edit.calls, 1)
        self.assertIn("Picture: styled from your photo.", "\n".join(said))
        self.say(chat, "yes " + self.card(chat)["code"])
        self.assertEqual(chat.commits(), 1)
        self.assertEqual(self.picture(chat, self.product(chat, "Whole milk")), self.styled)

    def test_switch_off_publishes_the_phone_photo_and_never_calls_the_image_model(self):
        chat, _ = self.chat(MILK)
        self.say(chat, TWO, base.JAR)
        self.say(chat, "yes " + self.card(chat)["code"])
        self.assertEqual(self.edit.calls, 0)
        self.assertNotEqual(self.picture(chat, self.product(chat, "Whole milk")), self.styled)

    def test_change_photo_of_a_raw_live_photo_publishes_the_styled_picture_under_its_own_name(self):
        chat, _ = self.chat(MILK)  # the 12-09 milk: published as it came, before the switch was on
        self.say(chat, TWO, base.JAR)
        self.say(chat, "yes " + self.card(chat)["code"])
        before = self.product(chat, "Whole milk")
        raw = self.picture(chat, before)
        chat.conv.settings.update(ON)  # the live switch (config.json, as the installer writes it, and the running conversation)
        from hass import editor
        cfg_path = chat.kit.repo.state / "config.json"
        cfg = json.loads(cfg_path.read_text("utf-8"))
        editor._write_json(cfg_path, {**cfg, "settings": {**cfg["settings"], **ON}})
        chat.conv.simple_brain.raws.append(act(playbook="change_photo", product=before["id"], photo=1, image_alt="Carton of whole milk"))
        disposition, said = self.say(chat, "use the house style picture for the milk", base.JAR)
        self.assertEqual(disposition, "proposed", said)
        self.assertEqual(self.edit.calls, 1)
        self.say(chat, "yes " + self.card(chat)["code"])
        self.assertEqual(chat.commits(), 2)
        after = self.product(chat, "Whole milk")
        self.assertEqual(after["image"], f"assets/products/photo-{hashlib.sha256(self.styled).hexdigest()[:16]}.jpg")
        self.assertEqual(self.picture(chat, after), self.styled)
        self.assertEqual(self.picture(chat, before), raw)  # the phone photo file is left in place (undo target)
        self.say(chat, "undo")
        self.say(chat, "yes " + chat.drafts()[-1]["code"])
        self.assertEqual(self.product(chat, "Whole milk")["image"], before["image"])


@unittest.skipUnless(HAVE_PIL, "Pillow is not installed")
class SlowGate(unittest.TestCase):
    """RETURN 1 (#784): the wait covers the image call AND the real fidelity gate after it. The edit is a faithful one
    (hass.tests.test_photo_polish.edit_of), the label reader finds no words (as there), and the gate is the real one
    made slower than the image call's own timeout + 5 s (the budget at d7ad2bc1)."""

    def test_a_passing_edit_whose_gate_ends_after_the_image_timeout_is_still_published(self):
        from hass.tests import test_photo_polish as tpp
        real_gate = photo_polish.gate

        def slow_gate(original, edited):
            time.sleep(6.5)  # with TIMEOUT_S 1 below: past the old 6 s budget, inside the new one
            return real_gate(original, edited)

        class FaithfulEdit:
            calls = 0

            def __call__(self, src, out, timeout=None):
                FaithfulEdit.calls += 1
                time.sleep(0.5)
                with open(out, "wb") as fh:
                    fh.write(tpp.edit_of(Path(src).read_bytes()))
                return {"ok": True, "code": "ok"}

        with mock.patch.object(photo_polish, "TIMEOUT_S", 1), mock.patch.object(photo_polish, "gate", slow_gate), \
                mock.patch.object(photo_polish, "words", tpp.NO_LABEL):
            chat = base.Chat([base.JAR, base.BAG], None, {"itemIntake": True, "approvalNeedsCode": True, **ON})
            self.addCleanup(chat.close)
            chat.base_commits = int(testkit._git(chat.kit.wt, "rev-list", "--count", "HEAD"))
            chat.conv.photos = chat.photos = Photos()
            chat.conv.simple_brain = Brain(MILK)
            chat.conv.brain_mode = "simple"
            chat.conv.polish_transport = FaithfulEdit()
            from hass.tests.test_simple_brain import Simple
            disposition, said = Simple.say(self, chat, TWO, base.JAR)
        self.assertEqual(disposition, "proposed", said)
        self.assertEqual(FaithfulEdit.calls, 1)
        self.assertIn("Picture: styled from your photo.", "\n".join(said))


if __name__ == "__main__":
    unittest.main()
