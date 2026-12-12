"""An explicit new-listing request supersedes the older photo edit, not its photo."""
import json
import unittest

from hass.simple import route
from hass.tests import test_simple_brain as fixtures


OLD = "Change the photo on the existing listing."
CORRECTIONS = (
    "Use that photo to create a new product listing, not to edit an existing product.",
    "Please create a new product listing and do not edit an existing product.",
    "Draft a new listing, and don’t update the current listing.",
)
OLD_ASK = fixtures.act("ask_owner", "change_photo", "Which existing product should get this photo?")


class ListingCorrection(unittest.TestCase):
    chat = fixtures.Simple.chat
    say = fixtures.Simple.say
    waiting = fixtures.Simple.waiting
    products = fixtures.Simple.products
    priced_add = fixtures.Simple.priced_add

    def correction(self, stale_kind, corrected, request=CORRECTIONS[0], *, caption=None):
        chat, brain = self.chat(OLD_ASK)
        self.assertEqual(self.say(chat, caption or OLD, fixtures.base.JAR)[0], "question")
        initial = route._load(chat.conv, fixtures.testkit.CHAT, chat.now)
        self.assertEqual(initial["playbook"], "change_photo")
        self.assertEqual(len(initial["photos"]), 1)
        if stale_kind == "ask_owner":
            stale = json.loads(OLD_ASK)
        else:
            product = next(p for p in self.products(chat) if p.get("status") == "active")
            stale = json.loads(fixtures.act(playbook="change_photo", product=product["id"], photo=1))
        stale["evidence"] = caption or OLD
        brain.raws = [json.dumps(stale), corrected or json.dumps(stale)]
        if caption is None:
            request += " Bought 50 for $2 each. Sell it for $4 each."
        disposition, said = self.say(chat, request)
        self.assertEqual(chat.commits(), 0)
        return chat, brain, disposition, said

    def test_refuses_stale_question_or_preview_and_keeps_photo(self):
        self.check_correction(CORRECTIONS[0])

    def test_conjoined_corrections_refuse_stale_question_or_preview(self):
        for request in CORRECTIONS[1:]:
            with self.subTest(request=request):
                self.check_correction(request)

    def test_new_product_answer_keeps_the_price_and_photo_from_the_first_message(self):
        for request in ("It's for a new item. The one in the photo.",
                        "This is a new product we’re adding to our shop.",
                        "Take the photo and create a new listing on the site."):
            with self.subTest(request=request):
                self.check_correction(request, caption="Here is the photo. " + fixtures.TWO)

    def check_correction(self, request, *, caption=None):
        for stale_kind in ("ask_owner", "playbook"):
            with self.subTest(stale_kind=stale_kind):
                chat, brain, disposition, said = self.correction(stale_kind, fixtures.MILK, request, caption=caption)
                self.assertEqual(disposition, "proposed", said)
                self.assertEqual(len(brain.calls), 3)
                self.assertIn("new listing, not a photo edit", brain.calls[-1][0]["refused"])
                self.assertEqual(len(brain.calls[-1][1]), 1)
                self.assertEqual(brain.calls[-1][1], brain.calls[0][1])
                self.priced_add(chat)

    def test_still_wrong_after_retry_never_creates_a_card(self):
        chat, brain, disposition, _ = self.correction("playbook", None)
        self.assertEqual(disposition, "question")
        self.assertEqual(len(brain.calls), 3)
        self.assertEqual(self.waiting(chat), [])

    def test_correction_after_a_priced_photo_keeps_typed_amounts_when_the_model_drops_them(self):
        caption = "Here is the photo. " + fixtures.TWO
        for words, numbers, expect in (
            (caption, {}, "proposed"),
            (caption, {"price": "4.00"}, "proposed"),
            ("Sell for $4 each. I bought 50 at $2 each.", {}, "proposed"),
            (caption, {"price": "2.00"}, "question"),
            (caption, {"price": "4.00", "qty": 40}, "question"),
        ):
            with self.subTest(caption=words, numbers=numbers):
                new = json.loads(fixtures.MILK)
                for key in ("price", "cost", "qty"):
                    new["fields"].pop(key)
                new["fields"].update(numbers)
                chat, brain = self.chat(OLD_ASK, json.dumps(new))
                self.assertEqual(self.say(chat, words, fixtures.base.JAR)[0], "question")
                pending = route._load(chat.conv, fixtures.testkit.CHAT, chat.now)
                self.assertEqual(pending["playbook"], "change_photo")
                result, said = self.say(chat, "This is a new product we’re adding to our shop.")
                self.assertEqual(result, expect, said)
                self.assertEqual((len(brain.calls), chat.commits()), (2, 0))
                if expect == "question":
                    self.assertFalse(chat.drafts())
                    self.assertFalse(chat.kit.previewer.requests)
                    continue
                self.assertEqual(self.priced_add(chat)["photo"], pending["photos"][0])

    def test_a_disputed_photo_answer_needs_confirmation_from_the_owner(self):
        wrong = json.loads(fixtures.MILK)
        wrong["fields"]["qty"] = 40
        partial = json.loads(fixtures.MILK)
        for key in ("cost", "qty"):
            partial["fields"].pop(key)
        chat, _ = self.chat(OLD_ASK, json.dumps(wrong), fixtures.MILK, json.dumps(wrong), json.dumps(partial))
        clear = "I bought 50 at $2 each. Sell for $4 each."
        self.assertEqual(self.say(chat, fixtures.TWO, fixtures.base.JAR)[0], "question")
        self.assertEqual(self.say(chat, "It's for a new item.")[0], "question")
        self.assertEqual(self.say(chat, "Use those numbers")[0], "question")
        self.assertEqual(self.say(chat, clear)[0], "question")  # the model still returned the disputed quantity
        self.assertFalse(chat.drafts())
        self.assertFalse(chat.kit.previewer.requests)
        self.assertEqual(self.say(chat, clear)[0], "proposed")
        self.priced_add(chat)
        self.assertEqual(chat.commits(), 0)

    def test_correction_never_transfers_a_caption_to_a_new_photo_or_a_till_request(self):
        for different_photo, till in ((True, False), (False, True)):
            with self.subTest(different_photo=different_photo, till=till):
                new = json.loads(fixtures.MILK)
                for key in ("price", "cost", "qty"):
                    new["fields"].pop(key)
                new["fields"].update(photo=2 if different_photo else 1, till_too=till)
                chat, _ = self.chat(OLD_ASK, json.dumps(new))
                self.assertEqual(self.say(chat, fixtures.TWO, fixtures.base.JAR)[0], "question")
                result, _ = self.say(chat, "It's for a new item.", *([fixtures.base.BAG] if different_photo else []))
                self.assertEqual(result, "question")
                self.assertFalse(chat.drafts())
                self.assertEqual(chat.commits(), 0)

    def test_new_photo_for_existing_listing_can_still_ask_which_product(self):
        chat, brain = self.chat(OLD_ASK, OLD_ASK, OLD_ASK)
        self.say(chat, OLD, fixtures.base.JAR)
        for request in ("Please use this as a new photo for an existing product listing.",
                        "It's a new product photo for the existing listing."):
            self.assertEqual(self.say(chat, request)[0], "question")
            self.assertNotIn("refused", brain.calls[-1][0])
        self.assertEqual(len(brain.calls), 3)
        self.assertEqual(route._load(chat.conv, fixtures.testkit.CHAT, chat.now)["playbook"], "change_photo")
        self.assertEqual(self.waiting(chat), [])
        self.assertEqual(chat.commits(), 0)


if __name__ == "__main__":
    unittest.main()
