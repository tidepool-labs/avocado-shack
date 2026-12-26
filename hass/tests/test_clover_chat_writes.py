"""HASS-CLOVER-4: the owner's till changes by fixed words in the chat: a draft with a code, `yes <code>` applies it through the CLOVER-3
engine (read back and journalled), a count reaching 0 carries the website word under the same yes, and its undo restores it through the
normal site path. Synthetic till only (a stateful fake transport), a fake token file in a temp folder, sockets patched.
Run: python3 -m unittest discover -s hass/tests -p 'test_clover_chat_writes.py' -v
"""
import json
import os
import re
import sqlite3
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from hass import cloud_codex, conversation, editor
from hass.clover import approvals as till_approvals, chat, client as cl
from hass.clover.client import CloverWriteClient
from hass.clover.config import from_settings
from hass.content_model import shop_today
from hass.tests.test_clover_apply import Till
from hass.tests.test_clover_chat import BLOCK, seed
from hass.tests.test_clover_client import FAKE_TOKEN, NoNetwork
from hass.tests.test_clover_one_item import NewItemTill
from hass.tests.test_conversation import CHAT, OWNER, STRANGER, ConversationTestCase

CAP = ("I have already made 20 changes to the till today, which is my daily limit. Nothing was changed. "
       "The count starts again at midnight Pacific.")


