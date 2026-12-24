"""AGE-2237: Clover item safety (reports/pilot/hass/research/CLOVER-ITEM-SAFETY.md sections 3 and 8).

- every write carries only the fields it changes; no tax/revenue/server field; a link call must name both sides; DELETE is one
  item, no body, never the bulk form (client.check_write, used by the live and the dry-run client alike);
- "take X off the till" is a soft delete: hidden + not for sale + autoManage off in ONE call, read back, and undo writes the
  saved values back;
- "delete X from the till permanently" deletes only an item Hass added hidden and never showed since; the read-back must find
  no such item; there is no undo; the shared-key TESTITEM may be deleted once.
Synthetic tills only (hass.tests.clover_fake.FakeClover and the admission harness's till), fake token files, sockets patched.
Run: python3 -B -m unittest hass.tests.test_clover_item_safety -v
"""
import json
import os
import tempfile
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from hass import voice
from hass.clover import admission, chat, drafts as d
from hass.clover.client import CloverRefused, CloverWriteClient, Response, check_write
from hass.clover.config import from_settings
from hass.clover.mapper import parse_item
from hass.simple import executors
from hass.tests.clover_fake import FakeClover
from hass.tests.test_clover_admission import Admitted
from hass.tests.test_clover_client import FAKE_TOKEN, NoNetwork
from hass.tests.test_clover_one_item import NewItemTill

OWNER = ("fixture-owner", "fixture-private-chat")
NOW = datetime(2032, 3, 4, 18, 0, tzinfo=timezone.utc)
KOMBUCHA = {"id": "FAKEITEM90001", "name": "Kombucha", "sku": "KOMB1", "price": 450, "priceType": "FIXED",
            "hidden": False, "available": True, "autoManage": True, "modifiedTime": 5,
            "itemStock": {"item": {"id": "FAKEITEM90001"}, "quantity": 9, "modifiedTime": 5}}
SHOP_ITEM = {"id": "FAKEITEM90002", "name": "Old jam", "sku": "JAM1", "price": 600, "priceType": "FIXED",
             "hidden": True, "available": True, "autoManage": False, "modifiedTime": 6}


