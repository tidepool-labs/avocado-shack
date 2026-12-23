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


class NewItemTill(Till):
    """The synthetic till, with one Pantry category, where a first count on an item with no stock record starts one (Clover's
    PUT /item_stocks sets, not adds)."""

    def __call__(self, req):
        if req.method == "GET" and req.url.split("?", 1)[0].endswith("/categories"):
            self.seen.append(req)
            return Response(200, {}, json.dumps({"elements": [{"id": "FAKECAT00001", "name": "Pantry"}]}).encode())
        if req.method == "PUT" and "/item_stocks/" in req.url:
            self.items[req.url.rsplit("/", 1)[-1]].setdefault("itemStock", {"quantity": 0, "modifiedTime": 0})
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
                                   lambda token, check=None: CloverWriteClient("FAKEMERCH0001", token, self.till,
                                                                               min_interval=0, check=check), mike=(OWNER, CHAT))
        self.attach(block, engine)

    def created_and_counted(self, name="Lemon curd", count=5):
        """`new item` + yes, then `set <its SKU> to <count>` + yes (the SKU from the create's read-back): (create code, SKU)."""
        reply, create = self.draft(f"new item: {name}, 8.50")
        sku = re.search(r"SKU: (\S+)", reply)[1]
        self.assertEqual(self.yes(create), [f"Done, and I read the till back: {name} is in it, SKU {sku}. To put it back, say undo {create}."])
        _, code = self.draft(f"set {sku} to {count}")
        self.assertEqual(self.yes(code), [f"Done, and I read the till back: {name} now shows {count}. To put it back, say undo {code}."])
        return create, sku

    def take_off(self, create):
        """`undo <create code>`: the bound reverse draft (its reply and code)."""
        self.assertEqual(self.say(f"undo {create}"), "till-undo")
        reply, = self.replies()
        return reply, re.search(r"Reply yes ([0-9a-f]{8}) to do this", reply)[1]

    def row(self, code):
        return next(r for r in self.rows() if r["code"] == code)