class TillWriteChat(NoNetwork, ConversationTestCase):
    def setUp(self):
        super().setUp()
        for p in (mock.patch.object(conversation.Outbox, "strict", True),
                  mock.patch.object(cloud_codex.Runner, "__call__", side_effect=AssertionError("runner called"))):
            self.runner = p.start()
        self.addCleanup(mock.patch.stopall)
        self.state = Path(self.repo.state)
        seed(self.state)
        keys = tempfile.TemporaryDirectory()
        self.addCleanup(keys.cleanup)
        os.chmod(keys.name, 0o700)
        token = Path(keys.name) / "write.token"
        token.write_text(FAKE_TOKEN)
        token.chmod(0o600)
        read = Path(keys.name) / "read.token"
        read.write_text(FAKE_TOKEN)
        read.chmod(0o600)
        self.block = {**BLOCK, "tokenFile": str(read), "writeTokenFile": str(token), "writes": True, "liveApproved": True,
                      "categoryMap": {"pantry": "Pantry"}}
        self.till = Till()
        engine = chat.BundleEngine(self.state, from_settings(self.block),
                                   lambda t, check=None: CloverWriteClient("FAKEMERCH0001", t, self.till, min_interval=0, check=check),
                                   mike=(OWNER, CHAT))
        self.conv = self.open(conversation.Editor(str(self.state)))
        self.conv.till = self.desk = chat.TillDesk(str(self.state), self.block, engine=engine)
        self.calls, real = [], self.interp.interpret
        self.interp.interpret = lambda text, *a, **k: (self.calls.append(text), real(text, *a, **k))[1]

    def item(self, iid):
        return self.till.items[iid]

    def draft(self, text):
        self.assertEqual(self.say(text), "till-draft", text)
        reply = self.replies()[0]
        return reply, re.search(r"Reply yes ([0-9a-f]{8}) to do this", reply)[1]

    def yes(self, code):
        self.assertEqual(self.say(f"yes {code}"), "till-approved")
        return self.replies()

    def journal(self):
        with self.desk.engine.journal.locked() as db:
            return [dict(r) for r in db.execute("SELECT code, status, sender, chat FROM changes")]

    def site_word(self, pid):
        products = json.loads((self.repo.wt / "hass/content/products.json").read_text("utf-8"))["products"]
        return next(p for p in products if p["id"] == pid).get("available")

    def site(self, *ops):   # a website change through the editor's own prepare and apply (the shelf check, or a newer word)
        out = editor.prepare({"ops": [{"op": op, "args": args} for op, args in ops]}, state=str(self.state))
        self.assertEqual(editor.apply(out["draft"]["change_id"], out["draft"]["draft_hash"], state=str(self.state))["result"], "applied")

    def link_eggs(self, shelf=True):
        products = json.loads((self.repo.wt / "hass/content/products.json").read_text("utf-8"))["products"]
        pid = next(p["id"] for p in products if p.get("status", "active") == "active")
        links = self.state / "clover" / "links.json"
        links.write_text(json.dumps({pid: {"cloverId": "FAKEITEM00003", "sku": "EGG12"}}))
        links.chmod(0o600)
        if shelf: self.site(("store.confirm_selection", {}))   # noqa: E701 - the editor's own today
        return pid

    def test_counts_by_text_belong_to_the_moment_they_were_sent(self):
        """A message that comes in late: an item sold after he sent it is left out, whatever the time is now. No model reads the counts."""
        sent, hour = self.now, timedelta(hours=1)
        for iid, sold in (("FAKEITEM00002", sent - hour), ("FAKEITEM00001", sent + hour / 2)):
            self.item(iid)["itemStock"] = {"quantity": -4, "modifiedTime": int(sold.timestamp() * 1000)}
        self.now = sent + hour
        avocado, oil = "count on the till: Hass avocado 30", "count on the till: Sunshine olive oil 7"
        for n, (text, received, says) in enumerate(((avocado, sent.isoformat(), ""), (oil, sent.isoformat(), "Sunshine olive oil was sold, or counted again, after that shelf count"),
                                                    (avocado, "", "can't tell when you sent"), (avocado, (sent + 3 * hour).isoformat(), "can't tell when you sent"))):
            with self.subTest(text=text, received=received):
                self.assertEqual(self.conv.handle(conversation.Inbound(f"late{n}", CHAT, OWNER, text, False, "new", received)), "till-draft")
                reply = self.replies()[0]
                if n:
                    self.assertIn(says, reply)
                    self.assertNotIn("Reply yes", reply)
                    continue
                self.assertIn("Hass avocado: count -4 -> 30", reply)
                code = re.search(r"Reply yes ([0-9a-f]{8})", reply)[1]
        self.assertIn("Done and read back: 1.", self.yes(code)[0])
        self.assertEqual([self.item(i)["itemStock"]["quantity"] for i in ("FAKEITEM00002", "FAKEITEM00001")], [30, -4])
        self.assertEqual(self.calls, [])

    def test_each_kind_gives_a_draft_then_one_yes_applies_and_reads_back(self):
        cases = (("received 12 Sunshine olive oil", "  Count: 12 -> 24", lambda: "Sunshine olive oil now shows 24",
                  lambda: self.item("FAKEITEM00001")["itemStock"]["quantity"] == 24),
                 ("set Hass avocado to 7", "  Count: 40 -> 7", lambda: "Hass avocado now shows 7",
                  lambda: self.item("FAKEITEM00002")["itemStock"]["quantity"] == 7),
                 ("new item: Lemon curd, 8.50, pantry", "Did you mean to add this to the till?",
                  lambda: "Lemon curd is in it, SKU " + self.item("NEWITEM")["sku"], lambda: self.item("NEWITEM")["price"] == 850),
                 ("change price of Hass avocado to 2.00", "  Price: $1.50 -> $2.00 each (+33.3%)", lambda: "Hass avocado now costs $2.00",
                  lambda: self.item("FAKEITEM00002")["price"] == 200),
                 ("hide Hass avocado on the till", "  On the till: showing -> hidden", lambda: "Hass avocado is hidden",
                  lambda: self.item("FAKEITEM00002")["hidden"] is True),
                 ("show Old honey jar on the till", "  On the till: hidden -> showing", lambda: "Old honey jar is showing",
                  lambda: self.item("FAKEITEM00004")["hidden"] is False))
        for text, line, done, applied in cases:
            with self.subTest(text=text):
                reply, code = self.draft(text)
                self.assertIn(line, reply.splitlines())
                self.assertTrue(reply.endswith(f"Reply yes {code} to do this, or no {code} to drop it. Nothing changes until you say yes."))
                out = self.yes(code)
                self.assertEqual(out, [f"Done, and I read the till back: {done()}. To put it back, say undo {code}."])
                self.assertTrue(applied())
                self.assertEqual(self.journal()[-1]["status"], "applied")
        self.assertEqual((self.calls, self.drafts(), self.runner.called), ([], [], False))   # no interpreter, runner or site draft

    def sold(self, iid):
        return tuple(self.item(iid).get(k) for k in ("price", "priceType", "unitName"))

    def test_sell_by_the_pound_or_each_and_back(self):
        """Price and unit go together in one call with nothing else in it, and the undo puts both back (also a price typed at the register)."""
        for iid, text, now, after, body, back in (
                ("FAKEITEM00002", "Sell Hass avocado by the pound at 3.99.", "$1.50 each", "$3.99 per lb", {"price": 399, "priceType": "PER_UNIT", "unitName": "lb"},
                 {"price": 150, "priceType": "FIXED"}),
                ("FAKEITEM00005", "sell Heirloom tomatoes each for $2", "$3.99 per lb", "$2.00 each", {"price": 200, "priceType": "FIXED"},
                 {"price": 399, "priceType": "PER_UNIT", "unitName": "lb"}),
                ("FAKEITEM00006", "sell Market special (ring up price) by the lb at 5.00", "at a price typed at the register", "$5.00 per lb",
                 {"price": 500, "priceType": "PER_UNIT", "unitName": "lb"}, {"priceType": "VARIABLE"})):
            with self.subTest(text=text):
                was = dict(self.item(iid))
                reply, code = self.draft(text)
                self.assertIn(f"  Now: {now}", reply.replace("“", "").replace("”", "").splitlines())
                self.assertIn(f"  After: {after}", reply.replace("“", "").replace("”", "").splitlines())
                self.assertEqual("it means pounds" in reply or "it means single items" in reply, "itemStock" in was)
                self.assertIn(f"is now sold at {after}", self.yes(code)[0].replace("“", "").replace("”", ""))
                self.assertEqual({k: self.item(iid).get(k) for k in body}, body)
                self.assertEqual(self.say(f"undo {code}"), "till-undo")
                undo = re.search(r"Reply yes ([0-9a-f]{8})", self.replies()[0])[1]
                self.assertIn("is now sold", self.yes(undo)[0])
                self.assertEqual(self.item(iid)["priceType"], was["priceType"])
                if was["priceType"] != "VARIABLE":
                    self.assertEqual(self.item(iid)["price"], was["price"])
                self.assertEqual([json.loads(r.body) for r in self.till.seen if r.method != "GET"][-2:], [body, back])
                self.assertEqual({k: v for k, v in self.item(iid).items() if k not in ("price", "priceType", "unitName", "modifiedTime")},
                                 {k: v for k, v in was.items() if k not in ("price", "priceType", "unitName", "modifiedTime")})
        self.assertEqual((self.calls, self.drafts(), self.runner.called), ([], [], False))

    def test_a_cost_the_till_does_not_say_is_never_a_zero(self):
        """Left out, empty or odd: no draft; and at either look of a yes, forward and undo, nothing is written over it. A real 0 is "not filled in"."""
        iid, text, odd = "FAKEITEM00005", "Heirloom tomatoes costs us 2.10", (None, "180", -5, 1.5, True, {})
        for cost in ("left out", *odd):
            with self.subTest(cost=cost):
                self.item(iid)["cost"] = cost
                if cost == "left out":
                    del self.item(iid)["cost"]
                self.assertEqual(self.say(text), "till-draft")
                reply = self.replies()[0]
                self.assertIn("didn't tell me what", reply)
                self.assertNotIn("Reply yes", reply)
        for start in (0, 180):
            for undo in (False, True):
                for cost in odd:
                    with self.subTest(start=start, undo=undo, cost=cost):
                        self.new_day()
                        self.item(iid)["cost"] = start
                        _, code = self.draft(text)
                        if undo:
                            self.yes(code)
                            self.say(f"undo {code}")
                            code = re.search(r"Reply yes ([0-9a-f]{8})", self.replies()[0])[1]
                        writes = len([r for r in self.till.seen if r.method != "GET"])
                        with self.cut_in(iid, {"cost": cost}, look=1):   # after the first look, so the last one sees it
                            self.assertIn("The till changed", self.yes(code)[0])
                        self.assertEqual((len([r for r in self.till.seen if r.method != "GET"]), self.item(iid)["cost"]), (writes, cost))
        self.new_day()
        self.item(iid)["cost"] = 180
        _, code = self.draft(text)
        del self.item(iid)["cost"]   # gone before the first look
        self.assertIn("The till changed", self.yes(code)[0])

    def test_what_an_item_costs_him_and_back(self):
        self.item("FAKEITEM00005")["cost"] = 0   # as Clover keeps it when nobody filled it in
        for text, line, undo_line, sent in (("Hass avocado costs us 0.75.", "$0.60 each -> $0.75 each", "$0.75 each -> $0.60 each", (75, 60)),
                                            ("Heirloom tomatoes costs us $2.10 per lb", "not filled in -> $2.10 per lb", "$2.10 per lb -> not filled in", (210, 0))):
            with self.subTest(text=text):
                reply, code = self.draft(text)
                self.assertIn(f"  Your cost: {line}", reply.replace("“", "").replace("”", "").splitlines())
                self.assertIn("never goes on the website", reply)
                self.assertIn("in the very second I write, theirs is replaced.", reply)
                self.assertIn(f"now costs you ${sent[0] / 100:.2f}", self.yes(code)[0])
                self.assertEqual(self.say(f"undo {code}"), "till-undo")
                back = self.replies()[0]
                self.assertIn(f"  Your cost: {undo_line}", back.replace("“", "").replace("”", "").splitlines())
                self.assertIn("Done, and I read the till back", self.yes(re.search(r"Reply yes ([0-9a-f]{8})", back)[1])[0])
                self.assertEqual([json.loads(r.body) for r in self.till.seen if r.method != "GET"][-2:], [{"cost": c} for c in sent])
        self.assertEqual((self.item("FAKEITEM00002")["price"], self.item("FAKEITEM00005")["price"]), (150, 399))
        self.assertIn("you would earn nothing on it", self.draft("Hass avocado costs us 1.50")[0])
        for text, why in (("Hass avocado costs us 0.60", "Nothing to change"), ("Hass avocado costs us 0", "more than $0.00")):
            self.say(text)
            self.assertIn(why, self.replies()[0])
        self.assertIsNone(self.desk.parse("the new sign costs us 40"))   # not a till item: other talk goes on as before
        self.assertEqual((self.calls, self.runner.called), ([], False))
        _, code = self.draft("Hass avocado costs us 0.90")
        real = self.till.__class__.__call__

        def silent(till, req):   # the till answers without a cost: no proof
            reply = real(till, req)
            if req.method == "POST":
                self.item("FAKEITEM00002").pop("cost")
            return reply
        with mock.patch.object(self.till.__class__, "__call__", silent):
            self.assertIn("did not show the change", self.yes(code)[0])

    def test_the_way_of_selling_is_never_guessed(self):
        reply, code = self.draft("sell Heirloom tomatoes by the pound at 4.50")   # by the pound already: only the price
        self.assertIn("Change the price of", reply)
        self.yes(code)
        self.assertEqual(json.loads(self.till.seen[-2].body), {"price": 450, "priceType": "PER_UNIT", "unitName": "lb"})   # the unit goes along
        self.till.seen.clear()
        for text, why in (("sell Hass avocado by the pound", "What price? Say it like this"), ("sell Hass avocado each at 1.50", "Nothing to change"),
                          ("sell Hass avocado by the pound at 0", "more than $0.00"), ("sell Hass avocado by the pound at 9999", "too high"),
                          ("sell avocado by the pound at 3.99", "exactly that name")):
            with self.subTest(text=text):
                self.say(text)
                self.assertIn(why, self.replies()[0])
        for odd in ({"priceType": None}, {"priceType": "BY_WEIGHT"}, {"priceType": "PER_UNIT"}, {"priceType": "PER_UNIT", "unitName": ""}):
            with self.subTest(odd=odd):   # what it is now can't be read: nothing to put back later, so nothing is prepared
                self.item("FAKEITEM00002").update(odd)
                self.say("sell Hass avocado by the pound at 3.99")
                self.assertIn("I couldn't check how the till sells", self.replies()[0])
        self.assertEqual([r for r in self.till.seen if r.method != "GET"], [])

    def test_a_sale_between_the_preview_the_yes_and_the_undo(self):
        """A sale moves the stock's own time only. It stops a count, and nothing else; an edit in Clover stops them all."""
        def sale(iid="FAKEITEM00002"):
            stock = self.item(iid)["itemStock"]
            stock.update(quantity=stock["quantity"] - 1, modifiedTime=stock["modifiedTime"] + 5)
        for text, back in (("change price of Hass avocado to 2.00", lambda i: i["price"] == 150), ("hide Hass avocado on the till", lambda i: i["hidden"] is False),
                           ("sell Hass avocado by the pound at 3.99", lambda i: (i["price"], i["priceType"]) == (150, "FIXED"))):
            with self.subTest(text=text):
                _, code = self.draft(text)
                sale()
                self.assertIn("Done, and I read the till back", self.yes(code)[0])
                sale()
                self.assertEqual(self.say(f"undo {code}"), "till-undo")
                undo = re.search(r"Reply yes ([0-9a-f]{8})", self.replies()[0])[1]
                sale()
                left = self.item("FAKEITEM00002")["itemStock"]["quantity"]
                self.assertIn("Done, and I read the till back", self.yes(undo)[0])
                self.assertTrue(back(self.item("FAKEITEM00002")))
                self.assertEqual(self.item("FAKEITEM00002")["itemStock"]["quantity"], left)   # his sales stay counted
        writes = len([r for r in self.till.seen if r.method != "GET"])
        self.item("FAKEITEM00002").update(available=True, autoManage=False)
        for text, act in (("set Hass avocado to 7", sale), ("take Hass avocado off the till", sale),
                          ("change price of Hass avocado to 2.00", lambda: self.item("FAKEITEM00002").update(modifiedTime=self.item("FAKEITEM00002")["modifiedTime"] + 1)),
                          ("change price of Hass avocado to 2.00", lambda: self.item("FAKEITEM00002").update(price=175))):   # even with its time unmoved
            with self.subTest(text=text):
                _, code = self.draft(text)
                act()
                self.assertIn("The till changed", self.yes(code)[0])
        self.assertEqual(len([r for r in self.till.seen if r.method != "GET"]), writes)

    def new_day(self):
        with self.desk.engine.journal.locked() as db:   # the daily limit counts failed tries too
            db.execute("UPDATE changes SET day='2026-01-01' WHERE day IS NOT NULL")

    def cut_in(self, iid, edit, *, look):
        """Somebody edits the item in Clover (its time unmoved) right after Hass's read number `look` of it: 1 = the check at the yes, 2 = the last look."""
        real, reads = self.till.__class__.__call__, []

        def call(till, req):
            reply = real(till, req)
            if req.method == "GET" and f"/items/{iid}" in req.url:
                reads.append(1)
                if len(reads) == look:
                    self.item(iid).update(edit)
            return reply
        return mock.patch.object(self.till.__class__, "__call__", call)

    def test_an_edit_in_clover_while_the_yes_runs(self):
        """Up to the last look, right before the write, every edit wins and nothing is sent. In the one round trip after it the edit is replaced:
        Clover has no conditional write, and the preview says so."""
        iid = "FAKEITEM00005"
        start = {"price": 399, "priceType": "PER_UNIT", "unitName": "lb", "hidden": False, "cost": 0}
        edits = ({"price": 555}, {"unitName": "oz"}, {"unitName": ""}, {"priceType": None}, {"priceType": "BY_WEIGHT"}, {"priceType": "VARIABLE"})
        asks = ("sell Heirloom tomatoes each at 2.00", "sell Heirloom tomatoes by the pound at 4.50")
        for text in asks:
            for undo in (False, True):
                for edit in edits:
                    with self.subTest(text=text, undo=undo, edit=edit):
                        self.item(iid).update(start)
                        self.new_day()
                        reply, code = self.draft(text)
                        self.assertIn("in the very second I write, theirs is replaced", reply)
                        if undo:
                            self.yes(code)
                            self.say(f"undo {code}")
                            reply = self.replies()[0]
                            self.assertIn("in the very second I write, theirs is replaced", reply)
                            code = re.search(r"Reply yes ([0-9a-f]{8})", reply)[1]
                            if self.item(iid)["priceType"] == "FIXED" and "unitName" in edit:
                                continue   # a unit left on an item sold each means nothing
                        writes = len([r for r in self.till.seen if r.method != "GET"])
                        with self.cut_in(iid, edit, look=1):
                            self.assertIn("The till changed", self.yes(code)[0])
                        self.assertEqual(len([r for r in self.till.seen if r.method != "GET"]), writes)
                        self.assertEqual({k: self.item(iid)[k] for k in edit}, edit)
                        self.assertEqual(self.journal()[-1]["status"], "failed")
        self.item(iid).update(start)
        for text, edit in (("change price of Heirloom tomatoes to 5.00", {"price": 555}), ("hide Heirloom tomatoes on the till", {"hidden": True}),
                           ("Heirloom tomatoes costs us 2.10", {"cost": 180})):
            with self.subTest(text=text):   # the same last look, and the same sentence, for every change of one item and its undo
                self.item(iid).update(start)
                self.new_day()
                reply, code = self.draft(text)
                self.assertIn("in the very second I write, theirs is replaced", reply)
                self.yes(code)
                self.say(f"undo {code}")
                self.assertIn("in the very second I write, theirs is replaced", self.replies()[0])
                self.item(iid).update(start)
                _, code = self.draft(text)
                with self.cut_in(iid, edit, look=1):
                    self.assertIn("The till changed", self.yes(code)[0])

    def test_a_sale_while_a_count_is_written(self):
        """Up to the last look a sale stops the count. In the one round trip after it the sale is missing from it, and the preview says so."""
        iid = "FAKEITEM00002"
        for text, line, wrote in (("received 12 Hass avocado", "  Count: 40 -> 52", 52), ("set Hass avocado to 7", "  Count: 40 -> 7", 7)):
            for undo in (False, True):
                for look in (1, 2):
                    with self.subTest(text=text, undo=undo, look=look):
                        self.new_day()
                        self.item(iid)["itemStock"].update(quantity=40, modifiedTime=1)
                        reply, code = self.draft(text)
                        self.assertIn(line, reply.splitlines())
                        self.assertIn("in the very second I write, that is missing from the count", reply)
                        if undo:
                            self.yes(code)
                            self.say(f"undo {code}")
                            reply = self.replies()[0]
                            self.assertIn("in the very second I write, that is missing from the count", reply)
                            code = re.search(r"Reply yes ([0-9a-f]{8})", reply)[1]
                        stock = self.item(iid)["itemStock"]
                        sold = {"itemStock": {**stock, "quantity": stock["quantity"] - 1, "modifiedTime": stock["modifiedTime"] + 5}}
                        with self.cut_in(iid, sold, look=look):
                            self.assertIn("The till changed" if look == 1 else "Done, and I read the till back", self.yes(code)[0])
                        self.assertEqual(self.item(iid)["itemStock"]["quantity"], sold["itemStock"]["quantity"] if look == 1 else 40 if undo else wrote)

    def test_an_edit_in_the_round_trip_after_the_last_look_is_replaced(self):
        """The accepted limit, forward and undo: the yes writes what its preview named, over the same field somebody saved in that moment; the read-back
        shows our value, the preview said so before the yes, and a field we do not write keeps their edit."""
        iid = "FAKEITEM00005"
        start = {"price": 399, "priceType": "PER_UNIT", "unitName": "lb", "hidden": False, "sku": "OLD-1", "cost": 0, "name": self.item(iid)["name"]}
        each, pound = {"price": 200, "priceType": "FIXED"}, {"price": 450, "priceType": "PER_UNIT", "unitName": "lb"}
        for text, ours, edits in (("sell Heirloom tomatoes each at 2.00", each, ({"price": 555}, {"priceType": "VARIABLE"}, {"price": 555, "priceType": "PER_UNIT", "unitName": "oz"})),
                                  ("sell Heirloom tomatoes by the pound at 4.50", pound, ({"price": 555}, {"price": 555, "priceType": "FIXED"})),   # the same unit: a plain price
                                  ("change price of Heirloom tomatoes to 5.00", {"price": 500}, ({"price": 555},)),
                                  ("Heirloom tomatoes costs us 2.10", {"cost": 210}, ({"cost": 180},)),
                                  ("hide Heirloom tomatoes on the till", {"hidden": True}, ({"hidden": True}, {"hidden": False}))):
            for undo in (False, True):
                for edit in edits:
                    with self.subTest(text=text, undo=undo, edit=edit):
                        self.item(iid).update(start)
                        self.new_day()
                        reply, code = self.draft(text)
                        if undo:
                            self.assertIn("Done, and I read the till back", self.yes(code)[0])
                            self.say(f"undo {code}")
                            reply = self.replies()[0]
                            code = re.search(r"Reply yes ([0-9a-f]{8})", reply)[1]
                        self.assertIn("in the very second I write, theirs is replaced", reply)
                        writes = len([r for r in self.till.seen if r.method != "GET"])
                        with self.cut_in(iid, {**edit, "code": "4011"}, look=2):
                            answer = self.yes(code)[0]
                        sent = [json.loads(r.body) for r in self.till.seen if r.method != "GET"][writes:]
                        want = {k: start[k] for k in ours} if undo else ours
                        self.assertEqual(len(sent), 1)
                        self.assertEqual({k: sent[0].get(k) for k in want}, want)
                        now = self.item(iid)
                        self.assertEqual({k: now[k] for k in sent[0]}, sent[0])
                        self.assertEqual(now["code"], "4011")
                        self.assertIn("Done, and I read the till back", answer)
                        self.assertEqual(self.journal()[-1]["status"], "applied")

    def test_no_answer_at_the_last_look_sends_nothing(self):
        _, code = self.draft("sell Hass avocado by the pound at 3.99")
        real, reads = self.till.__class__.__call__, []

        def call(till, req):
            if req.method == "GET" and "/items/FAKEITEM00002" in req.url:
                reads.append(1)
                if len(reads) == 2:
                    return cl.Response(404, {}, b"")
            return real(till, req)
        with mock.patch.object(self.till.__class__, "__call__", call):
            self.assertIn("nothing was sent", self.yes(code)[0])
        self.assertEqual([r for r in self.till.seen if r.method != "GET"], [])
        self.assertEqual(self.journal()[-1]["status"], "failed")

    def test_a_way_of_selling_that_did_not_stick_or_changed_since(self):
        _, code = self.draft("sell Heirloom tomatoes each at 2.00")
        real = self.till.__class__.__call__

        def silent(till, req):   # the till answers without its own word for it: the mapper would read that as sold each
            reply = real(till, req)
            if req.method == "POST":
                self.item("FAKEITEM00005").pop("priceType")
            return reply
        with mock.patch.object(self.till.__class__, "__call__", silent):
            self.assertIn("did not show the change", self.yes(code)[0])
        self.item("FAKEITEM00002").update(priceType="FIXED")
        _, code = self.draft("sell Hass avocado by the pound at 3.99")
        self.yes(code)
        self.item("FAKEITEM00002").update(unitName="oz")   # somebody changed it in Clover, time unmoved
        self.say(f"undo {code}")
        self.assertIn("was changed again after that", self.replies()[0])
        self.assertEqual(self.sold("FAKEITEM00002"), (399, "PER_UNIT", "oz"))

    def test_counted_create_is_till_only_and_its_own_undo_hides_the_returned_item(self):
        # Plain creates omit the opening count. This card must not authorize a site change.
        self.till = NewItemTill()
        reply, code = self.draft("new counted till item: Lemon curd, $8.50, stock 12")
        self.assertIn("  Price: $8.50 each", reply.splitlines())
        self.assertIn("  Count: 12", reply.splitlines())
        self.assertIn("Nothing goes on the website.", reply)
        self.assertNotIn("NEWITEM", self.till.items)
        self.assertEqual(self.desk.bundle(code, OWNER, CHAT), ((), None))

        self.assertIn("read the till back", self.yes(code)[0])
        row = self.item("NEWITEM")
        self.assertEqual((row["name"], row["price"], row["itemStock"]["quantity"], row["hidden"]), ("Lemon curd", 850, 12, False))
        self.yes(code)
        self.assertEqual([request.method for request in self.till.seen if request.method != "GET"], ["POST", "PUT"])
        self.assertEqual(self.say(f"undo {code}"), "till-undo")
        undo = self.replies()[0]
        self.assertFalse(self.item("NEWITEM")["hidden"])
        reverse = re.search(r"Reply yes ([0-9a-f]{8})", undo)
        assert reverse is not None, undo
        self.assertIn("read the till back", self.yes(reverse[1])[0])
        self.assertEqual((self.item("NEWITEM")["hidden"], self.item("NEWITEM")["itemStock"]["quantity"]), (True, 12))
        self.assertEqual([entry["status"] for entry in self.journal()], ["applied", "applied"])
        self.assertEqual((self.calls, self.drafts()), ([], []))

    def test_a_price_message_never_reaches_the_interpreter_or_the_runner_and_the_transcript_keeps_his_words(self):
        reply, code = self.draft("change price of Sunshine olive oil to 14.00")
        self.assertIn("  Price: $12.50 -> $14.00 each (+12.0%)", reply.splitlines())
        self.yes(code)
        self.assertEqual((self.calls, self.runner.called, self.item("FAKEITEM00001")["price"]), ([], False, 1400))
        with sqlite3.connect(self.state / "transcript.sqlite3") as db:
            rows = db.execute("SELECT text, disposition FROM events WHERE direction='in' ORDER BY id").fetchall()
        self.assertEqual(rows, [("change price of Sunshine olive oil to 14.00", "till-draft"), (f"yes {code}", "till-approved")])

    def web(self, pid, word):
        """A website change the owner asked for by itself: proposed, one yes, saved. Its code."""
        ops = [{"op": "product.set_availability", "args": {"id": pid, "available": word}}]
        with mock.patch.object(self.interp, "interpret", return_value={"ops": ops, "revises": None}):
            self.assertEqual(self.say(f"website {word}"), "proposed", self.replies())
        self.replies()
        self.assertEqual(self.say("yes"), "approved")
        self.replies()
        self.assertEqual((self.drafts()[-1]["state"], self.site_word(pid)), ("applied", word))
        return self.drafts()[-1]["code"]

    def bare(self):
        """What a bare `undo` answers. It never drafts anything on the till."""
        before = self.journal()
        said, texts = self.say("undo"), self.replies()
        self.assertEqual(self.journal(), before)
        self.assertNotIn(till_approvals.SITE_OPEN, texts)                # every website part before it had its answer
        return said, texts[0]

    def last(self, name, code):
        return "undo-other", f"Your last change on the till was {name}. To put it back, say undo {code}."

    NOTHING = ("no-target", "There's nothing to undo.")

    def test_a_bare_undo_names_the_newest_till_change_of_this_owner(self):
        """Bug (rehearsal of the first real changes): right after a till change `undo` said "There's nothing to undo"."""
        self.assertEqual(self.bare(), self.NOTHING)
        code = self.draft("change price of Hass avocado to 2.00")[1]
        self.assertEqual(self.bare(), self.NOTHING)                      # only a draft so far
        self.yes(code)
        self.assertEqual(self.bare(), self.last("Hass avocado", code))
        for before, after in ((OWNER, "other"), ("other", OWNER)):       # another owner's change is not named
            self.conv.db.execute("UPDATE till_done SET sender=? WHERE sender=?", (after, before))
            self.assertEqual(self.bare(), self.NOTHING if after == "other" else self.last("Hass avocado", code))
        self.assertEqual(self.say(f"undo {code}"), "till-undo")
        self.yes(re.search(r"Reply yes ([0-9a-f]{8})", self.replies()[0])[1])
        self.assertEqual(self.bare(), self.NOTHING)                      # put back, and an undo is not undone

    def test_a_bare_undo_goes_by_when_a_change_was_made_not_by_when_it_was_offered(self):
        first, second = (self.draft(f"change price of {name} to 2.00")[1] for name in ("Hass avocado", "Sunshine olive oil"))
        with mock.patch.object(self.desk.engine, "handle", side_effect=OSError):
            self.assertEqual(self.yes(first), [chat.TILL_DOWN])          # a yes that did not reach the till takes no place in the order
        self.assertEqual(self.bare(), self.NOTHING)
        self.yes(second)
        self.yes(first)
        self.assertEqual(self.bare(), self.last("Hass avocado", first))
        self.assertEqual(self.say(f"undo {first}"), "till-undo")
        self.yes(re.search(r"Reply yes ([0-9a-f]{8})", self.replies()[0])[1])
        self.assertEqual(self.bare(), self.last("Sunshine olive oil", second))

    def test_a_bare_undo_and_website_changes_before_and_after_the_till(self):
        pid = self.link_eggs()
        self.web(pid, "limited")
        code = self.draft("Eggs, dozen is sold out")[1]
        self.yes(code)                                                   # the till, and "no" on the website with the same yes
        self.assertEqual(self.site_word(pid), "no")
        self.assertEqual(self.bare(), self.last("Eggs, dozen", code))    # not the older website change, and one code for both
        self.item("FAKEITEM00001")["itemStock"] = {"modifiedTime": 1}
        self.yes(self.draft("set Sunshine olive oil to 7")[1])           # a first count can't be put back; the one before it still can, with its one code
        self.assertTrue(self.bare()[1].endswith(f"The one before it that I can put back is Eggs, dozen on the till: say undo {code}."))
        self.web(pid, "yes")
        self.web(pid, "no")                                              # the same words as the till's own website part, asked for by itself later
        said, text = self.bare()
        self.assertNotIn("on the till", text)
        self.assertNotEqual((said, text), self.NOTHING)
        late = self.draft("change price of Hass avocado to 2.00")[1]     # the same day, and after it
        self.yes(late)
        self.assertEqual(self.bare(), self.last("Hass avocado", late))

    def test_a_bare_undo_keeps_a_website_change_that_the_till_undo_does_not_cover(self):
        pid = self.link_eggs()
        self.web(pid, "limited")
        self.item("FAKEITEM00003")["itemStock"] = {"modifiedTime": 1}    # never counted: the till part can't be put back
        code = self.draft("Eggs, dozen is sold out")[1]
        self.yes(code)
        site = self.drafts()[-1]
        self.assertEqual((site["state"], self.site_word(pid)), ("applied", "no"))
        said, text = self.bare()
        self.assertEqual(said, "undo-other")
        self.assertIn("Your last change on the till was Eggs, dozen. I can't put that one back. The last change on the website was ", text)
        self.assertTrue(text.endswith(f"To undo that one, say undo {site['code']}."), text)      # not the older one
        self.conv.db.execute("UPDATE till_done SET sender='other'")      # another owner's till change hides nothing from this one
        self.assertEqual(self.say("undo"), "proposed")
        self.replies()
        self.assertEqual(self.say("yes"), "approved")
        self.assertEqual(self.site_word(pid), "limited")

    def test_a_bare_undo_after_a_till_undo_whose_website_part_failed_or_went_well(self):
        pid = self.link_eggs()
        self.web(pid, "limited")
        older = self.drafts()[-1]["change_id"]
        for fails in (False, True):
            with self.subTest(fails=fails):
                code = self.draft("Eggs, dozen is sold out")[1]
                self.yes(code)
                site = self.drafts()[-1]
                self.assertEqual(self.say(f"undo {code}"), "till-undo")
                back = re.search(r"Reply yes ([0-9a-f]{8})", self.replies()[0])[1]
                def prepare(ops, real=self.conv.editor.prepare, fails=fails):
                    if fails and self.item("FAKEITEM00003")["itemStock"]["quantity"] == 2: raise OSError   # after the till part  # noqa: E701
                    return real(ops)
                with mock.patch.object(self.conv.editor, "prepare", prepare):
                    self.assertEqual(chat.SITE_NOT_YET in self.yes(back), fails)
                self.assertEqual((self.item("FAKEITEM00003")["itemStock"]["quantity"], self.site_word(pid)), (2, "no" if fails else "limited"))
                asked = []
                with mock.patch.object(self.conv.editor, "prepare", side_effect=lambda ops: asked.append(ops) or {"result": "refused", "reason": "test"}):
                    self.assertEqual(self.bare()[0], "not-drafted")
                self.assertEqual(asked[0][0]["args"]["changeId"], site["change_id"] if fails else older)   # the one that still shows

    def test_a_bare_undo_never_promises_what_cannot_be_put_back(self):
        price = self.draft("change price of Hass avocado to 2.00")[1]
        self.yes(price)
        self.item("FAKEITEM00001")["itemStock"] = {"modifiedTime": 1}    # never counted
        start = self.draft("set Sunshine olive oil to 7")[1]
        self.yes(start)
        self.assertEqual(self.bare(), ("undo-other", "Your last change on the till was Sunshine olive oil. I can't put that one back. "
                                                     f"The one before it that I can put back is Hass avocado on the till: say undo {price}."))
        self.say(f"undo {start}")
        refused = self.replies()[0]
        self.assertIn("That change started the count for this item", refused)
        self.assertNotIn("Reply yes", refused)
        for kind, before, after, can in (("delete_item", {}, {"deleted": True}, False), ("create_item", {}, {"hidden": True}, False), ("create_item", {}, {"hidden": False}, True),
                                         ("set_stock", {"stock": None}, {"stock": "7"}, False), ("set_stock", {"stock": "2"}, {"stock": "7"}, True), ("set_price", {}, {}, True)):
            self.assertEqual(chat.d.undoable({"kind": kind, "before": before, "after": after}), can, kind)

    def test_a_stop_between_the_till_and_the_website_is_told_once_and_nothing_is_sent_again(self):
        """AGE-9066 A1: the till's part was answered and closed, the website's part was lost without a word."""
        class Cut(BaseException):
            pass
        for cut in ("prepare", "apply"):
            with self.subTest(cut=cut):
                pid = self.link_eggs(shelf=cut == "prepare")
                if cut == "apply":
                    self.item("FAKEITEM00003")["itemStock"]["quantity"] = 2
                    self.web(pid, "limited")
                code = self.draft("Eggs, dozen is sold out")[1]
                real = self.conv.editor.prepare
                def prepare(ops):
                    if self.item("FAKEITEM00003")["itemStock"]["quantity"] == 0: raise Cut   # after the till part  # noqa: E701
                    return real(ops)
                self.n += 1
                yes = conversation.Inbound(f"cut-{cut}", CHAT, OWNER, f"yes {code}", False, "new", self.now.isoformat())
                with mock.patch.object(self.conv.editor, cut, prepare if cut == "prepare" else mock.Mock(side_effect=Cut)), self.assertRaises(Cut):
                    self.conv.handle(yes)
                word, writes = self.site_word(pid), sum(r.method != "GET" for r in self.till.seen)
                self.conv.db.close()
                self.conv = self.open(conversation.Editor(str(self.state)))                  # the restart
                self.conv.till = self.desk
                self.assertEqual(self.conv.handle(yes), "duplicate")                         # and the same message once more
                self.assertEqual(self.conv.handle(yes), "duplicate")
                said = self.replies()
                self.assertEqual(said.count(till_approvals.SITE_OPEN), 1, said)
                self.assertEqual(sum(text.startswith("Done, and I read the till back: Eggs, dozen now shows 0.") for text in said), 1, said)
                self.assertEqual((self.item("FAKEITEM00003")["itemStock"]["quantity"], sum(r.method != "GET" for r in self.till.seen)), (0, writes))
                if cut == "prepare": self.assertEqual(self.site_word(pid), word)             # a newer word would stand  # noqa: E701

    def test_sold_out_carries_the_site_word_under_one_yes_and_its_undo_restores_it(self):
        pid = self.link_eggs()
        before = self.site_word(pid)
        reply, code = self.draft("Eggs, dozen is sold out")
        self.assertIn("Mark Eggs, dozen (SKU EGG12) as sold out?", reply)
        self.assertIn("  Count: 2 -> 0", reply.splitlines())
        self.assertRegex(reply, r"  Website: marks .+ as Sold out \(same yes; the site shows a word, never a count\)")
        out = self.yes(code)
        self.assertEqual(out[0], f"Done, and I read the till back: Eggs, dozen now shows 0. To put it back, say undo {code}.")
        self.assertEqual((self.item("FAKEITEM00003")["itemStock"]["quantity"], self.site_word(pid)), (0, "no"))
        self.assertEqual([r["state"] for r in self.drafts()], ["applied"])   # the site word went through the normal draft and apply
        self.assertEqual(self.say(f"undo {code}"), "till-undo")
        undo = self.replies()[0]
        self.assertIn("Undo: put the count of Eggs, dozen (SKU EGG12) back?", undo)
        self.assertIn("  Website:", undo)
        self.yes(re.search(r"Reply yes ([0-9a-f]{8})", undo)[1])
        self.assertEqual((self.item("FAKEITEM00003")["itemStock"]["quantity"], self.site_word(pid)), (2, before))

    def test_without_todays_shelf_check_the_yes_asks_the_shelf_question_first_and_holds_the_whole_bundle(self):
        pid = self.link_eggs(shelf=False)
        before, eggs, said = self.site_word(pid), lambda: (self.item("FAKEITEM00003")["itemStock"]["quantity"], self.site_word(pid)), []
        for answer, disposition in (("no", "shelf-no"), ("yes", "till-approved")):
            _, code = self.draft("Eggs, dozen is sold out")
            self.assertEqual(self.say(f"yes {code}"), "question")
            self.assertEqual(self.replies(), [conversation.SHELF_QUESTION])
            self.assertEqual((eggs(), self.journal()[-1]["status"], self.drafts()), ((2, before), "draft", []))   # nothing yet, till or site
            self.assertEqual(self.say(answer), disposition)
            said.append(self.replies())
        self.assertEqual(self.journal()[0]["status"], "dropped")   # the no dropped that whole bundle
        self.assertEqual(said[0], [conversation.SHELF_NO])
        self.assertEqual(said[1][0], f"Done, and I read the till back: Eggs, dozen now shows 0. To put it back, say undo {code}.")
        self.assertTrue(said[1][1].startswith("Saved: the shelf check for "), said[1])   # the shelf check went with the website word
        self.assertEqual((eggs(), [r["state"] for r in self.drafts()]), ((0, "no"), ["applied"]))   # shelf check + word: one site change

    def test_a_newer_website_word_is_never_overwritten_by_the_yes_or_by_an_undo(self):
        pid = self.link_eggs()
        limited, eggs = ("product.set_availability", {"id": pid, "available": "limited"}), lambda: (self.item("FAKEITEM00003")["itemStock"]["quantity"], self.site_word(pid))
        _, code = self.draft("Eggs, dozen is sold out")
        self.site(limited)   # a newer website word after the draft, before his yes
        self.assertEqual((self.yes(code), eggs(), self.journal()[-1]["status"]), ([chat.SITE_MOVED], (2, "limited"), "dropped"))
        _, code = self.draft("Eggs, dozen is sold out")
        self.yes(code)
        self.assertEqual(eggs(), (0, "no"))
        self.assertEqual(self.say(f"undo {code}"), "till-undo")
        undo = re.search(r"Reply yes ([0-9a-f]{8})", self.replies()[0])[1]   # drafted while the website says Sold out
        self.site(limited)
        self.assertEqual((self.yes(undo), eggs()), ([chat.SITE_MOVED], (0, "limited")))

    def race(self, when, undo=False):
        """FIX-2: a newer website word (Limited) landing just before or just after the yes's own site prepare is kept; the till part
        stands, the reply never says saved, and nothing is proposed again (no re-prepare)."""
        pid = self.link_eggs()
        limited, real = ("product.set_availability", {"id": pid, "available": "limited"}), self.conv.editor.prepare
        _, code = self.draft("Eggs, dozen is sold out")
        if undo:
            self.yes(code)
            self.assertEqual(self.say(f"undo {code}"), "till-undo")
            code = re.search(r"Reply yes ([0-9a-f]{8})", self.replies()[0])[1]
        seen, after = len(self.drafts()), 2 if undo else 0

        def prepare(ops):   # only the yes's own site prepare, which comes after the till part (not the shelf pre-check)
            hit = self.item("FAKEITEM00003")["itemStock"]["quantity"] == after
            if hit and when == "before": self.site(limited)   # noqa: E701 - after the second check, before prepare
            out = real(ops)
            if hit and when == "after": self.site(limited)    # noqa: E701 - after prepare, before apply
            return out
        with mock.patch.object(self.conv.editor, "prepare", prepare):
            out = self.yes(code)
        self.assertEqual((out[-1], self.item("FAKEITEM00003")["itemStock"]["quantity"], self.site_word(pid)), (chat.SITE_NOT_YET, after, "limited"))
        self.assertFalse([r for r in out if "saved" in r.lower()], out)
        self.assertEqual([r["state"] for r in self.drafts()][seen:], [] if when == "before" else ["failed"])   # stale: no fresh proposal

    def test_a_newer_word_before_the_yes_own_prepare_is_kept(self):
        self.race("before")

    def test_a_newer_word_between_prepare_and_apply_makes_apply_stale_and_is_kept(self):
        self.race("after")

    def test_a_newer_word_before_the_undo_own_prepare_is_kept(self):
        self.race("before", undo=True)

    def test_a_newer_word_between_the_undo_prepare_and_apply_is_kept(self):
        self.race("after", undo=True)

    def test_a_wrong_sender_or_a_group_chat_gets_no_draft(self):
        self.assertEqual(self.say("set Hass avocado to 7", sender=STRANGER, chat="chat-stranger"), "ignored")
        self.assertEqual(self.say("set Hass avocado to 7", chat="chat-fixture;+;group"), "ignored")
        self.assertEqual(self.replies(), [])
        intent = self.desk.parse("set Hass avocado to 7")
        for sender, room in ((STRANGER, CHAT), (OWNER, "chat-fixture;+;group")):
            with self.subTest(sender=sender, room=room):
                self.assertEqual(self.desk.answer(intent, self.now, sender=sender, chat=room), chat.NOT_OWNER)
        self.assertEqual(self.journal(), [])
        _, code = self.draft("set Hass avocado to 7")
        self.assertEqual(self.say(f"yes {code}", sender=STRANGER, chat="chat-stranger"), "ignored")
        self.assertEqual(self.desk.approve(code, sender=OWNER, chat="chat-fixture;+;group")[1], ())
        self.assertEqual((self.item("FAKEITEM00002")["itemStock"]["quantity"], self.journal()[0]["status"]), (40, "draft"))

    def test_the_daily_cap_reads_as_written(self):
        today = shop_today(self.now).isoformat()
        with mock.patch.object(self.desk.engine, "_day", lambda: today), self.desk.engine.journal.locked() as db:
            for n in range(20):
                db.execute("INSERT INTO changes VALUES(?,?,?,?,0,'applied',?,NULL)", (f"old{n}", '{"undo_of": null}', OWNER, CHAT, today))
        with mock.patch.object(self.desk.engine, "_day", lambda: today):
            self.assertEqual(self.say("set Hass avocado to 7"), "till-draft")
            self.assertEqual(self.replies(), [CAP])

    def test_no_drops_it_pause_holds_the_yes_and_help_lists_the_till_words(self):
        _, code = self.draft("set Hass avocado to 7")
        self.assertEqual(self.say(f"no {code}"), "till-cancelled")
        self.assertEqual(self.replies(), ["Okay, I've cancelled that. Nothing changed on the till."])
        self.assertEqual(self.journal()[0]["status"], "dropped")
        _, code = self.draft("set Hass avocado to 8")
        self.say("stop changes")
        self.replies()
        self.assertEqual(self.say(f"yes {code}"), "paused")
        self.assertEqual(self.replies(), [f"Changes are paused, so I haven't changed the till. Say resume changes, then reply yes {code}."])
        self.assertEqual(self.item("FAKEITEM00002")["itemStock"]["quantity"], 40)
        self.say("help")
        self.assertIn("Till (each needs your yes and its code): received 12 Sunshine olive oil;", self.replies()[0])
        self.say("mark the olive oil sold out")   # not exactly a till item: the website's own words, as before
        self.assertEqual(self.calls, ["mark the olive oil sold out"])
