"""Routine steps 2-3 (owner part): ask the stock count when only it is missing; one till line on the ready prompt.

Behind host setting tillSummary (default off). The count is private: it never reaches the request texts, the card
draft or the site; it waits in the job's private intake record and is shown back only on the owner's ready prompt.
"""
import json
import unittest

from hass.npp import missing, private_numbers
from hass.npp.job import Plan
from hass.npp.missing import MissingInfo, OwnerPrice
from hass.tests import test_npp_job as npp_job
from hass.tests.test_npp_identify import EXAMPLES, PINNED, runner_output
from hass.npp.identify import Identifier

JAM = dict(EXAMPLES[1])


def _reading(raw):
    return Identifier(PINNED, runner=lambda _: runner_output(raw)).read((b"fixture",)).evidence


class DecideCountTests(unittest.TestCase):
    def setUp(self):
        self.rules = MissingInfo(PINNED)
        self.reading = _reading(JAM)

    def decide(self, price=OwnerPrice("7.00", "item"), **kw):
        return self.rules.decide(self.reading, price=price, owner_texts=("raspberry jam",), **kw)

    def test_off_never_asks(self):
        decision = self.decide()
        self.assertTrue(decision.ready)
        self.assertEqual(decision.questions, ())

    def test_unknown_count_is_asked_alone_once_the_rest_is_settled(self):
        decision = self.decide(count_known=False)
        self.assertFalse(decision.ready)
        self.assertEqual(decision.questions, (("stock_qty", missing.COUNT),))
        self.assertEqual(decision.missing, ("stock_qty",))

    def test_known_count_is_ready(self):
        self.assertTrue(self.decide(count_known=True).ready)

    def test_price_question_goes_first_and_alone(self):
        decision = self.decide(price=OwnerPrice(), count_known=False)
        self.assertEqual([q for q, _ in decision.questions], ["selling_price"])

    def test_exhausted_or_answered_count_does_not_hold_the_card(self):
        self.assertTrue(self.decide(count_known=False, ask_counts={"stock_qty": 2}).ready)
        self.assertTrue(self.decide(count_known=False, answered=("stock_qty",)).ready)


class CountAnswerTests(unittest.TestCase):
    def test_bare_counts(self):
        for text, want in (("12", 12), ("twelve", 12), ("12 jars", 12), ("12 in stock", 12), ("a dozen", 12), ("40.", 40)):
            with self.subTest(text=text):
                got = private_numbers.count_answer(text)
                self.assertEqual((got.qty, got.has_qty, got.public_words, got.selling_price), (want, True, "", None))
                self.assertIn(want, got.private)

    def test_explicit_zero(self):
        for text in ("0", "zero", "0 in stock", "0 jars", "Zero."):
            with self.subTest(text=text):
                got = private_numbers.count_answer(text)
                self.assertEqual((got.qty, got.has_qty, got.public_words, got.private), (0, True, "", frozenset()))

    def test_not_a_count(self):
        for text in ("$12", "12.50", "12 dollars", "maybe 12", "about 12", "honey", "0.5", "0 or 12", "12 or 24",
                     "call it jam", "12 oz", "454 g", "2 kg", "16 ounces", "zero lb", "zero-lb", "0oz", "12 fl oz",
                     "1 gallon", "750 mL", "12 lb in stock"):
            with self.subTest(text=text):
                self.assertIsNone(private_numbers.count_answer(text))


class _CountStages(npp_job.Stages):
    """The fixture stage with the production rule shape: price first, then the count alone while the summary is on."""
    def __init__(self, editor, root, settings):
        super().__init__(editor, root)
        self.settings, self.name, self.basis = settings, "Wildflower honey", " each"  # production: "8.00 each"/"8.00 per lb"

    def render(self, work, listing):
        sha = work.request["attachments"][0]
        out = self.editor.prepare([{"op": "product.add", "args": {
            "name": self.name, "brand": "Producer not identified", "category": "pantry", "description": "Wildflower honey.",
            "photo": sha, "imageAlt": "A honey jar", "sellingPrice": f"{float(listing['price']):.2f}{self.basis}"}}])
        draft = out["draft"]
        path, digest = next(iter(draft["assets"].items()))
        return npp_job.Card(draft, npp_job.PNG, "raw", path, digest.removeprefix("sha256:"), "picture: your own photo")

    def takes_turn(self, text, state):
        return state == "asking" or super().takes_turn(text, state)

    def plan(self, work):
        plan = super().plan(work)
        slot = work.request["slots"]["intake"]
        if (plan.listing and self.settings.get("tillSummary") is True and not slot.get("qty_known")
                and "stock_qty" not in work.answered and work.ask_counts.get("stock_qty", 0) < 2):
            return Plan(questions=(("stock_qty", missing.COUNT),), identified=True)
        return plan


