"""HASS-LLM-INTAKE-1: the listing intake read by the model (a scripted stand-in here), with every rail kept in code.

Real Conversation + dispatcher + editor on the throwaway repo (hass.tests.test_item_add_dispatch.Chat). The only stand-ins
are the photo label reader (a recorded reply) and the brain (scripted JSON answers run through the real parser). The fixtures
paraphrase the owner's 2026-11-30 test; no private chat text is copied here.
Run: python3 -B -m unittest hass.tests.test_intake_llm -v
"""
from contextlib import closing, contextmanager
import json
import os
import sqlite3
from types import SimpleNamespace
import unittest
from unittest import mock

from hass.clover.chat import TillDesk
from hass.skills import intake_llm
from hass.skills import item_intake as ii
from hass.tests import test_item_add_dispatch as base
from hass.tests.test_clover_chat import BLOCK, seed
from hass.tests.test_label_reader import reader, recorded

MIX = {"name": "Buttermilk Pancake & Waffle Mix", "brand": "Sample Mill Co", "category": "pantry",
       "product_type": "Pancake and waffle mix", "size": "32 oz (2 lb)",
       "description": "A carton of pancake and waffle mix with a stack of pancakes on the front."}
# Paraphrase of the failing message: a photo, what he paid, how many, the selling price, and "make a new listing".
CAPTION = "Got 30 boxes of these at $1 each and want to sell them for $2. Use this picture to make a new listing on the site."
OLD_LOOP = "Which part of the listing should change"


def answer(intent="new_listing", reply="Here is the new listing.", **fields):
    listing = {"name": None, "brand": None, "category": None, "description": None, "price": None, "unit": None,
               "availability": None}
    private = {"cost": None, "quantity": None, "supplier": None}
    for key, value in fields.items():
        (private if key in private else listing)[key] = value
    return json.dumps({"reply_text": reply, "intent": intent, "listing": listing, "private": private, "missing_fields": []})


NEW = answer(name="Buttermilk Pancake & Waffle Mix", brand="Sample Mill Co", category="pantry",
             description="Buttermilk pancake and waffle mix in a 32 oz carton.", price="2.00", unit="each",
             cost="1.00", quantity=30)


class Brain:
    """Scripted model: each call takes the next raw text (None = the call failed) and runs it through the real parser."""

    def __init__(self, *raws):
        self.raws, self.calls = list(raws), []

    def __call__(self, payload, image=None):
        self.calls.append((payload, image))
        raw = self.raws.pop(0) if self.raws else None
        return None if raw is None else intake_llm.parse(raw)


