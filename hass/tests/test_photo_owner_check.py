"""AGE-2408 decision A: the owner checks a styled picture whose label the fidelity gate could not confirm.

With ``photoOwnerCheck`` (needs ``photo_polish``): when the gate rejects the edit ONLY for its label words (code text or
ocr: product match and colour passed), the framed edit is kept privately; the card shows it and asks the owner to check
the label, and only his exact yes publishes it. Without the setting nothing changes (the fallback, as before). Any other
gate failure (match, colour, style...) is never shown. Real Conversation, simple route, editor and photos.install on the
throwaway repo; the image model is a stub. No network.
Run: python3 -B -m unittest hass.tests.test_photo_owner_check -v
"""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hass import conversation, photo_polish
from hass.ops import photos
from hass.tests import test_item_add_dispatch as base
from hass.tests import test_simple_house_photo as shp
from hass.tests.test_publish_gate import item_card_caption
from hass.tests.test_simple_brain import MILK, TWO, act

try:
    from PIL import Image
    from hass.tests import test_photo_polish as tpp
    HAVE_PIL = True
except ImportError:  # pragma: no cover
    HAVE_PIL = False

ON = shp.ON
CHECK = {**ON, "photoOwnerCheck": True}
OWNER = {"ownerSenders": ["owner@example.invalid"], "ownerChat": "chat@example.invalid", "approvalTtlSeconds": 600}


def jpeg(colour):
    out = io.BytesIO()
    Image.new("RGB", (800, 800), colour).save(out, "JPEG", quality=90)
    return out.getvalue()


def settings_of(test, **settings):
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp) / "state"
        state.mkdir(mode=0o700)
        (state / "config.json").write_text(json.dumps({"settings": {**OWNER, "mediaRoot": str(Path(tmp) / "m"), **settings}}))
        return conversation.load_settings(str(state))


@unittest.skipUnless(HAVE_PIL, "Pillow is not installed")
class Gate(unittest.TestCase):
    def test_edit_words_too_small_to_compare_need_a_label_check(self):
        data = tpp.photo("jar-white-sheet")
        edited = tpp.edit_of(data)
        # The reader worked in both directions. No lettering was readable in
        # the original, yet the cleanup has legible words on the distant jar.
        printed = [("SUNNY", (340, 396, 40, 1)), ("HONEY", (384, 396, 45, 1))]
        with mock.patch.object(photo_polish, "photo_words", return_value=[]), \
                mock.patch.object(photo_polish, "words", side_effect=[printed, []]):
            out = photo_polish.gate(data, edited)
            plain = photo_polish.gate(data, edited)
        self.assertEqual(out["metrics"]["words"], [("SUNNY", None), ("HONEY", None)])
        self.assertEqual((out["ok"], out["code"], out["jpeg"]), (False, "text", None))
        self.assertEqual(out["check_jpeg"], plain["jpeg"])
        self.assertTrue(plain["ok"])

    def test_an_unreadable_label_keeps_the_framed_edit_for_the_owner_only(self):
        data = tpp.photo("jar-white-sheet")
        with mock.patch.object(photo_polish, "words", lambda framed, scale=2: None):
            out = photo_polish.gate(data, tpp.edit_of(data))
        self.assertEqual((out["ok"], out["code"], out["jpeg"]), (False, "ocr", None))
        self.assertEqual(out["check_jpeg"][:2], b"\xff\xd8")

    def test_a_product_mismatch_is_never_kept(self):
        data = tpp.photo("jar-white-sheet")
        with mock.patch.object(photo_polish, "words", tpp.NO_LABEL):
            out = photo_polish.gate(data, tpp.edit_of(data, change=lambda im: im.rotate(90)))
        self.assertFalse(out["ok"])
        self.assertNotIn(out["code"], photo_polish.OWNER_CHECK)
        self.assertNotIn("check_jpeg", out)

    def test_the_setting_needs_photo_polish(self):
        with self.assertRaises(conversation.ConfigError):
            settings_of(self, photoOwnerCheck=True)
        with self.assertRaises(conversation.ConfigError):
            settings_of(self, **ON, photoOwnerCheck="yes")
        self.assertIs(settings_of(self, **CHECK)["photoOwnerCheck"], True)
        self.assertNotIn("photoOwnerCheck", settings_of(self, **ON))


