"""An explicit new-listing request supersedes the older photo edit, not its photo."""
import json
import unittest
from unittest import mock

from hass.simple import route
from hass.tests import test_simple_brain as fixtures


OLD = "Change the photo on the existing listing."
CORRECTIONS = (
    "Use that photo to create a new product listing, not to edit an existing product.",
    "Please create a new product listing and do not edit an existing product.",
    "Draft a new listing, and don’t update the current listing.",
)
OLD_ASK = fixtures.act("ask_owner", "change_photo", "Which existing product should get this photo?")
PAIR_ASK = fixtures.act("ask_owner", "add_product", "Are these two sides of one product or two different items?")


def pictured(**fields):
    item = json.loads(fixtures.MILK)
    item["fields"].update(fields)
    return json.dumps(item)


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

    def begin_pair(self, chat, caption=fixtures.TWO):
        self.assertEqual(self.say(chat, caption, fixtures.base.JAR, fixtures.base.BAG)[0], "question")
        self.assertFalse(chat.drafts())
        return route._load(chat.conv, fixtures.testkit.CHAT, chat.now)["photos"]

    def check_sale_only(self, chat, photo, price, supporting=None):
        (card,) = self.waiting(chat)
        (op,) = json.loads(card["ops_json"])
        self.assertEqual((op["args"]["photo"], op["args"]["sellingPrice"]), (photo, price))
        self.assertFalse({"cost", "qty", "supplier"} & op["args"].keys())
        if supporting:
            # AGE-4148: the other side of ONE product stays with this card's private record, never a purchase figure
            row = chat.conv.db.execute("SELECT record_json FROM intake_pending WHERE code=?", (card["code"],)).fetchone()
            record = json.loads(row[0])
            self.assertEqual((record["photo"], record["supporting_photos"]), (photo, supporting))
            self.assertFalse({"cost", "qty"} & record["answers"].keys() or record.get("supplier"))
            self.assertNotIn(supporting[0], card["ops_json"])  # never on the public product
        elif chat.conv.db.execute("SELECT 1 FROM sqlite_master WHERE name='intake_pending'").fetchone():
            self.assertIsNone(chat.conv.db.execute("SELECT 1 FROM intake_pending WHERE code=?", (card["code"],)).fetchone())
        self.assertEqual(chat.commits(), 0)

    def test_one_item_answer_keeps_both_photos_and_checks_the_original_figures(self):
        for answer, photo, price, qty, expected in (
            ("One product.", 2, None, None, "proposed"),
            ("Both photos are of the same item.", 1, "4.00", None, "proposed"),
            ("Yes, same item.", 1, None, None, "proposed"),
            ("Photo 1 is the back, photo 2 is the front.", 2, None, None, "proposed"),
            ("Same item, use photo one.", 2, "4.00", 50, "question"),
            ("Photo 1 is the front, photo 2 is the back.", 2, "4.00", 50, "question"),
            ("I'm not sure.", 1, "4.00", 50, "question"),
            ("They're the front and back of one product.", 2, "2.00", None, "question"),
            ("Same item.", 1, "4.00", 40, "question"),
        ):
            with self.subTest(answer=answer):
                chat, brain = self.chat(PAIR_ASK, pictured(price=price, photo=photo, cost=None, qty=qty))
                photos = self.begin_pair(chat)
                self.assertEqual(self.say(chat, answer)[0], expected)
                self.assertEqual((len(brain.calls), chat.commits()), (2, 0))
                self.assertEqual(brain.calls[1][1], brain.calls[0][1])
                if expected == "proposed":
                    self.assertEqual(self.priced_add(chat)["photo"], photos[photo - 1])
                else:
                    self.assertFalse(chat.drafts())
                    self.assertFalse(chat.kit.previewer.requests)

    def test_different_products_need_the_chosen_photo_and_its_own_price(self):
        chosen = "Photo 2, sell for $5 each"
        chat, _ = self.chat(PAIR_ASK, fixtures.act("ask_owner", "add_product", "Which one?"),
                            pictured(price="1.00", cost=None, qty=None),
                            pictured(price="5.00", cost=None, qty=None), pictured(photo=2, price="5.00"),
                            pictured(photo=2, price="5.00", cost=None, qty=None))
        photos = self.begin_pair(chat)
        # Neither the ordinal alone, the wrong photo nor purchase details from the mixed batch may make a card.
        for answer in ("These are different products.", "Start with photo 1", chosen, chosen):
            self.assertEqual(self.say(chat, answer)[0], "question")
            self.assertFalse(chat.drafts())
            self.assertFalse(chat.kit.previewer.requests)
        self.assertEqual(self.say(chat, "2, sell for $5 each.")[0], "proposed")
        self.check_sale_only(chat, photos[1], "5.00 each")

    def test_a_missing_side_cannot_move_the_other_into_its_place(self):
        chat, _ = self.chat(PAIR_ASK, fixtures.MILK)
        first, _ = self.begin_pair(chat)
        read = route._web
        with mock.patch.object(route, "_web", lambda c, sha: None if sha == first else read(c, sha)):
            result, said = self.say(chat, "One item.")
        self.assertEqual(result, "question")
        self.assertIn("resend the photos", said[0])
        self.assertFalse(chat.drafts())
        self.assertFalse(chat.kit.previewer.requests)
        self.assertEqual(chat.commits(), 0)

    def test_another_question_after_a_split_keeps_just_the_selected_picture(self):
        chat, brain = self.chat(PAIR_ASK, fixtures.MILK, pictured(photo=2, name=None, price="5.00", cost=None, qty=None),
                                pictured(photo=1, price="5.00", cost=None, qty=None))
        photos = self.begin_pair(chat)
        for answer in ("Two different products.", "Photo 2, sell for $5 each."):
            self.assertEqual(self.say(chat, answer)[0], "question")
            self.assertFalse(chat.drafts())
        self.assertEqual(self.say(chat, "Call it Whole milk.")[0], "proposed")
        self.assertEqual(brain.calls[-1][1], [brain.calls[0][1][1]])
        self.check_sale_only(chat, photos[1], "5.00 each")

    def test_price_answer_keeps_the_explicit_front_of_one_product(self):
        chat, _ = self.chat(PAIR_ASK, pictured(photo=2, price=None, cost=None, qty=None), pictured(cost=None, qty=None))
        photos = self.begin_pair(chat, "Please list this.")
        self.assertEqual(self.say(chat, "One product. Use photo 2.")[0], "question")
        self.assertFalse(chat.drafts())
        self.assertEqual(self.say(chat, "Sell for $4 each.")[0], "proposed")
        self.check_sale_only(chat, photos[1], "4.00 each", supporting=[photos[0]])

    def test_unlabelled_pair_question_cannot_reuse_the_old_sale_or_photo(self):
        ask = fixtures.act("ask_owner", None, "Should I make one card for each?")
        for reply, new_photo in (("Two different products.", False), ("Use this one instead.", True)):
            with self.subTest(reply=reply):
                chat, _ = self.chat(ask, fixtures.MILK)
                self.begin_pair(chat)
                photos = [fixtures.base.TILTED] if new_photo else []
                self.assertEqual(self.say(chat, reply, *photos)[0], "question")
                self.assertFalse(chat.drafts())
                self.assertFalse(chat.kit.previewer.requests)
                self.assertEqual(chat.commits(), 0)

    def test_unclear_grouping_can_still_be_one_item_with_the_original_figures(self):
        for unclear, reply, photo in (("They are the same.", "One product.", 2),
                                      ("They are the same.", "Photo 1 is the front, photo 2 is the back.", 1),
                                      ("Photo 1.", "One product. Use photo 1.", 1)):
            with self.subTest(unclear=unclear, reply=reply):
                chat, _ = self.chat(PAIR_ASK, fixtures.MILK, pictured(photo=photo, price=None, cost=None, qty=None))
                photos = self.begin_pair(chat)
                self.assertEqual(self.say(chat, unclear)[0], "question")
                self.assertFalse(chat.drafts())
                self.assertFalse(chat.kit.previewer.requests)
                self.assertEqual(self.say(chat, reply)[0], "proposed")
                self.assertEqual(self.priced_add(chat)["photo"], photos[photo - 1])
                self.assertEqual(chat.commits(), 0)

    def test_confirmed_split_cannot_revive_the_mixed_purchase(self):
        for split in ("Two products.", "Yes, one for each."):
            with self.subTest(split=split):
                chat, _ = self.chat(PAIR_ASK, fixtures.MILK, fixtures.MILK, pictured(photo=2, price=None, cost=None, qty=None))
                photos = self.begin_pair(chat)
                for answer in (split, "One product."):
                    self.assertEqual(self.say(chat, answer)[0], "question")
                    self.assertFalse(chat.drafts())
                    self.assertFalse(chat.kit.previewer.requests)
                self.assertEqual(self.say(chat, "Photo 2, sell for $5 each.")[0], "proposed")
                self.check_sale_only(chat, photos[1], "5.00 each")

    def test_each_product_needs_its_own_photo_and_sale_regardless_of_the_question(self):
        for question, reply in (
            ("Should I make one card for each?", "Yes, one for each."),
            ("Should I make a card for each?", "Yes, one for each."),
            ("Do you want to list these individually?", "Yes, please."),
        ):
            with self.subTest(question=question):
                chat, _ = self.chat(fixtures.act("ask_owner", None, question), fixtures.MILK,
                                    pictured(photo=2, price="4.00", cost=None, qty=None), pictured(photo=2, price="5.00"),
                                    pictured(photo=2, price="5.00", cost=None, qty=None))
                photos = self.begin_pair(chat)
                sale = "Photo 2, sell for $5 each."
                # No choice, the stale price, and the stale purchase must each stop before a card.
                for answer in (reply, sale, sale):
                    self.assertEqual(self.say(chat, answer)[0], "question")
                    self.assertFalse(chat.drafts())
                    self.assertFalse(chat.kit.previewer.requests)
                    self.assertEqual(chat.commits(), 0)
                self.assertEqual(self.say(chat, sale)[0], "proposed")
                self.check_sale_only(chat, photos[1], "5.00 each")

    def test_naming_one_of_two_items_cannot_restore_the_mixed_sale_or_purchase(self):
        for stale in (pictured(price="4.00", cost=None, qty=None), pictured(price="5.00")):
            with self.subTest(stale=stale):
                chat, _ = self.chat(PAIR_ASK, pictured(photo=2, name=None, price="5.00", cost=None, qty=None), stale)
                self.begin_pair(chat)
                self.assertEqual(self.say(chat, "Two items. Photo 2, sell for $5 each.")[0], "question")
                self.assertEqual(self.say(chat, "Call it Whole milk.")[0], "question")
                self.assertFalse(chat.drafts())
                self.assertFalse(chat.kit.previewer.requests)
                self.assertEqual(chat.commits(), 0)

    def test_grouping_answer_still_needs_the_photo_chosen_in_the_original_caption(self):
        for photo in (1, 2):
            with self.subTest(photo=photo):
                chat, _ = self.chat(PAIR_ASK, pictured(photo=photo, cost=None, qty=None))
                photos = self.begin_pair(chat, "Use picture #2, sell for $4 each.")
                result, _ = self.say(chat, "One product.")
                if photo == 2:
                    self.assertEqual(result, "proposed")
                    self.check_sale_only(chat, photos[1], "4.00 each", supporting=[photos[0]])
                else:
                    self.assertEqual(result, "question")
                    self.assertFalse(chat.drafts())
                    self.assertFalse(chat.kit.previewer.requests)
                self.assertEqual(chat.commits(), 0)

    def test_a_website_question_does_not_supply_a_new_price_or_choose_a_photo(self):
        answer = "It is not listed yet."
        chat, _ = self.chat(PAIR_ASK, fixtures.act("reply", say=answer), pictured(photo=2, price=None, cost=None, qty=None))
        photos = self.begin_pair(chat)
        self.assertEqual(self.say(chat, "Is it already on the website for $9?"), ("simple-reply", [answer]))
        self.assertFalse(chat.drafts())
        self.assertEqual(self.say(chat, "One product.")[0], "proposed")
        self.assertEqual(self.priced_add(chat)["photo"], photos[1])
        self.assertEqual(chat.commits(), 0)

    def test_named_choice_needs_its_own_price_and_a_matching_product(self):
        for name, stale in (("milk", False), ("cheese", False), ("milk", True)):
            with self.subTest(name=name, stale=stale):
                item = pictured(photo=2, price="5.00", cost="2.00" if stale else None, qty=None)
                chat, _ = self.chat(PAIR_ASK, item)
                photos = self.begin_pair(chat)
                result, _ = self.say(chat, f"Just the {name} for now, $5")
                if name == "milk" and not stale:
                    self.assertEqual(result, "proposed")
                    self.check_sale_only(chat, photos[1], "5.00 each")
                else:
                    self.assertEqual(result, "question")
                    self.assertFalse(chat.drafts())
                    self.assertFalse(chat.kit.previewer.requests)
                    self.assertEqual(chat.commits(), 0)

    def test_the_chosen_photo_and_its_private_record_stay_together_on_edit(self):
        for split, edit, update, expected in (
            (False, "Actually make it $6 each.", pictured(price="6.00", cost=None, qty=None), "proposed"),
            (True, "Actually make it $6 each.", pictured(price="6.00", cost=None, qty=None, till_too=False), "proposed"),
            (True, "Actually make it $6 each.", pictured(price="6.00"), "question"),
            (True, "Call it Oat milk.", pictured(name="Oat milk", price="4.00", cost=None, qty=None), "question"),
            (True, "Actually make it $6 each.", pictured(price="6.00", cost=None, qty=None, till_too=True), "question"),
        ):
            with self.subTest(split=split, edit=edit, update=update):
                chat, _ = self.chat(PAIR_ASK, pictured(photo=2, price=None, cost=None, qty=None), update)
                photos = self.begin_pair(chat)
                reply = "Two items. Photo 2, sell for $5 each." if split else "Same item. Use photo 2."
                self.assertEqual(self.say(chat, reply)[0], "proposed")
                (first,) = self.waiting(chat)
                self.assertEqual(self.say(chat, edit)[0], expected)
                (card,) = self.waiting(chat)
                self.assertEqual(card["code"], first["code"])
                if expected == "question":
                    self.assertEqual(card, first)
                    self.check_sale_only(chat, photos[1], "5.00 each")
                elif split:
                    self.check_sale_only(chat, photos[1], "6.00 each")
                else:
                    (op,) = json.loads(card["ops_json"])
                    self.assertEqual((op["args"]["photo"], op["args"]["sellingPrice"]), (photos[1], "6.00 each"))
                    (row,) = chat.conv.db.execute("SELECT record_json FROM intake_pending WHERE code=?", (card["code"],)).fetchone()
                    facts = json.loads(row)["answers"]
                    self.assertEqual((facts["price"], facts["cost"], facts["qty"]), ("6.00", "2.00", 50))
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
