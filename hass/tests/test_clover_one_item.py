"""Monday's step 3 (one real item in the till, attended): the owner's fixed till sentences for ONE item, end to end through the
conversation. (1) writeMode dry-run: every yes records the exact calls as a practice receipt and nothing reaches the till or the
website (before this, a rehearsal yes raised KeyError in TillDesk.approve). (2) the live engine on a synthetic till: create, first
count, each read back, every yes touching exactly one item, and the one-step reverse of a new item (hide it on the till; the till
keeps the count, never a delete). Synthetic till only, fake token files in temp folders, sockets patched.
Run: python3 -B -m unittest hass.tests.test_clover_one_item -v
"""
import json
import os
import re
import runpy
import tempfile
from pathlib import Path
from unittest import mock

from hass import cloud_codex, conversation
from hass.clover import approvals as till_approvals, chat
from hass.clover.client import CloverClient, CloverWriteClient, Response
from hass.clover.config import from_settings
from hass.clover.dryrun import DryRunEngine, DryRunWriteClient
from hass.tests.test_clover_apply import Till
from hass.tests.test_clover_chat import BLOCK, seed
from hass.tests.test_clover_client import FAKE_TOKEN, NoNetwork
from hass.tests.test_conversation import CHAT, OWNER, ConversationTestCase

READINESS = Path(__file__).resolve().parents[2] / "scripts/hass/clover_write_readiness.py"


class NewItemTill(Till):
    """The synthetic till, with one Pantry category, where a first count on an item with no stock record starts one (Clover's
    PUT /item_stocks sets, not adds)."""

    def __call__(self, req):
        if req.method == "GET" and req.url.split("?", 1)[0].endswith("/categories"):
            self.seen.append(req)
            return Response(200, {}, json.dumps({"elements": [{"id": "FAKECAT00001", "name": "Pantry"}]}).encode())
        if req.method == "PUT" and "/item_stocks/" in req.url:
            self.items[req.url.rsplit("/", 1)[-1]].setdefault("itemStock", {"quantity": 0, "modifiedTime": 0})
        if req.method == "POST" and req.url.endswith("/FAKEMERCH0001/items") and "NEWITEM" in self.items:
            self.seen.append(req)   # a second new item gets its own id (the base till reuses NEWITEM)
            new_id = f"NEWITEM{sum(k.startswith('NEWITEM') for k in self.items) + 1}"
            self.items[new_id] = {**json.loads(req.body), "id": new_id, "modifiedTime": 1}
            return Response(200, {}, json.dumps(self.items[new_id]).encode())
        return super().__call__(req)


class OneItem(NoNetwork, ConversationTestCase):
    def setUp(self):
        super().setUp()
        for p in (mock.patch.object(conversation.Outbox, "strict", True),
                  mock.patch.object(cloud_codex.Runner, "__call__", side_effect=AssertionError("runner called"))):
            p.start()
        self.addCleanup(mock.patch.stopall)
        self.state = Path(self.repo.state)
        seed(self.state)
        keys = tempfile.TemporaryDirectory()
        self.addCleanup(keys.cleanup)
        os.chmod(keys.name, 0o700)
        for name in ("read.token", "write.token"):
            (Path(keys.name) / name).write_text(FAKE_TOKEN)
            (Path(keys.name) / name).chmod(0o600)
        self.keys, self.till = Path(keys.name), NewItemTill()
        self.conv = self.open(conversation.Editor(str(self.state)))

    def attach(self, block, engine):
        self.conv.till = self.desk = chat.TillDesk(str(self.state), block, engine=engine)

    def draft(self, text):
        self.assertEqual(self.say(text), "till-draft", text)
        reply = self.replies()[0]
        return reply, re.search(r"Reply yes ([0-9a-f]{8}) to do this", reply)[1]

    def yes(self, code):
        self.assertEqual(self.say(f"yes {code}"), "till-approved")
        return self.replies()

    def rows(self):
        with self.desk.engine.journal.locked() as db:
            return [dict(r) for r in db.execute("SELECT code, status, draft, result FROM changes")]

    def writes(self):
        return [(r.method, r.url.split("/FAKEMERCH0001")[1]) for r in self.till.seen if r.method != "GET"]