@unittest.skipUnless(HAVE_PIL, "Pillow is not installed")
class OwnerCheck(unittest.TestCase):
    """test_simple_house_photo's harness; the gate here says: label not confirmed (code text), framed edit kept."""
    chat, say, product, picture, card = (shp.HousePhoto.chat, shp.HousePhoto.say, shp.HousePhoto.product,
                                         shp.HousePhoto.picture, shp.HousePhoto.card)

    def setUp(self):
        self.unconfirmed = jpeg((240, 236, 228))
        patcher = mock.patch.object(photo_polish, "gate", return_value={"ok": False, "code": "text", "jpeg": None,
                                                                         "metrics": {}, "check_jpeg": self.unconfirmed})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_new_product_card_asks_for_the_label_check_and_yes_publishes_the_styled_picture(self):
        chat, _ = self.chat(MILK, settings=CHECK)
        disposition, said = self.say(chat, TWO, base.JAR)
        self.assertEqual(disposition, "proposed", said)
        self.assertIn("Please check the label against the package, and that no part is missing, before you say yes.", "\n".join(said))
        self.assertEqual(chat.commits(), 0)  # nothing before the yes
        self.say(chat, "yes " + self.card(chat)["code"])
        self.assertEqual(self.picture(chat, self.product(chat, "Whole milk")), self.unconfirmed)

    def test_without_the_setting_the_unconfirmed_picture_is_never_used(self):
        chat, _ = self.chat(MILK, settings=ON)
        disposition, said = self.say(chat, TWO, base.JAR)
        self.assertIn("styled picture failed: label changed", "\n".join(said))
        self.say(chat, "yes " + self.card(chat)["code"])
        self.assertNotEqual(self.picture(chat, self.product(chat, "Whole milk")), self.unconfirmed)

    def test_change_photo_card_says_to_check_the_label_first(self):
        chat, _ = self.chat(MILK)
        self.say(chat, TWO, base.JAR)
        self.say(chat, "yes " + self.card(chat)["code"])
        before = self.product(chat, "Whole milk")
        chat.conv.settings.update(CHECK)
        from hass import editor
        cfg_path = chat.kit.repo.state / "config.json"
        cfg = json.loads(cfg_path.read_text("utf-8"))
        editor._write_json(cfg_path, {**cfg, "settings": {**cfg["settings"], **CHECK}})
        chat.conv.simple_brain.raws.append(act(playbook="change_photo", product=before["id"], photo=1, image_alt="Carton of whole milk"))
        disposition, said = self.say(chat, "use the house style picture for the milk", base.JAR)
        self.assertEqual(disposition, "proposed", said)
        self.assertTrue("\n".join(said).startswith("The new picture is styled from your photo. Please check the label"), said)
        self.say(chat, "yes " + self.card(chat)["code"])
        self.assertEqual(self.picture(chat, self.product(chat, "Whole milk")), self.unconfirmed)

    def live_item_view(self, chat):
        """The live website path: liveSite set and the previewer returns a checked item-page PNG (the card G sees)."""
        chat.conv.settings["liveSite"] = {"url": "https://example.invalid"}
        shot = chat.conv.sdir / "screenshots" / "fixture-item.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (390, 400), (240, 230, 210)).save(shot)
        chat.conv.previewer.capture = mock.Mock(return_value={"ok": True, "png": str(shot), "checks": {"itemPage": True}})
        return shot

    def test_live_item_page_card_asks_for_the_label_check(self):
        # Terra RETURN at e7760826/b3eb25be: the successful item-page card must carry the check too.
        chat, _ = self.chat(MILK, settings=CHECK)
        shot = self.live_item_view(chat)
        disposition, said = self.say(chat, TWO, base.JAR)
        self.assertEqual(disposition, "proposed", said)
        code = self.card(chat)["code"]
        self.assertEqual("\n".join(said).splitlines(), [
            "Picture: styled from your photo. I couldn't verify all of it. "
            "Please check the label against the package, and that no part is missing, before you say yes.",
            item_card_caption(chat, code)])
        self.assertEqual(chat.out.sent[-1]["attachments"], [str(shot)])
        self.assertEqual(chat.commits(), 0)

    def live_relay_chat(self):
        """The real live listing wiring of test_publish_gate (live-bound sandbox editor, tracked card relay, fixture Mac
        that confirms each card), around this class's simple-brain chat with the owner-check settings."""
        from hass.tests.test_publish_gate import PublishGate
        owner = self

        class Shim:
            ReachedLiveExecutor = PublishGate.ReachedLiveExecutor
            addCleanup, assertEqual = owner.addCleanup, owner.assertEqual

            def chat(self, settings):
                return owner.chat(MILK, settings={**CHECK, **settings})[0]
        chat = PublishGate.live_preview_chat(Shim())
        chat.conv.settings["liveSite"] = {"url": "https://example.invalid"}
        return chat, PublishGate.fixture_item_view(self, chat)

    def test_live_item_page_card_retried_after_a_failed_delivery_still_asks_for_the_label_check(self):
        # Terra RETURN at c5261268: 'again <code>' rebuilds the card from the frozen draft; the label line must stay.
        chat, shot = self.live_relay_chat()
        chat.card_error = True  # the relay refuses the first card: the owner gets the retry notice instead
        disposition, said = self.say(chat, TWO, base.JAR)
        self.assertEqual(disposition, "proposed", said)
        code = self.card(chat)["code"]
        self.assertEqual(said, [f"I couldn't show the preview for Whole milk. Reply 'again {code}' to retry."])
        chat.card_error = False
        disposition, said = self.say(chat, "again " + code)
        self.assertEqual(disposition, "proposed", said)
        self.assertEqual("\n".join(said).splitlines(), [
            "Picture: styled from your photo. I couldn't verify all of it. "
            "Please check the label against the package, and that no part is missing, before you say yes.",
            item_card_caption(chat, code)])
        (card,) = chat.cards
        self.assertEqual(chat.store.receipt_for(card["outbox_id"])["state"], "confirmed")
        self.assertEqual(chat.out.sent[-1]["attachments"], [str(shot)])
        self.assertEqual(chat.commits(), 0)

    def test_live_item_page_card_with_a_passing_edit_stays_the_approval_line(self):
        styled = jpeg((245, 240, 230))
        with mock.patch.object(photo_polish, "gate", return_value={"ok": True, "code": "ok", "jpeg": styled}):
            chat, _ = self.chat(MILK, settings=CHECK)
            self.live_item_view(chat)
            disposition, said = self.say(chat, TWO, base.JAR)
        self.assertEqual(disposition, "proposed", said)
        self.assertEqual("\n".join(said).splitlines(), [item_card_caption(chat, self.card(chat)['code'])])