class LiveEngineOneItem(LiveTill):
    def test_hidden_create_undo_never_hides_a_newer_show(self):
        # The plain-create fallback can hide a showing item even after build_undo refuses it.
        reply, create = self.draft("new hidden item: Lemon curd, 8.50, pantry")
        self.assertIn("On the register: hidden", reply)
        self.yes(create)
        item = self.till.items["NEWITEM"]
        self.assertIs(item["hidden"], True)
        writes = self.writes()
        self.assertEqual(self.say(f"undo {create}"), "till-undo")
        self.assertIn("nothing to take off", self.replies()[0])
        item["hidden"] = False  # a newer register change, not part of the original create
        self.assertEqual(self.say(f"undo {create}"), "till-undo")
        self.assertIn("changed again", self.replies()[0])
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.writes(), writes)

    def test_one_new_item_with_its_count_read_back_and_its_one_step_reverse(self):
        reply, create = self.draft("new item: Lemon curd, 8.50, pantry")
        sku = re.search(r"SKU: (\S+)", reply)[1]
        self.assertEqual(self.yes(create), [f"Done, and I read the till back: Lemon curd is in it, SKU {sku}. To put it back, say undo {create}."])
        item = self.till.items["NEWITEM"]
        self.assertEqual((item["name"], item["price"], item["sku"], item.get("hidden", False)), ("Lemon curd", 850, sku, False))

        _, count = self.draft("set Lemon curd to 5")
        self.assertEqual(self.yes(count), [f"Done, and I read the till back: Lemon curd now shows 5. To put it back, say undo {count}."])
        self.assertEqual(item["itemStock"]["quantity"], 5)

        # The first count is never deleted; its undo points at the create's own code, never at a name.
        self.assertEqual(self.say(f"undo {count}"), "till-undo")
        self.assertEqual(self.replies(), ["That change started the count for this item, and I never delete a count. "
                                          f"To change it, say set Lemon curd to and the number you want. "
                                          f"To take this new item off the register, say undo {create}."])
        # The one-step reverse of a new item: the create's undo hides exactly the journalled item (one fresh code, one yes).
        reply, hide = self.take_off(create)
        self.assertEqual(reply.splitlines()[:3], [f"Undo: take Lemon curd (SKU {sku}) off the register?", "  On the till: showing -> hidden",
                                                  "  Its count stays as it is; nothing is deleted. Only this item, by its SKU."])
        self.assertEqual(self.yes(hide), [f"Done, and I read the till back: Lemon curd is hidden. To put it back, say undo {hide}."])
        self.assertEqual((item["hidden"], item["itemStock"]["quantity"]), (True, 5))
        draft = json.loads(self.row(hide)["draft"])
        self.assertEqual((draft["item_id"], draft["undo_of"]), ("NEWITEM", json.loads(self.row(create)["draft"])["change_id"]))
        self.assertEqual(self.say(f"undo {create}"), "till-undo")   # a second reverse finds nothing to do
        self.assertEqual(self.replies(), ["Lemon curd is already hidden on the till. Nothing to change."])

        # Every yes touched exactly one till item, and only that item; nothing was a delete and no website change was drafted.
        self.assertEqual(self.writes(), [("POST", "/items"), ("POST", "/category_items"), ("PUT", "/item_stocks/NEWITEM"),
                                         ("POST", "/items/NEWITEM")])
        self.assertEqual([r["status"] for r in self.rows()], ["applied"] * 3)
        for row in self.rows():
            with self.subTest(code=row["code"]):
                self.assertEqual(json.loads(row["result"])["result_item_id"], "NEWITEM")
        self.assertEqual(self.drafts(), [])

    def test_the_reverse_hides_the_journalled_item_never_a_neighbour_by_name(self):
        # RETURN 1 at 8b140074: after a rename, a name-based hide picked the neighbour now called "Lemon curd".
        create, sku = self.created_and_counted()
        item, neighbour = self.till.items["NEWITEM"], self.till.items["FAKEITEM00002"]
        item["name"], neighbour["name"] = "The Lemon curd", "Lemon curd"
        item["modifiedTime"] += 1
        reply, hide = self.take_off(create)
        self.assertEqual(reply.splitlines()[0], f"Undo: take The Lemon curd (SKU {sku}) off the register?")
        self.assertNotIn("say hide", reply)
        self.assertEqual(json.loads(self.row(hide)["draft"])["item_id"], "NEWITEM")
        self.assertIn("The Lemon curd is hidden.", self.yes(hide)[0])
        self.assertEqual((item["hidden"], neighbour.get("hidden", False)), (True, False))
        self.assertEqual(self.writes()[-1], ("POST", "/items/NEWITEM"))

    def test_the_reverse_refuses_an_item_that_is_no_longer_the_one_created(self):
        create, _ = self.created_and_counted()
        self.till.items["NEWITEM"]["sku"] = "SOMEONE-ELSE"   # changed at the register: not the journalled SKU any more
        self.assertEqual(self.say(f"undo {create}"), "till-undo")
        self.assertEqual(self.replies(), ["I can't find the item that change added in the till any more, so I changed nothing. Check the till."])
        self.assertEqual(len(self.rows()), 2)   # no draft was made
        self.assertFalse(self.till.items["NEWITEM"].get("hidden", False))

    def test_a_create_reverse_is_not_drafted_once_the_sku_changed_even_with_the_same_timestamps(self):
        # RETURN 1 at fe489df6 (draft side): the plain build_undo branch skipped the SKU; a same-timestamp SKU change still hid it.
        _, create = self.draft("new item: Lemon curd, 8.50")
        self.yes(create)
        self.till.items["NEWITEM"]["sku"] = "REPLACED-SKU"   # identity changed, coarse timestamps untouched
        self.assertEqual(self.say(f"undo {create}"), "till-undo")
        self.assertEqual(self.replies(), ["I can't find the item that change added in the till any more, so I changed nothing. Check the till."])
        self.assertEqual((len(self.rows()), self.till.items["NEWITEM"].get("hidden", False)), (1, False))

    def test_a_create_reverse_is_refused_at_the_yes_when_the_sku_changed_after_the_draft(self):
        # RETURN 1 at fe489df6 (approval side): the yes compared id + timestamps, not the SKU. Both reverse shapes are checked.
        for counted in (False, True):
            with self.subTest(counted=counted):
                if counted:
                    create, _ = self.created_and_counted(name="Fig jam")
                else:
                    _, create = self.draft("new item: Fig jam, 8.50")
                    self.yes(create)
                _, hide = self.take_off(create)
                item_id = json.loads(self.row(create)["result"])["result_item_id"]
                item = self.till.items[item_id]
                item["sku"] = "REPLACED-SKU"
                before = list(self.writes())
                self.assertEqual(self.say(f"yes {hide}"), "till-approved")
                self.assertIn("ask for a fresh draft", self.replies()[0])
                self.assertEqual((item.get("hidden", False), self.writes(), self.row(hide)["status"]), (False, before, "failed"))
                self.till.items.pop(item_id)   # the next round's create gets a fresh synthetic id

    def test_a_reverse_approved_after_the_item_moved_again_is_refused(self):
        create, _ = self.created_and_counted()
        _, hide = self.take_off(create)
        self.till.items["NEWITEM"]["modifiedTime"] += 1   # someone touched it between the reverse draft and its yes
        self.assertEqual(self.say(f"yes {hide}"), "till-approved")
        self.assertIn("ask for a fresh draft", self.replies()[0])
        self.assertFalse(self.till.items["NEWITEM"].get("hidden", False))