class LlmIntake(unittest.TestCase):
    def test_open_listing_routes_explicit_till_reads_on_a_read_only_desk(self):
        chat, brain = self.chat(answer(intent="edit_listing", reply="ok", price="3.00", quantity=3))
        self.assertEqual(chat.say("", base.JAR)[0], "question")
        request = chat.live()
        state = chat.kit.repo.state
        seed(state, now=chat.conv._now())
        chat.conv.till = TillDesk(state, BLOCK)

        for words, expected in (
            ("How many Hass avocado on the till?", "Hass avocado: 40 in the till."),
            ("Is Hass avocado in stock on the till?", "Yes, Hass avocado: 40 in the till."),
            ("Stock count of Hass avocado in the till", "Hass avocado: 40 in the till."),
        ):
            with self.subTest(words=words):
                self.assertEqual(chat.say(words), ("till-read", [expected]))
                self.assertEqual(chat.live(), request)
        self.assertEqual(len(brain.calls), 0)
        self.assertEqual(chat.commits(), 0)

    def test_open_listing_routes_explicit_till_words_but_keeps_quantity_answers(self):
        code = "1a2b3c4d"
        chat, brain = self.chat(answer(intent="edit_listing", reply="ok", price="3.00", quantity=3))
        self.assertEqual(chat.say("", base.JAR)[0], "question")
        request = chat.live()

        @contextmanager
        def locked():
            with closing(sqlite3.connect(":memory:")) as db:
                db.execute("CREATE TABLE changes(code, sender, chat)")
                db.execute("INSERT INTO changes VALUES (?, ?, ?)", (code, base.testkit.OWNER, base.testkit.CHAT))
                yield db

        till = TillDesk(chat.kit.repo.state, BLOCK, read=lambda *_: (None, True),
                        engine=SimpleNamespace(journal=SimpleNamespace(locked=locked)))
        chat.conv.till = till
        with mock.patch.object(till, "answer", return_value="Nothing changed on the till.") as respond:
            cases = (("hide saffron on the till", "till-draft"),
                     ("new till item: saffron", "till-draft"), (f"undo {code}", "till-undo"),
                     ("take saffron off the till", "till-draft"),
                     ("delete saffron from the till permanently", "till-draft"),
                     ("permanently remove saffron from the till", "till-draft"))
            for words, expected in cases:
                with self.subTest(words=words):
                    self.assertEqual(chat.say(words)[0], expected)
                    self.assertEqual(chat.live(), request)
            self.assertEqual(respond.call_count, len(cases))
            self.assertEqual(brain.calls, [])
            self.assertEqual(chat.say("set quantity to 3")[0], "proposed")
            self.assertEqual(respond.call_count, len(cases))
        self.assertEqual(len(brain.calls), 1)
        self.assertEqual(chat.commits(), 0)

    def test_delivered_preview_reminder_uses_the_current_code(self):
        # The model can talk about waiting for the card even after it arrives. The same
        # question while a newer draft is unsent must not remind the owner of either code.
        waiting = answer('question', 'Reply when the card appears.')
        edit = answer('edit_listing', 'Done.', name='Pancake Mix')
        chat, _ = self.chat(NEW, waiting, edit, waiting, waiting)
        self.assertEqual(chat.say(CAPTION, base.JAR)[0], 'proposed')
        code = chat.live()['draft_code']
        _, (said,) = chat.say('Did you send the preview?')
        delivered = f'I sent the preview above. Reply yes {code} to post it.'
        self.assertEqual(said, delivered)
        with mock.patch.object(chat.conv, 'flush', return_value=0):
            self.assertEqual(chat.say('call it Pancake Mix')[0], 'proposed')
            self.assertEqual(chat.live()['draft_code'], code)
            chat.say('Did you send this new preview?')
        _, pending_question = chat.conv.outbox.unsent()
        self.assertNotIn(code, pending_question['text'])
        self.assertNotIn('I sent the preview', pending_question['text'])
        chat.conv.flush(chat.out)
        _, (said,) = chat.say('Has the new preview been sent?')
        self.assertEqual(said, delivered)

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {intake_llm.FLAG: "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def chat(self, *raws, details=MIX):
        chat = base.Chat([base.JAR], None, {"itemIntake": True})
        chat.base_commits = int(base.testkit._git(chat.kit.wt, "rev-list", "--count", "HEAD"))
        chat.conv.labels, _ = reader(recorded(details))
        chat.conv.intake_brain = brain = Brain(*raws)
        self.addCleanup(chat.close)
        return chat, brain

    def product(self, chat, name):
        products = json.loads((chat.kit.wt / "hass/content/products.json").read_text())["products"]
        return next(p for p in products if p["name"] == name)

    def assert_card(self, chat, said, *words):
        self.assertEqual(chat.live()["state"], "drafted", said)
        code = chat.live()["draft_code"]
        text = "\n".join(said)
        self.assertIn("yes " + code, text)
        for word in words:
            self.assertIn(word, text)
        self.assertNotIn(OLD_LOOP, text)
        self.assertEqual(chat.commits(), 0)
        return code

    def test_owner_failing_case_photo_caption_new_listing_gives_one_card(self):
        chat, brain = self.chat(NEW)
        disposition, said = chat.say(CAPTION, base.JAR)
        self.assertEqual(disposition, "proposed", said)
        code = self.assert_card(chat, said, "Buttermilk Pancake & Waffle Mix", "$2.00", "cost $1.00", "quantity 30")
        self.assertEqual(len(brain.calls), 1)
        payload, image = brain.calls[0]
        self.assertEqual(payload["conversation"], [CAPTION])  # the model reads his raw words, numbers included
        self.assertEqual(payload["photo_label_reading"]["name"], MIX["name"])
        self.assertTrue(image)  # and the photo itself
        self.assertNotIn("$", json.dumps(chat.live()["texts"]))  # public owner words stay free of money
        got = chat.live()["slots"]["intake"]
        self.assertEqual((got["price"], got["cost"], got["qty"]), ("2.00", "1.00", 30))
        self.assertEqual(code, chat.drafts()[-1]["code"])

    def test_photo_without_words_asks_price_then_price_only_reply_makes_the_card(self):
        chat, brain = self.chat(answer(intent="edit_listing", reply="Got it.", price="3.00", unit="each"))
        disposition, said = chat.say("", base.JAR)
        self.assertEqual(disposition, "question", said)
        self.assertIn("What price should it sell for?", said[-1])
        self.assertEqual(brain.calls, [])  # nothing said yet: no model call
        disposition, said = chat.say("3 bucks")
        self.assertEqual(disposition, "proposed", said)
        self.assert_card(chat, said, "$3.00")
        self.assertEqual(brain.calls[0][0]["conversation"], ["3 bucks"])

    def test_edit_keeps_the_same_code_and_only_changes_what_he_asked(self):
        chat, brain = self.chat(NEW, answer(intent="edit_listing", reply="Done.", name="Pancake Mix", price="2.50"))
        _, said = chat.say(CAPTION, base.JAR)
        code = self.assert_card(chat, said)
        disposition, said = chat.say("call it Pancake Mix and make it 2.50")
        self.assertEqual(disposition, "proposed", said)
        self.assertEqual(self.assert_card(chat, said, "Pancake Mix", "$2.50", "cost $1.00"), code)
        self.assertEqual(brain.calls[1][0]["current_draft"]["name"], "Buttermilk Pancake & Waffle Mix")

    def test_yes_publishes_only_public_fields_then_undo(self):
        chat, _ = self.chat(NEW)
        _, said = chat.say(CAPTION, base.JAR)
        code = self.assert_card(chat, said)
        chat.say("yes " + code)
        self.assertEqual(chat.commits(), 1)
        product = self.product(chat, "Buttermilk Pancake & Waffle Mix")
        self.assertEqual(product["sellingPrice"], "2.00 each")
        published = json.dumps(product)
        for private in ("1.00", "cost", "qty", "quantity", "supplier", "Got 30"):
            self.assertNotIn(private, published)
        chat.say("undo")
        chat.say("yes " + chat.drafts()[-1]["code"])
        self.assertEqual(chat.commits(), 2)
        names = [p["name"] for p in json.loads((chat.kit.wt / "hass/content/products.json").read_text())["products"]
                 if p.get("status") == "active"]
        self.assertNotIn("Buttermilk Pancake & Waffle Mix", names)

    def test_private_fields_never_reach_the_listing_even_if_the_model_puts_them_in_prose(self):
        leaky = answer(name="Pancake Mix", category="pantry", price="2.00", unit="each", cost="1.00", quantity=30,
                       supplier="Acme Wholesale", description="We paid $1 a box and have 30 left.")
        chat, _ = self.chat(leaky)
        _, said = chat.say(CAPTION, base.JAR)
        code = self.assert_card(chat, said)
        ops = chat.drafts()[-1]["ops_json"]
        for private in ("paid", "Acme", "supplier", "1.00"):
            self.assertNotIn(private, ops)
        chat.say("yes " + code)
        published = json.dumps(self.product(chat, "Pancake Mix"))
        for private in ("paid", "Acme", "1.00", "30 left"):
            self.assertNotIn(private, published)

    def test_stop_and_cancel_win_without_a_model_call(self):
        chat, brain = self.chat(NEW)
        _, said = chat.say(CAPTION, base.JAR)
        code = self.assert_card(chat, said)
        disposition, said = chat.say("stop")
        self.assertEqual(len(brain.calls), 1)  # code reads stop, never the model
        chat.say("yes " + code)
        self.assertEqual(chat.commits(), 0, said)
        disposition, said = chat.say("cancel")
        self.assertEqual(len(brain.calls), 1)

    def test_a_question_gets_the_model_answer_and_changes_nothing(self):
        chat, brain = self.chat(NEW, answer(intent="question", reply="It will show under Pantry on the website.",
                                                 name="Some Other Name", price="9.00"))
        _, said = chat.say(CAPTION, base.JAR)
        code = self.assert_card(chat, said)
        before = chat.drafts()[-1]["draft_hash"]
        disposition, said = chat.say("which shelf will it be on?")
        self.assertEqual(said, ["It will show under Pantry on the website."])
        self.assertEqual(chat.drafts()[-1]["draft_hash"], before)
        self.assertEqual(chat.live()["draft_code"], code)

    def test_invalid_model_output_asks_one_specific_question_and_never_loops(self):
        chat, brain = self.chat("not json at all", '{"reply_text": "ok"}', None)
        disposition, said = chat.say("", base.JAR)
        self.assertIn("What price should it sell for?", said[-1])
        replies = []
        for text in ("make a new listing please", "for the website", "sell it"):
            disposition, said = chat.say(text)
            self.assertEqual(disposition, "question", said)
            replies += said
        self.assertEqual(len(brain.calls), 3)
        for said in replies:
            self.assertIn(intake_llm.NOT_READ, said)
            self.assertIn("What price should it sell for?", said)
            self.assertNotIn(OLD_LOOP, said)
        self.assertEqual(chat.live()["asked_slot"], ii.PREFIX + "price")
        self.assertEqual(chat.commits(), 0)

    def test_switch_off_restores_the_word_rule_intake(self):
        with mock.patch.dict(os.environ, {intake_llm.FLAG: "0"}):
            chat, brain = self.chat(NEW)
            chat.say("bought 100 at $1, sell for $2", base.JAR)
            self.assertEqual(brain.calls, [])
            self.assertFalse(intake_llm.active(chat.conv))

    def test_a_resent_photo_read_in_other_words_still_makes_the_card(self):
        # AGE-1733: a second read of the same photo must support the new card's label wording.
        # Use a synthetic caption that contains the quantity, purchase price, and selling price, but no product name.
        renamed = {**MIX, "name": "Sample Mill Buttermilk Pancake Mix"}
        chat, brain = self.chat(NEW, answer(name=renamed["name"], brand="Sample Mill Co", category="pantry",
                                            description="Buttermilk pancake and waffle mix in a 32 oz carton.",
                                            price="2.00", unit="each", cost="0.65", quantity=24))
        self.assert_card(chat, chat.say(CAPTION, base.JAR)[1])
        self.assertEqual(chat.say("cancel")[0], "cancelled")
        chat.conv.labels, _ = reader(recorded(renamed))
        disposition, said = chat.say("Picked up two dozen for 65 cents each; I'll sell them for two dollars apiece.", base.JAR)
        self.assertEqual(disposition, "proposed", said)
        self.assert_card(chat, said, renamed["name"], "$2.00")
        args = json.loads(chat.drafts()[-1]["ops_json"])[0]["args"]
        self.assertIn(renamed["name"], args["labelText"])
        self.assertNotIn("0.65", json.dumps(args))
        self.assertTrue(brain.calls[-1][1])  # the re-sent photo reached the intake model
        self.assertEqual(len(brain.calls), 2)


class Parse(unittest.TestCase):
    def test_strict_shape_and_values(self):
        good = intake_llm.parse("```json\n" + NEW + "\n```")
        self.assertEqual(good["listing"]["price"], "2.00")
        self.assertEqual(good["private"]["quantity"], 30)
        self.assertEqual(intake_llm.parse(answer(price="$4"))["listing"]["price"], "4.00")
        self.assertEqual(intake_llm.parse(answer(category="Pantry"))["listing"]["category"], "pantry")
        self.assertIsNone(intake_llm.parse(answer(category="weapons"))["listing"]["category"])
        dropped = intake_llm.parse(answer(name="x" * 200, description="<b>$5</b>", price="2"))  # one bad field is dropped
        self.assertEqual((dropped["listing"]["name"], dropped["listing"]["description"], dropped["listing"]["price"]),
                         (None, None, "2.00"))
        for bad in ("", "nope", "[]", '{"reply_text": "x"}', answer(intent="publish"), answer(price="free"),
                    answer(price="-1"), answer(quantity=True), answer(name=5), answer(reply="")):
            with self.subTest(bad=bad[:40]):
                self.assertIsNone(intake_llm.parse(bad))

    def test_flag_default_on_and_off_words(self):
        self.assertTrue(intake_llm.flag_on({}))
        for off in ("0", "off", "false", "no"):
            self.assertFalse(intake_llm.flag_on({intake_llm.FLAG: off}))

    def test_brain_uses_the_codex_runner_request_shape(self):
        seen = []
        brain = intake_llm.Brain("gpt-x", "low", runner=lambda req: seen.append(req) or {"ok": True, "text": NEW})
        self.assertEqual(brain({"conversation": ["hi"]}, b"\xff\xd8jpg")["intent"], "new_listing")
        req, = seen
        self.assertEqual(set(req), {"model", "effort", "instructions", "text", "images", "timeout"})
        self.assertTrue(req["images"][0].startswith("data:image/jpeg;base64,"))
        self.assertTrue(5 <= req["timeout"] <= 20)
        failed = intake_llm.Brain("gpt-x", runner=lambda req: {"ok": False, "code": "timeout"})
        self.assertIsNone(failed({"conversation": ["hi"]}))
        self.assertEqual(failed.last_error, "timeout")
        self.assertIsNone(intake_llm.brain_for({"api": "openai", "model": "m"}))
        self.assertIsInstance(intake_llm.brain_for({"api": "codex", "model": "m", "effort": "low"}), intake_llm.Brain)


if __name__ == "__main__":
    unittest.main()