@unittest.skipUnless(HAVE_PIL, "Pillow is not installed")
class Retake(unittest.TestCase):
    """With owner checks, a mismatched edit and busy original get a safe text preview.
    Only a second failed edit can prompt a retake. Without the setting the fallback is unchanged."""
    chat, say = OwnerCheck.chat, OwnerCheck.say

    def setUp(self):
        for target, name, result in (
                (photo_polish, "gate", {"ok": False, "code": "match", "jpeg": None, "metrics": {}}),
                (photos, "_verdict", {"ok": False, "reason": photos.RETAKE["busy"], "problems": ["busy"]})):
            patcher = mock.patch.object(target, name, return_value=result)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_retake_needs_two_bad_edits_and_never_repeats_or_exposes_the_original(self):
        chat, _ = self.chat(MILK, MILK, settings=CHECK)
        disposition, said = self.say(chat, TWO, base.JAR)
        self.assertEqual(disposition, "question", said)
        self.assertIn("text preview", said[0])
        self.assertNotIn("another front photo", said[0])
        _, again = self.say(chat, "It is whole milk")
        self.assertIn("another front photo?", again[0])
        _, best = self.say(chat, "just use it")
        self.assertIn("text preview", best[0])
        self.assertNotIn("another front photo", best[0])
        for reply in said + again + best:
            self.assertNotIn(photos.RETAKE["busy"], reply)
            self.assertNotIn("Picture: your photo", reply)
            self.assertNotIn("$2.00", reply)
        self.assertEqual(chat.drafts(), [])
        self.assertEqual(chat.commits(), 0)

    def test_without_the_setting_the_photo_goes_up_as_it_came(self):
        chat, _ = self.chat(MILK, settings=ON)
        disposition, said = self.say(chat, TWO, base.JAR)
        self.assertEqual(disposition, "proposed", said)
        self.assertIn("Picture: your photo (styled picture failed", "\n".join(said))


if __name__ == "__main__":
    unittest.main()