class WriteShapes(NoNetwork):
    def test_only_hass_shapes_are_sent(self):
        ok = (("POST", "/items", {"name": "Blue mug", "price": 1400, "priceType": "FIXED", "sku": "AS-1", "hidden": True}),
              ("POST", "/items/ABC123", {"hidden": True, "available": False, "autoManage": False}),
              ("PUT", "/item_stocks/ABC123", {"quantity": 3}),
              ("POST", "/category_items", {"elements": [{"category": {"id": "CAT1"}, "item": {"id": "ABC123"}}]}),
              ("DELETE", "/items/ABC123", None))
        for method, path, body in ok:
            with self.subTest(method=method, path=path):
                check_write(method, path, body)

    def test_copied_sample_bodies_one_sided_links_and_bulk_deletes_are_refused(self):
        bad = (("POST", "/items/ABC123", {"hidden": False, "available": True, "autoManage": False, "defaultTaxRates": True,
                                          "isRevenue": False}),                       # Clover's own sample update body
               ("POST", "/items/ABC123", {"price": 100, "cost": 50}),                # a cost goes alone, never next to a price
               ("POST", "/items", {"cost": 50}), ("POST", "/items/ABC123", {"cost": "50"}), ("POST", "/items/ABC123", {"cost": -1}),
               ("POST", "/items/ABC123", {"cost": 0.5}), ("POST", "/items/ABC123", {"cost": True}),
               ("POST", "/items/ABC123", {"itemStock": {"quantity": 1}}),
               ("POST", "/items/ABC123", {"id": "OTHER", "hidden": True}),
               ("POST", "/items/ABC123", {}),
               ("PUT", "/item_stocks/ABC123", {"quantity": 1, "stockAlertThreshold": 2}),
               ("POST", "/category_items", {"elements": [{"item": {"id": "ABC123"}}]}),   # = remove ALL its categories
               ("POST", "/category_items", {"elements": [{"category": {"id": "CAT1"}}]}),
               ("POST", "/category_items", {"elements": []}),
               ("POST", "/category_items", {"elements": [{"category": {"id": "CAT1"}, "item": {"id": "{newItemId}"}}]}),
               ("POST", "/category_items?delete=true", {"elements": [{"category": {"id": "C"}}]}),                      # = empty the category
               ("POST", "/category_items?delete=true", {"elements": [{"item": {"id": "I"}}]}),
               ("POST", "/category_items?delete=true", {"elements": [{"category": {"id": "C"}, "item": {"id": i}} for i in ("I", "J")]}),
               ("POST", "/category_items?delete=true&x=1", {"elements": [{"category": {"id": "C"}, "item": {"id": "I"}}]}),
               ("POST", "/items/ABC123?delete=true", {"hidden": True}),
               ("POST", "/categories", {"name": "Jam", "items": [{"id": "I"}]}), ("POST", "/categories", {"name": " "}), ("POST", "/categories", {"name": 7}),
               *(("POST", "/categories/C1", {"name": "Jam", **more}) for more in ({"items": []}, {"deleted": True}, {"sortOrder": 1}, {"id": "C2"})),   # only its name
               ("POST", "/categories/C1", {"deleted": True}), ("PUT", "/categories/C1", {"name": "Jam"}),
               ("DELETE", "/items", None), ("DELETE", "/items?itemIds=A,B", None), ("DELETE", "/items/A,B", None),
               ("DELETE", "/items/ABC123", {}), ("DELETE", "/item_stocks/ABC123", None), ("DELETE", "/categories/C1", None))
        for method, path, body in bad:
            with self.subTest(method=method, path=path, body=body), self.assertRaises(CloverRefused):
                check_write(method, path, body)

    def test_a_refused_write_sends_nothing(self):
        sent = []
        writer = CloverWriteClient("FAKEMERCH0001", _Token(), lambda r: sent.append(r) or Response(200), min_interval=0)
        with self.assertRaises(CloverRefused):
            writer.write("POST", "/items/ABC123", {"hidden": True, "defaultTaxRates": True})
        self.assertEqual(sent, [])

    def test_every_builder_sends_only_allowed_shapes(self):
        cfg = from_settings({"environment": "sandbox", "merchantId": "FAKEMERCH0001", "tokenFile": "/nowhere/read"})
        item = parse_item({**KOMBUCHA})
        made = d.build_create_counted("Blue mug", "14.00", None, "5", [], cfg)
        drafts = (d.build_create_item("Blue mug", 1400, None, [], cfg, hidden=True), made, d.build_set_price(item, 500, cfg),
                  d.build_set_stock(item, 3, cfg), d.build_set_hidden(item, True, cfg), d.build_take_off(item, cfg),
                  d.build_delete_item(parse_item({**SHOP_ITEM, "sku": "AS-GEN-X-01"}),
                                      {"kind": "create_item", "result_item_id": "FAKEITEM90002",
                                       "after": {"sku": "AS-GEN-X-01", "hidden": True}}, cfg))
        for draft in drafts:
            for request in draft.requests:
                with self.subTest(kind=draft.kind, path=request["path"]):
                    path = request["path"].replace("{newItemId}", "NEW1")
                    body = json.loads(json.dumps(request["json"]).replace("{newItemId}", "NEW1"))
                    check_write(request["method"], path, body)


class _Token:
    def authorization(self):
        return "Bearer " + FAKE_TOKEN


class RemovalTill(FakeClover):
    def _write(self, route, item_id, body):
        if route == "/items":  # The fixture till supplies its sale settings after the original request is logged.
            body = {**body, "available": True, "autoManage": False}
        return super()._write(route, item_id, body)


