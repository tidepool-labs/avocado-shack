"""CLOVER-ROUTE-1: a till sentence is never read as an answer to an open listing intake.

With a listing request open (the model intake on, HASS-LLM-INTAKE-1), the owner's fixed till changes (`new hidden item: ...`,
`set <SKU> to N`, `hide <item> on the till`) and his own till code words (`undo CODE`) must reach the till first, exactly as with
no request open; the listing model never reads them. The till is a recording stand-in (only routing is checked here; the real
till sentences are covered by the test_clover_* suites). Synthetic fixtures only.
Run: python3 -B -m unittest hass.tests.test_intake_llm_till_route -v
"""
import os
import unittest
from unittest import mock

from hass.skills import intake_llm
from hass.tests import test_intake_llm as tl
from hass.tests import test_item_add_dispatch as base

CODE = "1a2b3c4d"
SENTENCES = (("new hidden item: TESTITEM, 0.01, pantry", "till-draft"), ("set TESTSKU1 to 3", "till-draft"),
             ("hide TESTITEM on the till", "till-draft"), ("undo " + CODE, "till-undo"))


class Till:
    """Claims the fixed sentences above (as TillDesk.parse does) and `undo CODE` as this sender's code (as TillDesk.first does)."""
    HELP = SITE_MOVED = SITE_NOT_YET = ""

    def __init__(self):
        self.engine, self.asked = object(), []

    def first(self, text, sender, chat):
        self.asked.append(text)
        return ("undo", CODE) if text == "undo " + CODE else None

    def parse(self, text):
        t = text.lower()
        return ("till", "new", "x", None) if t.startswith(("new hidden item:", "set ")) or t.endswith(" on the till") else None

    def answer(self, till, now, **kw):
        return "till " + till[0]


class TillBeforeListing(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {intake_llm.FLAG: "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def chat(self, open_request, till=True):
        chat = base.Chat([base.JAR], None, {"itemIntake": True})
        self.addCleanup(chat.close)
        chat.conv.labels, _ = tl.reader(tl.recorded(tl.MIX))
        chat.conv.intake_brain = brain = tl.Brain(*[tl.answer(intent="edit_listing", reply="ok", price="3.00")] * 3)
        chat.conv.till = Till() if till else None
        if open_request:
            disposition, said = chat.say("", base.JAR)  # a photo with no words: the listing stays open, asking the price
            self.assertEqual(disposition, "question", said)
        return chat, brain

    def test_till_sentences_reach_the_till_with_a_listing_open(self):
        for open_request in (False, True):
            for text, want in SENTENCES:
                with self.subTest(open_request=open_request, text=text):
                    chat, brain = self.chat(open_request)
                    disposition, _ = chat.say(text)
                    self.assertEqual(disposition, want)
                    self.assertEqual(brain.calls, [])
                    self.assertIn(text, chat.conv.till.asked)
                    if open_request:
                        self.assertIsNotNone(chat.live())  # the open listing is kept, untouched, for his next answer

    def test_listing_answers_still_reach_the_listing(self):
        chat, brain = self.chat(True)
        disposition, said = chat.say("3 bucks")
        self.assertEqual(disposition, "proposed", said)
        self.assertEqual(len(brain.calls), 1)

    def test_without_a_writable_till_the_open_listing_reads_it_as_before(self):
        chat, brain = self.chat(True, till=False)
        disposition, _ = chat.say("set TESTSKU1 to 3")
        self.assertEqual(disposition, "proposed")
        self.assertEqual(len(brain.calls), 1)


if __name__ == "__main__":
    unittest.main()
