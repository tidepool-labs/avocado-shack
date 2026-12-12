"""An explicit new-listing request supersedes the older photo edit, not its photo."""
import json
import unittest

from hass.simple import route
from hass.tests import test_simple_brain as fixtures


OLD = "Change the photo on the existing listing."
NEW = ("Use that photo to create a new product listing, not to edit an existing product. "
       "Bought 50 for $2 each. Sell it for $4 each.")
OLD_ASK = fixtures.act("ask_owner", "change_photo", "Which existing product should get this photo?")


class ListingCorrection(unittest.TestCase):
    chat = fixtures.Simple.chat
    say = fixtures.Simple.say
    waiting = fixtures.Simple.waiting
    products = fixtures.Simple.products

    def correction(self, stale_kind, corrected):
        chat, brain = self.chat(OLD_ASK)
        self.assertEqual(self.say(chat, OLD, fixtures.base.JAR)[0], "question")
        initial = route._load(chat.conv, fixtures.testkit.CHAT, chat.now)
        self.assertEqual(initial["playbook"], "change_photo")
        self.assertEqual(len(initial["photos"]), 1)
        if stale_kind == "ask_owner":
            stale = json.loads(OLD_ASK)
        else:
            product = next(p for p in self.products(chat) if p.get("status") == "active")
            stale = json.loads(fixtures.act(playbook="change_photo", product=product["id"], photo=1))
        stale["evidence"] = OLD
        brain.raws = [json.dumps(stale), corrected or json.dumps(stale)]
        disposition, said = self.say(chat, NEW)
        self.assertEqual(chat.commits(), 0)
        return chat, brain, disposition, said

    def test_refuses_stale_question_or_preview_and_keeps_photo(self):
        for stale_kind in ("ask_owner", "playbook"):
            with self.subTest(stale_kind=stale_kind):
                chat, brain, disposition, said = self.correction(stale_kind, fixtures.MILK)
                self.assertEqual(disposition, "proposed", said)
                self.assertEqual(len(brain.calls), 3)
                self.assertIn("new listing, not a photo edit", brain.calls[-1][0]["refused"])
                self.assertEqual(len(brain.calls[-1][1]), 1)
                (row,) = self.waiting(chat)
                (op,) = json.loads(row["ops_json"])
                self.assertEqual(op["op"], "product.add")
                self.assertEqual(op["args"]["sellingPrice"], "4.00 each")
                self.assertNotIn("2.00", json.dumps(op["args"]))
                self.assertFalse({"cost", "qty"} & op["args"].keys())
                record, = chat.conv.db.execute("SELECT record_json FROM intake_pending WHERE code = ?",
                                               (row["code"],)).fetchone()
                self.assertEqual(json.loads(record)["answers"]["cost"], "2.00")
                self.assertEqual(json.loads(record)["answers"]["qty"], 50)

    def test_still_wrong_after_retry_never_creates_a_card(self):
        chat, brain, disposition, _ = self.correction("playbook", None)
        self.assertEqual(disposition, "question")
        self.assertEqual(len(brain.calls), 3)
        self.assertEqual(self.waiting(chat), [])

    def test_new_photo_for_existing_listing_can_still_ask_which_product(self):
        chat, brain = self.chat(OLD_ASK, OLD_ASK)
        self.say(chat, OLD, fixtures.base.JAR)
        disposition, _ = self.say(chat, "Please use this as a new photo for an existing product listing.")
        self.assertEqual(disposition, "question")
        self.assertEqual(len(brain.calls), 2)
        self.assertEqual(route._load(chat.conv, fixtures.testkit.CHAT, chat.now)["playbook"], "change_photo")
        self.assertEqual(self.waiting(chat), [])
        self.assertEqual(chat.commits(), 0)


if __name__ == "__main__":
    unittest.main()