class TillRemove(NoNetwork):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        os.chmod(self.state, 0o700)
        for name in ("fake-read", "fake-write"):
            token = self.state / name
            token.write_text(FAKE_TOKEN)
            token.chmod(0o600)
        self.block = {"environment": "sandbox", "merchantId": "FAKEMERCH0001", "tokenFile": str(self.state / "fake-read"),
                      "writeTokenFile": str(self.state / "fake-write"), "writes": True, "liveApproved": True}
        self.till = RemovalTill(items=[KOMBUCHA, SHOP_ITEM])
        engine = chat.BundleEngine(self.state, from_settings(self.block),
                                   lambda t, check=None: CloverWriteClient("FAKEMERCH0001", t, self.till,
                                                                            min_interval=0, check=check), mike=OWNER)
        self.desk = chat.TillDesk(str(self.state), self.block, engine=engine)

    def ask(self, text):
        intent = self.desk.parse(text)
        self.assertEqual(intent[0], "till", (text, intent))
        return self.strict(self.desk.answer(intent, NOW, sender=OWNER[0], chat=OWNER[1], worktree=None))

    def strict(self, text):
        delivered, broken = voice.guard(text, long_ok=True)
        self.assertEqual(broken, [], voice.plain(text))
        return delivered

    @staticmethod
    def code(reply):
        import re
        found = re.search(r"yes ([0-9a-f]{8}) to do this", reply)
        assert found, reply
        return found[1]

    def yes(self, code):
        return self.strict(self.desk.approve(code, sender=OWNER[0], chat=OWNER[1])[0])

    def undo(self, code):
        return self.strict(self.desk.answer(("undo", code), NOW, sender=OWNER[0], chat=OWNER[1], worktree=None))

    def writes(self):
        return [(m, t.split("/")[-2] if t.count("/") > 4 else t.rsplit("/", 1)[-1], b) for m, t, b in self.till.log if m != "GET"]

    def journal(self, code):
        with self.desk.engine.journal.locked() as db:
            row = db.execute("SELECT status, draft, result FROM changes WHERE code=?", (code,)).fetchone()
        return row["status"], json.loads(row["draft"]), json.loads(row["result"]) if row["result"] else None

    def test_take_off_is_one_call_of_three_fields_read_back_and_undone_exactly(self):
        reply = self.ask("take Kombucha off the till")
        self.assertIn("Take Kombucha (SKU KOMB1) off the till?", reply)
        self.assertIn("After: on the register: hidden; for sale: no", reply)
        self.assertIn("Nothing is deleted", reply)
        self.assertIn("Show online", reply)
        code = self.code(reply)
        self.assertEqual(self.till.log[-1][0], "GET")   # a draft only reads
        done = self.yes(code)
        self.assertIn("Kombucha is off the till: hidden and not for sale", done)
        self.assertIn(f"undo {code}", done)
        item = self.till._items["FAKEITEM90001"]
        self.assertEqual((item["hidden"], item["available"], item["autoManage"]), (True, False, False))
        self.assertEqual(item["itemStock"]["quantity"], 9)                       # the count is untouched
        self.assertEqual([w for w in self.till.log if w[0] != "GET"],
                         [("POST", "/v3/merchants/{id}/items/{id}", {"hidden": True, "available": False, "autoManage": False})])
        status, draft, result = self.journal(code)
        self.assertEqual((status, draft["before"]), ("applied", {"hidden": False, "available": True, "autoManage": True}))
        back = self.undo(code)
        self.assertIn("Undo: put Kombucha (SKU KOMB1) back on the till as it was?", back)
        self.assertIn("is back as it was", self.yes(self.code(back)))
        self.assertEqual((item["hidden"], item["available"], item["autoManage"]), (False, True, True))
        self.assertEqual(self.till.log[-2][2], {"hidden": False, "available": True, "autoManage": True})

    def test_remove_from_the_till_is_a_take_off_and_only_changed_fields_are_sent(self):
        self.till._items["FAKEITEM90001"].update(autoManage=False, available=False)
        code = self.code(self.ask("remove kombucha from the till"))
        self.yes(code)
        self.assertEqual(self.till.log[-2][2], {"hidden": True})
        self.assertEqual(self.journal(code)[1]["before"], {"hidden": False})

    def test_a_minimal_take_off_still_needs_all_three_flags_on_readback(self):
        item = self.till._items["FAKEITEM90001"]
        item.update(autoManage=False, available=False)
        code = self.code(self.ask("take kombucha off the till"))
        draft = self.journal(code)[1]
        self.assertEqual(draft["after"], {"hidden": True})
        self.assertTrue(self.desk.engine._matches(draft, dict(item, hidden=True)))
        for unexpected in ({"available": True}, {"autoManage": True}):
            with self.subTest(unexpected=unexpected):
                self.assertFalse(self.desk.engine._matches(draft, dict(item, hidden=True, **unexpected)))

    def test_incomplete_till_flags_cannot_prove_a_take_off_or_its_undo(self):
        item = self.till._items["FAKEITEM90001"]
        item.update(autoManage=False, available=False)
        before = dict(item)
        code = self.code(self.ask("take kombucha off the till"))
        self.yes(code)
        taken_off = dict(item)
        undo = self.code(self.undo(code))
        for step, approved, current, after in (("remove", code, before, taken_off),
                                                ("undo", undo, taken_off, before)):
            entry = self.journal(approved)[1]
            draft = d.Draft(**{k: entry[k] for k in d.Draft.__dataclass_fields__})
            for key in ("hidden", "available", "autoManage"):
                for value in ("missing", None, 0, 1, "false"):
                    with self.subTest(step=step, key=key, value=value):
                        at_yes, receipt = dict(current), dict(after)
                        for row in (at_yes, receipt):
                            if value == "missing":
                                del row[key]
                            else:
                                row[key] = value
                        self.assertTrue(d.is_stale(draft, parse_item(at_yes)))
                        self.assertFalse(self.desk.engine._matches(entry, receipt))

    def test_missing_management_setting_stops_offer_approval_and_undo_without_guessing(self):
        item = self.till._items["FAKEITEM90001"]
        item.update(autoManage=False, available=False)
        code = self.code(self.ask("take kombucha off the till"))
        del item["autoManage"]
        self.assertIn("till changed", self.yes(code))
        self.assertNotIn("yes ", self.ask("take kombucha off the till"))
        self.assertEqual(self.writes(), [])
        item["autoManage"] = False
        code = self.code(self.ask("take kombucha off the till"))
        self.yes(code)
        undo = self.code(self.undo(code))
        item["autoManage"] = None
        self.assertIn("till changed", self.yes(undo))
        self.assertNotIn("yes ", self.undo(code))
        self.assertEqual(len(self.writes()), 1)

    def test_take_off_and_undo_keep_newer_availability_outside_the_minimal_write(self):
        item = self.till._items["FAKEITEM90001"]
        item.update(autoManage=False, available=False)
        code = self.code(self.ask("take kombucha off the till"))
        item["available"] = True
        self.assertIn("till changed", self.yes(code))
        self.assertEqual(self.writes(), [])
        item["available"] = False
        code = self.code(self.ask("take kombucha off the till"))
        self.assertIn("is off the till", self.yes(code))
        undo = self.code(self.undo(code))
        item["available"] = True
        self.assertIn("till changed", self.yes(undo))
        self.assertIn("changed again", self.undo(code))
        self.assertEqual(len(self.writes()), 1)

    def test_take_off_undo_refuses_a_newer_value(self):
        code = self.code(self.ask("take Kombucha off the till"))
        self.yes(code)
        self.till._items["FAKEITEM90001"].update(hidden=False)
        self.till._touch(self.till._items["FAKEITEM90001"])
        self.assertIn("changed again", self.undo(code))
        self.assertFalse(self.till._items["FAKEITEM90001"]["hidden"])

    def test_delete_needs_permanently_and_only_takes_an_item_hass_added_hidden(self):
        made = self.code(self.ask("new hidden item: TESTITEM, 1.23"))
        self.assertIn("is in it", self.yes(made))
        new_id = self.journal(made)[2]["result_item_id"]
        reply = self.ask("delete TESTITEM from the till permanently")
        self.assertIn("for good", reply)
        self.assertIn("Clover can't undo a delete", reply)
        code = self.code(reply)
        self.assertEqual(self.journal(code)[1]["before"]["sku"], self.journal(made)[2]["after"]["sku"])   # snapshot kept
        done = self.yes(code)
        self.assertIn("TESTITEM is gone", done)
        self.assertNotIn("undo", done)
        self.assertNotIn(new_id, self.till._items)
        self.assertEqual([(m, b) for m, t, b in self.till.log if m == "DELETE"], [("DELETE", None)])
        self.assertEqual(self.till.log[-1][0], "GET")                             # read back by the single-item call
        status, _, result = self.journal(code)
        self.assertEqual((status, result["read_back"]), ("applied", "not-found"))
        self.assertIn("can't bring a deleted item back", self.undo(code))
        self.assertEqual([m for m, *_ in self.till.log].count("DELETE"), 1)

    def test_delete_refuses_items_hass_did_not_add_hidden_or_that_were_shown(self):
        for text in ("delete Old jam from the till permanently", "delete Kombucha from the till permanently"):
            with self.subTest(text=text):
                self.assertIn("I only delete a till item for good when I added it myself", self.ask(text))
        shown = self.code(self.ask("new hidden item: Shown thing, 2.00"))
        self.yes(shown)
        self.yes(self.code(self.ask("show Shown thing on the till")))
        self.yes(self.code(self.ask("hide Shown thing on the till")))
        self.assertIn("I only delete a till item for good when I added it myself", self.ask("delete Shown thing from the till permanently"))
        visible = self.code(self.ask("new item: Visible thing, 2.00"))
        self.yes(visible)
        self.yes(self.code(self.ask("hide Visible thing on the till")))
        self.assertIn("I only delete", self.ask("delete Visible thing from the till permanently"))
        self.assertNotIn("DELETE", [m for m, *_ in self.till.log])

    def test_an_interrupted_delete_is_settled_by_reading_never_resent(self):
        made = self.code(self.ask("new hidden item: TESTITEM, 1.23"))
        self.yes(made)
        code = self.code(self.ask("delete TESTITEM from the till permanently"))
        new_id = self.journal(made)[2]["result_item_id"]
        with self.desk.engine.journal.locked() as db:
            db.execute("UPDATE changes SET status='intent' WHERE code=?", (code,))
        self.till._items.pop(new_id)          # the call went out; the reply was lost
        self.desk.engine.recover()
        self.assertEqual(self.journal(code)[0], "applied")
        self.assertNotIn("DELETE", [m for m, *_ in self.till.log])

    def test_delete_refuses_a_changed_snapshot_even_when_the_timestamp_does_not_move(self):
        made = self.code(self.ask("new hidden item: TESTITEM, 1.23"))
        self.yes(made)
        item = self.till._items[self.journal(made)[2]["result_item_id"]]
        code = self.code(self.ask("delete TESTITEM from the till permanently"))
        item["hidden"] = False
        self.assertIn("till changed", self.yes(code))
        self.assertEqual(self.journal(code)[0], "failed")
        self.assertNotIn("DELETE", [m for m, *_ in self.till.log])

    def test_delete_needs_complete_sale_settings_on_both_reads(self):
        made = self.code(self.ask("new hidden item: TESTITEM, 1.23"))
        self.yes(made)
        item = self.till._items[self.journal(made)[2]["result_item_id"]]
        code = self.code(self.ask("delete TESTITEM from the till permanently"))
        del item["autoManage"]
        self.assertIn("till changed", self.yes(code))
        self.assertIn("couldn't check", self.ask("delete TESTITEM from the till permanently"))
        self.assertNotIn("DELETE", [m for m, *_ in self.till.log])

    def test_only_the_approved_items_deleted_flag_can_confirm_an_interrupted_delete(self):
        made = self.code(self.ask("new hidden item: TESTITEM, 1.23"))
        self.yes(made)
        item_id = self.journal(made)[2]["result_item_id"]
        for raw, expected in (({"deleted": True}, ("uncertain", "unread")),
                              ({"id": "OTHER", "deleted": True}, ("uncertain", "unread")),
                              ({"id": item_id, "deleted": True}, ("applied", "not-found"))):
            with self.subTest(raw=raw):
                code = self.code(self.ask("delete TESTITEM from the till permanently"))
                with self.desk.engine.journal.locked() as db:
                    db.execute("UPDATE changes SET status='intent' WHERE code=?", (code,))
                with patch.object(self.desk.engine, "_client") as client:
                    client.return_value.get_item.return_value = raw
                    self.desk.engine.recover()
                    client.return_value.get_item.assert_called_once_with(item_id)
                    client.return_value.write.assert_not_called()
                status, _, result = self.journal(code)
                self.assertEqual((status, result["read_back"]), expected)

    def test_a_hidden_item_still_for_sale_is_taken_off_by_name_and_the_delete_fallback_works(self):
        refusal = self.ask("delete Old jam from the till permanently")
        self.assertIn("say take Old jam off the till", refusal)
        reply = self.ask("take Old jam off the till")              # the fallback sentence, as offered
        self.assertIn("Now: on the register: hidden; for sale: yes", reply)
        self.yes(self.code(reply))
        self.assertEqual(self.till.log[-2][2], {"available": False})
        self.assertFalse(self.till._items["FAKEITEM90002"]["available"])
        self.till._items["FAKEITEM90003"] = {**KOMBUCHA, "id": "FAKEITEM90003", "name": "Old jam", "sku": "JAM2",
                                             "itemStock": None}
        self.assertIn("More than one item in the till is called that", self.ask("take Old jam off the till"))
        self.assertIn("Take Old jam (SKU JAM2) off the till?", self.ask("take JAM2 off the till"))

    def test_fixed_sentences(self):
        for text, kind in (("take Kombucha off the till", "take_off"), ("remove kombucha from the till", "take_off"),
                           ("delete TESTITEM from the till permanently", "delete"),
                           ("permanently delete TESTITEM from the till", "delete"),
                           ("remove TESTITEM from the till for good", "delete")):
            with self.subTest(text=text):
                self.assertEqual(self.desk.parse(text)[1], kind)
        read_only = chat.TillDesk(str(self.state), self.block)
        self.assertEqual(read_only.answer(read_only.parse("take Kombucha off the till"), NOW), chat.WRITE_REPLY)