class ReverseAtTheCap(LiveTill):
    """RETURN 2 at 8b140074: the reverse must stay possible when the normal daily writes are used up."""
    CAP = 2

    def test_the_reverse_goes_when_create_and_count_used_the_whole_cap(self):
        create, _ = self.created_and_counted()
        self.assertEqual(self.say("set Hass avocado to 7"), "till-draft")   # the normal writes are used up ...
        self.assertIn("which is my daily limit. Nothing was changed.", self.replies()[0])
        _, hide = self.take_off(create)                                     # ... the reverse is an undo: never capped
        self.assertIn("Lemon curd is hidden.", self.yes(hide)[0])
        self.assertEqual((self.till.items["NEWITEM"]["hidden"], self.till.items["FAKEITEM00002"]["itemStock"]["quantity"]), (True, 40))

    def test_an_uncertain_count_uses_the_last_slot_and_the_reverse_still_goes(self):
        reply, create = self.draft("new item: Lemon curd, 8.50")
        sku = re.search(r"SKU: (\S+)", reply)[1]
        self.yes(create)
        _, count = self.draft(f"set {sku} to 5")
        self.till.lose = True                       # the count lands but its reply is lost: uncertain, never resent
        self.assertEqual(self.yes(count), [chat.NOT_DONE["uncertain"]])
        self.till.lose = False
        self.assertEqual(self.till.items["NEWITEM"]["itemStock"]["quantity"], 5)
        self.assertEqual(self.say(f"set {sku} to 6"), "till-draft")   # the uncertain attempt counts against the cap ...
        self.assertIn("which is my daily limit", self.replies()[0])
        _, hide = self.take_off(create)                               # ... and the bound reverse is still there
        self.assertIn("Lemon curd is hidden.", self.yes(hide)[0])
        self.assertEqual(self.writes(), [("POST", "/items"), ("PUT", "/item_stocks/NEWITEM"), ("POST", "/items/NEWITEM")])
        self.assertTrue(self.till.items["NEWITEM"]["hidden"])