class TillSummaryJourneyTests(npp_job.JobTests):
    COUNT = 4271  # distinctive, so a leak is visible anywhere it lands

    def start(self, *, source=True):
        if hasattr(self, "conv"):
            self.conv.db.close()
        cfg = self.repo.state / "config.json"
        cfg.write_text(json.dumps({**json.loads(cfg.read_text()), "settings": self.settings}))
        self.scheduler, self.stages = npp_job.Scheduler(), _CountStages(self.editor, self.root, self.settings)
        self.conv = npp_job.conversation.Conversation(
            self.repo.state, self.editor, self.interpreter, lambda: self.now, photos=self, npp_stages=self.stages,
            npp_executor=self.scheduler, npp_receipt_for=self.transport.receipt_for if source else None)
        self.addCleanup(self.conv.db.close)

    def turn_on(self):
        self.settings = {**self.settings, "tillSummary": True}
        self.start()

    def public(self):
        """Everything that can become public text: the request texts and every committed site file of the new item."""
        texts = [r[0] for r in self.conv.db.execute("SELECT texts_json FROM open_requests")]
        product = next(r for r in self.repo.products() if r.get("name") == "Wildflower honey")
        return json.dumps(texts) + json.dumps({k: v for k, v in product.items() if k not in ("image", "photo", "id")})

    def card_text(self):
        (text, _, _), = self.transport.cards.values()
        return text

    def test_explicit_inventory_request_reports_no_clover_write(self):
        self.say("New inventory item", photos=1)
        self.work()
        self.assertEqual(self.say("sell $8 each"), "npp-working")
        self.work()
        self.assertIn("Clover inventory writes aren't connected here yet. Nothing was added to Clover.", self.card_text())
        self.assert_unpublished()

    def test_asks_count_then_shows_till_line_and_count_stays_private(self):
        self.turn_on()
        self.say("sell $8 each", photos=1)
        self.work()
        self.assertEqual(self.transport.texts, [missing.COUNT])
        self.assertFalse(self.transport.cards)
        self.assertEqual(self.say(str(self.COUNT)), "npp-working")
        self.work()
        text = self.card_text()
        self.assertIn("Post this? Reply yes", text)
        self.assertTrue(text.endswith(
            f"\nTill: Wildflower honey, $8.00 each, {self.COUNT} in stock (this yes does not change the till yet)."), text)
        self.confirm(1)
        self.assertEqual(self.yes(1), "approved")
        self.assertNotIn(str(self.COUNT), self.public())

    def test_count_in_the_caption_is_not_asked(self):
        self.turn_on()
        self.say("sell $8 each, have 50", photos=1)
        self.work()
        self.assertEqual(self.transport.texts, [])
        self.assertIn("\nTill: Wildflower honey, $8.00 each, 50 in stock", self.card_text())

    def test_two_unanswered_asks_send_the_card_without_a_count(self):
        self.turn_on()
        self.say("sell $8 each", photos=1)
        self.work()
        self.say("not sure")
        self.work()
        self.say("later")
        self.work()
        self.assertEqual(self.transport.texts, [missing.COUNT, missing.COUNT])
        self.assertIn("\nTill: Wildflower honey, $8.00 each, count not given", self.card_text())

    def test_explicit_zero_reply_is_a_settled_count(self):
        self.turn_on()
        self.say("sell $8 each", photos=1)
        self.work()
        self.assertEqual(self.say("0"), "npp-working")
        self.work()
        self.assertEqual(self.transport.texts, [missing.COUNT])  # asked once: zero settles it
        self.assertIn("\nTill: Wildflower honey, $8.00 each, 0 in stock (", self.card_text())

    def test_package_measurements_leave_stock_unknown_through_both_asks(self):
        self.turn_on()
        self.say("454 g; sell $8 each", photos=1)
        self.work()
        self.assertEqual(self.transport.texts, [missing.COUNT])
        self.assertFalse(self.transport.cards)
        for reply in ("16 ounces", "stock 750 mL"):
            self.assertEqual(self.say(reply), "npp-working")
            self.work()
            self.assertEqual(self.transport.texts, [missing.COUNT, missing.COUNT])
            if reply == "16 ounces":
                self.assertFalse(self.transport.cards)
        text = self.card_text()
        self.assertIn("\nTill: Wildflower honey, $8.00 each, count not given", text)
        self.assertNotIn(" in stock", text)
        self.assert_unpublished()

    def test_reply_with_measurement_and_explicit_piece_count_uses_only_pieces(self):
        self.turn_on()
        self.say("sell $8 each", photos=1)
        self.work()
        self.assertEqual(self.transport.texts, [missing.COUNT])
        self.assertEqual(self.say(f"12 oz; {self.COUNT} jars"), "npp-working")
        self.work()
        self.assertEqual(self.transport.texts, [missing.COUNT])
        self.assertIn(f"\nTill: Wildflower honey, $8.00 each, {self.COUNT} in stock", self.card_text())
        texts = json.dumps([r[0] for r in self.conv.db.execute("SELECT texts_json FROM open_requests")])
        self.assertNotIn(str(self.COUNT), texts)
        self.assertNotIn("12 oz", texts)
        self.assert_unpublished()

    def test_per_lb_basis_is_shown(self):
        self.turn_on()
        self.stages.basis = " per lb"
        self.say("sell $8 each, have 50", photos=1)
        self.work()
        self.assertIn("\nTill: Wildflower honey, $8.00 per lb, 50 in stock (", self.card_text())

    def test_a_bare_price_reads_as_each_like_the_till(self):
        self.turn_on()
        self.stages.basis = ""
        self.say("sell $8 each, have 50", photos=1)
        self.work()
        self.assertIn("\nTill: Wildflower honey, $8.00 each, 50 in stock (", self.card_text())

    def test_off_by_default_no_question_no_till_line(self):
        self.say("sell $8 each", photos=1)
        self.work()
        self.assertEqual(self.transport.texts, [])
        self.assertNotIn("Till:", self.card_text())

    def test_a_name_that_breaks_a_voice_rule_drops_only_the_till_line(self):
        self.turn_on()
        self.stages.name = "Fixture honey"  # 'fixture' is a word Hass never says
        self.say("sell $8 each, have 50", photos=1)
        self.work()
        text = self.card_text()
        self.assertTrue(text.startswith("Post this? Reply yes "), text)
        self.assertNotIn("Till:", text)


for _name in [n for n in dir(npp_job.JobTests) if n.startswith("test")]:
    setattr(TillSummaryJourneyTests, _name, None)  # only this file's journeys run here; JobTests runs in its own module


if __name__ == "__main__":
    unittest.main()