class PlaybookExecutor(NoNetwork):
    def test_delete_only_on_his_own_word_permanently(self):
        fields = {"kind": "delete", "item": "TESTITEM"}
        self.assertEqual(executors.till(fields, {"said": "please delete the TESTITEM from clover permanently"}),
                         {"till": "delete TESTITEM from the till permanently"})
        for said in ("delete the TESTITEM from clover", ""):
            with self.subTest(said=said):
                plan = executors.till(fields, {"said": said})
                self.assertIn("take TESTITEM off the till", plan["reply"])
        self.assertEqual(executors.till({"kind": "take_off", "item": "figs"}, {}), {"till": "take figs off the till"})

    def test_permanence_must_be_a_request_for_this_item_on_the_till(self):
        fields = {"kind": "delete", "item": "TESTITEM"}
        for said in ("delete TESTITEM from the till permanently", "Permanently remove TESTITEM from Clover!",
                     "remove the TESTITEM off the register for good please", "please delete TESTITEM forever from the till"):
            with self.subTest(said=said):
                self.assertEqual(executors.till(fields, {"said": said}), {"till": "delete TESTITEM from the till permanently"})
        for said in ("don't delete TESTITEM from the till permanently", "remove TESTITEM from the till but not permanently",
                     "delete OTHER from the till permanently", "delete TESTITEM from the website permanently",
                     "does removing TESTITEM from Clover delete it forever?", "delete TESTITEM from the till permanently?",
                     'he said "delete TESTITEM from the till permanently"', "remove TESTITEM from the till. Keep it forever."):
            with self.subTest(said=said):
                plan = executors.till(fields, {"said": said})
                self.assertNotIn("till", plan)
                self.assertEqual(voice.guard(plan["reply"], long_ok=True)[1], [])
        plan = executors.till({"kind": "delete", "item": "PRIVATE-MARKER"}, {"said": "delete TESTITEM from the till permanently"})
        self.assertNotIn("PRIVATE-MARKER", plan["reply"])