class DryRunChat(OneItem):
    """writeMode dry-run as hass/host.py builds it: the read token only, a separate rehearsal journal."""

    def setUp(self):
        super().setUp()
        block = {**BLOCK, "tokenFile": str(self.keys / "read.token"), "writeMode": "dry-run", "dailyWriteCap": 3,
                 "categoryMap": {"pantry": "Pantry"}}
        engine = DryRunEngine(self.state, from_settings(block),
                              lambda token: DryRunWriteClient(CloverClient("FAKEMERCH0001", token, self.till, min_interval=0)),
                              mike=(OWNER, CHAT))
        engine.journal.path = engine.journal.path.with_name("rehearsal.sqlite3")
        self.attach(block, engine)
        self.before = json.dumps(self.till.items, sort_keys=True)

    def test_a_practice_yes_records_the_exact_calls_and_changes_nothing(self):
        reply, code = self.draft("new item: Lemon curd, 8.50, pantry")
        self.assertIn("Did you mean to add this to the till?", reply)
        self.assertIn("  Category: Pantry", reply.splitlines())
        self.assertEqual(self.yes(code), [chat.PRACTICE.format(n=2, s="s", label="Lemon curd")])
        row = self.rows()[-1]
        draft, calls = json.loads(row["draft"]), json.loads(row["result"])
        self.assertEqual(row["status"], "dry-run")
        self.assertEqual(calls[0], draft["requests"][0])   # the receipt is the approved create, byte for byte
        self.assertEqual(calls[1]["path"], "/category_items")
        self.assertEqual(calls[1]["json"]["elements"][0]["category"]["id"], "FAKECAT00001")
        self.assertRegex(calls[1]["json"]["elements"][0]["item"]["id"], r"^DRYRUN[0-9]{6}$")

        reply, code = self.draft("set Hass avocado to 7")
        self.assertIn("  Count: 40 -> 7", reply.splitlines())
        self.assertEqual(self.yes(code), [chat.PRACTICE.format(n=1, s="", label="Hass avocado")])
        self.assertEqual(json.loads(self.rows()[-1]["result"]),
                         [{"method": "PUT", "path": "/item_stocks/FAKEITEM00002", "json": {"quantity": 7}}])

        self.assertEqual((self.writes(), json.dumps(self.till.items, sort_keys=True), self.drafts()), ([], self.before, []))
        self.assertFalse((self.state / "clover" / "journal.sqlite3").exists())   # the live journal is never touched
        self.assertEqual(self.say(f"yes {code}"), "till-approved")   # a used practice code approves nothing again
        self.assertEqual(self.replies(), [till_approvals.PRACTICED])
        self.assertEqual(self.say(f"undo {code}"), "till-undo")   # practice is not a till change, so there is nothing to put back
        self.assertEqual(self.replies(), ["That code is not a till change I made, so there is nothing to undo."])
        self.assertEqual(self.writes(), [])


class LiveTill(OneItem):
    """The live BundleEngine (the same code Monday's attended live mode runs) on the synthetic till."""
    CAP = 3

    def setUp(self):
        super().setUp()
        block = {**BLOCK, "tokenFile": str(self.keys / "read.token"), "writeTokenFile": str(self.keys / "write.token"),
                 "writes": True, "liveApproved": True, "dailyWriteCap": self.CAP, "categoryMap": {"pantry": "Pantry"}}
        self.config = from_settings(block)
        engine = chat.BundleEngine(self.state, self.config,
                                   lambda token: CloverWriteClient("FAKEMERCH0001", token, self.till, min_interval=0), mike=(OWNER, CHAT))
        self.attach(block, engine)


class LiveEngineOneItem(LiveTill):
    def test_one_new_item_with_its_count_read_back_and_its_one_step_reverse(self):
        reply, create = self.draft("new item: Lemon curd, 8.50, pantry")
        sku = re.search(r"SKU: (\S+)", reply)[1]
        self.assertEqual(self.yes(create), [f"Done, and I read the till back: Lemon curd is in it, SKU {sku}. To put it back, say undo {create}."])
        item = self.till.items["NEWITEM"]
        self.assertEqual((item["name"], item["price"], item["sku"], item.get("hidden", False)), ("Lemon curd", 850, sku, False))

        _, count = self.draft("set Lemon curd to 5")
        self.assertEqual(self.yes(count), [f"Done, and I read the till back: Lemon curd now shows 5. To put it back, say undo {count}."])
        self.assertEqual(item["itemStock"]["quantity"], 5)

        # Neither undo can be the reverse here: the first count is never deleted, and the create's item changed after it.
        self.assertEqual(self.say(f"undo {count}"), "till-undo")
        self.assertEqual(self.replies(), ["That change started the count for this item, and I never delete a count. "
                                          "To change it, say set Lemon curd to and the number you want."])
        self.assertEqual(self.say(f"undo {create}"), "till-undo")
        self.assertEqual(self.replies(), ["The item was changed again; I will not undo over a newer value. "
                                          "To take it off the register, say hide Lemon curd on the till."])
        # The one-step reverse of a new item: hide it on the till (one sentence, one yes), read back.
        reply, hide = self.draft("hide Lemon curd on the till")
        self.assertIn("  On the till: showing -> hidden", reply.splitlines())
        self.assertEqual(self.yes(hide), [f"Done, and I read the till back: Lemon curd is hidden. To put it back, say undo {hide}."])
        self.assertEqual((item["hidden"], item["itemStock"]["quantity"]), (True, 5))

        # Every yes touched exactly one till item, and only that item; nothing was a delete and no website change was drafted.
        self.assertEqual(self.writes(), [("POST", "/items"), ("POST", "/category_items"), ("PUT", "/item_stocks/NEWITEM"),
                                         ("POST", "/items/NEWITEM")])
        self.assertEqual([r["status"] for r in self.rows()], ["applied"] * 3)
        for row in self.rows():
            with self.subTest(code=row["code"]):
                self.assertEqual(json.loads(row["result"])["result_item_id"], "NEWITEM")
        self.assertEqual(self.drafts(), [])

    def test_the_daily_cap_stops_a_further_item_after_the_planned_three(self):
        for text in ("new item: Lemon curd, 8.50, pantry", "set Lemon curd to 5", "hide Lemon curd on the till"):
            self.yes(self.draft(text)[1])
        self.assertEqual(self.say("set Hass avocado to 7"), "till-draft")
        self.assertIn("which is my daily limit. Nothing was changed.", self.replies()[0])
        self.assertEqual(self.till.items["FAKEITEM00002"]["itemStock"]["quantity"], 40)