class DeletingTill(NewItemTill):
    crash_delete = False

    def __call__(self, req):
        item_id = urlsplit(req.url).path.rsplit("/", 1)[-1]
        if req.method == "DELETE":
            self.seen.append(req)
            gone = self.items.pop(item_id, None)
            if self.crash_delete:
                raise KeyboardInterrupt("simulated sender death after the delete went out")
            return Response(200, {}, b"") if gone else Response(404, {}, b"")
        if req.method == "GET" and "/items/" in urlsplit(req.url).path and item_id not in self.items:
            self.seen.append(req)
            return Response(404, {}, b"")
        response = super().__call__(req)
        if req.method == "POST" and req.url.endswith("/items"):
            self.items["NEWITEM"].update(available=True, autoManage=False)
        return response


class SharedKeyTestitemDelete(Admitted):
    def token_settings(self):
        return {"environment": "production", "tokenFile": str(self.token), "singleKeyTestitem": True}

    def setUp(self):
        super().setUp()
        self.till = DeletingTill()
        self.open()
        self.made = self.offer(d.build_create_item("TESTITEM", 123, None, [], self.cfg, hidden=True))
        self.assertEqual(self.yes(self.made), "applied")

    def delete_draft(self):
        created = json.loads(self.rows()[self.made]["result"])
        return d.build_delete_item(parse_item(self.till.items["NEWITEM"]), created, self.cfg)

    def test_the_shared_key_deletes_its_own_testitem_once(self):
        draft = self.delete_draft()
        for forged in (replace(draft, item_id="FAKEITEM00001",
                               requests=({"method": "DELETE", "path": "/items/FAKEITEM00001", "json": None},)),
                       replace(draft, requests=({"method": "POST", "path": "/items/NEWITEM", "json": {"hidden": True}},)),
                       replace(draft, label="Real item")):
            with self.subTest(forged=forged.requests), self.assertRaisesRegex(d.DraftRefused, "only delete the hidden TESTITEM"):
                self.offer(forged)
        code, again = self.offer(draft), self.offer(draft)
        self.assertEqual(self.yes(code), "applied")
        self.assertEqual(self.writes(), [("POST", "/items"), ("DELETE", "/items/NEWITEM")])
        self.assertNotIn("NEWITEM", self.till.items)
        self.assertEqual(json.loads(self.rows()[code]["result"])["read_back"], "not-found")
        with self.assertRaisesRegex(d.DraftRefused, "delete was already attempted"):
            self.yes(again)
        with self.assertRaisesRegex(d.DraftRefused, "already attempted"):
            self.offer(d.build_create_item("TESTITEM", 123, None, [], self.cfg, hidden=True))
        self.assertEqual(len(self.writes()), 2)

    def test_a_stop_before_the_delete_sends_nothing(self):
        code = self.offer(self.delete_draft())
        self.stop()
        with self.assertRaises(d.DraftRefused):
            self.yes(code)
        self.assertEqual(self.writes(), [("POST", "/items")])
        self.assertIn("NEWITEM", self.till.items)

    def test_a_delete_cut_off_mid_call_is_settled_by_the_next_sender_by_reading_never_resent(self):
        from unittest.mock import patch
        from hass.clover import sender
        code = self.offer(self.delete_draft())
        self.till.crash_delete = True
        with self.assertRaises(KeyboardInterrupt):
            self.yes(code)                                         # the sender died after the DELETE went out
        self.assertEqual(self.rows()[code]["status"], "intent")
        sender._reconcile(self.engine.journal)                     # the supervisor's own step after the kill
        self.assertEqual(self.rows()[code]["status"], "uncertain")
        self.assertEqual(admission.close_session(self.engine.journal, self.clock)["result"], "ok")
        self.till.crash_delete = False
        events = []
        with patch.object(admission, "authorized", return_value=False):   # end serve() right after its start-up
            self.assertEqual(sender.serve(self.engine.journal, self.make(), self.cfg, 5, self.clock, events.append), 0)
        self.assertIn({"event": "settled-deletes", "rows": 1}, events)
        row = self.rows()[code]
        self.assertEqual((row["status"], json.loads(row["result"])["read_back"]), ("applied", "not-found"))
        self.assertEqual(self.writes(), [("POST", "/items"), ("DELETE", "/items/NEWITEM")])   # never resent


class SharedKeyTestitemPriceUndo(SharedKeyTestitemDelete):
    """AGE-2389 (G 12-09, verbatim: "Yes: allow the price-change and undo test on TESTITEM only, then delete it"): the
    shared key may change its own TESTITEM $1.23 -> $1.24 and undo exactly that back to $1.23, once each, then delete it."""

    def item(self):
        return parse_item(self.till.items["NEWITEM"])

    def price_draft(self, cents=124):
        return d.build_set_price(self.item(), cents, self.cfg)

    def undo_draft(self, code):
        return d.build_undo(json.loads(self.rows()[code]["result"]), self.item(), self.cfg)

    def test_price_then_undo_then_delete_each_once(self):
        price = self.offer(self.price_draft())
        self.assertEqual(self.yes(price), "applied")
        self.assertEqual(self.till.items["NEWITEM"]["price"], 124)
        with self.assertRaisesRegex(d.DraftRefused, "price test was already attempted"):
            self.offer(replace(self.price_draft(125), after={"price": 124}, before={"price": 123}))
        back = self.undo_draft(price)
        undo = self.offer(back)
        self.assertEqual(self.yes(undo), "applied")
        self.assertEqual(self.till.items["NEWITEM"]["price"], 123)
        with self.assertRaisesRegex(d.DraftRefused, "undo was already attempted"):
            self.offer(back)   # the very same undo again
        self.assertEqual(self.writes(), [("POST", "/items"), ("POST", "/items/NEWITEM"), ("POST", "/items/NEWITEM")])
        self.assertEqual(self.yes(self.offer(self.delete_draft())), "applied")   # then the delete, as G said
        self.assertNotIn("NEWITEM", self.till.items)

    def test_nothing_but_that_price_move_and_its_undo(self):
        draft = self.price_draft()
        for forged in (self.price_draft(125), self.price_draft(99),
                       replace(draft, label="Real item"),
                       replace(draft, item_id="FAKEITEM00001",
                               requests=({"method": "POST", "path": "/items/FAKEITEM00001", "json": {"price": 124}},)),
                       replace(draft, requests=({"method": "POST", "path": "/items/NEWITEM", "json": {"price": 124, "hidden": False}},)),
                       replace(draft, undo_of="clv-000000000000")):   # an undo of nothing applied
            with self.subTest(forged=forged.requests), self.assertRaisesRegex(d.DraftRefused, "only change the TESTITEM"):
                self.offer(forged)
        with self.assertRaisesRegex(d.DraftRefused, "site bundles"):   # a website op never rides a till price draft
            self.offer(replace(draft, site_ops=({"op": "product.set_availability"},)))
        self.assertEqual(self.writes(), [("POST", "/items")])

    def test_the_undo_must_reverse_the_applied_price_change(self):
        price = self.offer(self.price_draft())
        self.assertEqual(self.yes(price), "applied")
        undo = self.undo_draft(price)
        for forged in (replace(undo, undo_of="clv-000000000000"),
                       replace(undo, after={"price": 120}, requests=({"method": "POST", "path": "/items/NEWITEM", "json": {"price": 120}},))):
            with self.subTest(forged=forged.undo_of), self.assertRaisesRegex(d.DraftRefused, "only change the TESTITEM"):
                self.offer(forged)
        self.assertEqual(self.writes(), [("POST", "/items"), ("POST", "/items/NEWITEM")])

    def test_a_stop_before_the_price_change_sends_nothing(self):
        code = self.offer(self.price_draft())
        self.stop()
        with self.assertRaises(d.DraftRefused):
            self.yes(code)
        self.assertEqual(self.writes(), [("POST", "/items")])
        self.assertEqual(self.till.items["NEWITEM"]["price"], 123)