class MondayOrder(LiveTill):
    """Monday's attended order on the live engine with the session's cap of 5 (the readiness check refuses a cap above 5)."""
    CAP = 5

    def test_hidden_testitem_first_then_the_real_item_and_its_reverse_inside_the_cap(self):
        # C0, the first live write: prove the write key on TESTITEM before any real item. No till category is mapped (the real
        # till has no Pantry), so neither item gets one. The create's own undo hides it at once (an undo is exempt from the cap),
        # then its count is set on the hidden item; it stays hidden.
        reply, create = self.draft("new till item: TESTITEM, 1.23")
        self.assertIn("  Category: none", reply.splitlines())
        self.assertTrue(self.yes(create)[0].startswith("Done, and I read the till back: TESTITEM is in it, SKU "))
        probe = self.till.items["NEWITEM"]
        self.assertEqual(self.say(f"undo {create}"), "till-undo")
        hide = re.search(r"Reply yes ([0-9a-f]{8})", self.replies()[0])[1]
        self.assertEqual(self.yes(hide)[0].split(" To put it back")[0], "Done, and I read the till back: TESTITEM is hidden.")
        self.assertEqual(self.say("set TESTITEM to 7"), "till-draft")   # a hidden item is never matched by name for a write ...
        self.assertIn("I can't find an item with exactly that name", self.replies()[0])
        reply, count = self.draft(f"set {probe['sku']} to 7")         # ... only by its exact SKU (from the create's read-back)
        self.assertIn("hidden on the till", reply)
        self.assertEqual(self.yes(count)[0].split(" To put it back")[0], "Done, and I read the till back: TESTITEM now shows 7.")
        self.assertEqual((probe["hidden"], probe["itemStock"]["quantity"]), (True, 7))
        # The existing readiness check accepts it as the TESTITEM proof (hidden + counted); the category proof stays open.
        readiness = runpy.run_path(str(READINESS))
        self.assertEqual(readiness["_testitem"](self.state, self.config), ("ok", "no-category"))

        # Only after C0 passed: the real item, its count and its one-step reverse, all inside the same day's cap of 5.
        for text, word in (("new item: Lemon curd, 8.50", "is in it, SKU"), ("set Lemon curd to 5", "now shows 5"),
                           ("hide Lemon curd on the till", "is hidden")):
            self.assertIn(word, self.yes(self.draft(text)[1])[0])
        item = self.till.items["NEWITEM2"]
        self.assertEqual((item["name"], item["hidden"], item["itemStock"]["quantity"]), ("Lemon curd", True, 5))
        self.assertEqual(self.say("set Hass avocado to 7"), "till-draft")   # a 6th counted change is refused
        self.assertIn("which is my daily limit. Nothing was changed.", self.replies()[0])
        # One item per yes, no category call, nothing deleted, every other item untouched, TESTITEM still hidden.
        self.assertEqual(self.writes(), [("POST", "/items"), ("POST", "/items/NEWITEM"), ("PUT", "/item_stocks/NEWITEM"),
                                         ("POST", "/items"), ("PUT", "/item_stocks/NEWITEM2"), ("POST", "/items/NEWITEM2")])
        self.assertEqual((probe["hidden"], self.till.items["FAKEITEM00002"]["itemStock"]["quantity"]), (True, 40))
        self.assertEqual(self.drafts(), [])