class SharedKeyTestitemChat(Admitted):
    """RETURN 1 (#787): G's documented chat sentences, end to end through the TillDesk with the shared key in an attended
    session: create the hidden TESTITEM, change its price by name, approve, undo, approve, delete permanently, approve."""

    def token_settings(self):
        return {"environment": "production", "tokenFile": str(self.token), "singleKeyTestitem": True}

    def setUp(self):
        super().setUp()
        self.till = DeletingTill()
        self.engine = chat.BundleEngine(self.state, self.cfg, self.make().factory, mike=("mike", "private"), clock=self.clock,
                                        attended=True)   # the engine the host gives the till desk
        self.open()
        self.desk = chat.TillDesk(str(self.state), self.settings, engine=self.engine)

    def say(self, text, intent=None):
        intent = intent or self.desk.parse(text)
        self.assertEqual(intent[0] if text else "undo", "till" if text else "undo", (text, intent))
        return voice.plain(self.desk.answer(intent, NOW, sender="mike", chat="private", worktree=None))

    def yes(self, code, engine=None):
        return voice.plain(self.desk.approve(code, sender="mike", chat="private")[0])

    def test_create_price_undo_delete_by_the_documented_sentences(self):
        code = TillRemove.code(self.say("new hidden till item: TESTITEM, 1.23"))
        self.assertIn("read the till back", self.yes(code))
        reply = self.say("change the price of TESTITEM to 1.24")
        self.assertIn("$1.23 -> $1.24", reply)
        price = TillRemove.code(reply)
        self.assertIn("$1.24", self.yes(price))
        self.assertEqual(self.till.items["NEWITEM"]["price"], 124)
        reply = self.say("", ("undo", price))
        self.assertIn("$1.24 -> $1.23", reply)
        self.assertIn("$1.23", self.yes(TillRemove.code(reply)))
        self.assertEqual(self.till.items["NEWITEM"]["price"], 123)
        self.yes(TillRemove.code(self.say("delete TESTITEM from the till permanently")))
        self.assertNotIn("NEWITEM", self.till.items)
        self.assertEqual(self.writes(), [("POST", "/items"), ("POST", "/items/NEWITEM"), ("POST", "/items/NEWITEM"),
                                         ("DELETE", "/items/NEWITEM")])

    def test_another_hidden_item_named_testitem_is_never_the_target(self):
        code = TillRemove.code(self.say("new hidden till item: TESTITEM, 1.23"))
        self.yes(code)
        sku = self.till.items["NEWITEM"]["sku"]
        self.till.items["FAKEITEM77777"] = {**self.till.items["NEWITEM"], "id": "FAKEITEM77777", "sku": "AS-GEN-TESTITEM-99"}
        reply = self.say("change the price of TESTITEM to 1.24")
        self.assertIn(f"TESTITEM (SKU {sku})", reply)   # the journalled item, by id, not a same-named one
        self.assertNotIn("AS-GEN-TESTITEM-99", reply)
        self.till.items["NEWITEM"]["name"] = "Something else"   # renamed since: never changed under the TESTITEM allowance
        self.assertIn("only change the TESTITEM", self.say("change the price of TESTITEM to 1.24"))
        self.assertEqual(self.writes(), [("POST", "/items")])


if __name__ == "__main__":
    import unittest
    unittest.main()
