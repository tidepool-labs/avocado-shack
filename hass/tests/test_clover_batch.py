"""One yes for a list of till changes (hass/clover/batch.py, docs/hass/CLOVER-AUTO.md kind A): the stop, skip and undo cases.

Synthetic till, fake token files, sockets patched (the admission harness). Run: python3 -B -m unittest hass.tests.test_clover_batch -v
"""
import html
import json
import re
import time
from dataclasses import replace
from datetime import datetime, timezone
from unittest import mock

from hass import statebackup, voice
from hass.clover import admission, batch, cache, chat, cli, credential, drafts as d, dryrun
from hass.clover.chat import BundleEngine
from hass.clover.client import CloverRefused, CloverWriteClient, Response, SessionEnded, check_write
from hass.clover.config import ConfigProblem, from_settings
from hass.clover.mapper import barcode, parse_items
from hass.clover.transport import UrllibTransport
from hass.tests.test_clover_admission import Admitted, voiced
from hass.tests.test_clover_cli import CliCase
from hass.tests.test_clover_client import NoNetwork
from hass.tests.test_clover_one_item import NewItemTill

PHOTO = "cd" * 32
CODES = {"Plum jam": "850019701012", "Rye loaf": "036000291452", "Fig bar": "4006381333931"}


def raw(n, name, **over):
    return {"id": f"BATCH{n:05d}", "name": name, "price": 500, "priceType": "FIXED", "hidden": False, "modifiedTime": 10 + n,
            "categories": {"elements": []}, **over}


def tail_id(req):
    return req.url.rsplit("/", 1)[1]


class ListTill(NewItemTill):
    """The synthetic till, answering 404 for an item that is not there, as Clover does."""

    lag = 0   # how many reads of the categories don't show a new one yet

    def __call__(self, req):
        if "/categories/" in req.url:   # one category: only its name
            self.seen.append(req)
            one = next(c for c in self.__dict__.setdefault("groups", [{"id": "FAKECAT00001", "name": "Pantry"}]) if c["id"] == req.url.rsplit("/", 1)[1])
            one.update(json.loads(req.body))
            return Response(200, {}, json.dumps(one).encode())
        if req.url.split("?", 1)[0].endswith("/categories"):
            self.seen.append(req)
            have = self.__dict__.setdefault("groups", [{"id": "FAKECAT00001", "name": "Pantry"}])
            if req.method == "POST":
                have.append({"id": f"MADECAT{len(have):03d}", **json.loads(req.body)})
                return Response(200, {}, json.dumps(have[-1]).encode())
            self.lag -= (late := self.lag > 0 and len(have) > 1)
            return Response(200, {}, json.dumps({"elements": have[:-1] if late else have}).encode())
        if req.url.split("?", 1)[0].endswith("/tags"):
            self.seen.append(req)
            return Response(200, {}, json.dumps({"elements": self.tags}).encode())
        if "/tag_items" in req.url:   # as category_items
            self.seen.append(req)
            (link,) = json.loads(req.body)["elements"]
            item = self.items[link["item"]["id"]]
            had = [t for t in item["tags"]["elements"] if t["id"] != link["tag"]["id"]]
            item["tags"] = {"elements": had if req.url.endswith("?delete=true") else [*had, next(t for t in self.tags if t["id"] == link["tag"]["id"])]}
            item["modifiedTime"] += 1
            return Response(200, {}, req.body)
        if req.url.split("?", 1)[0].endswith("/modifier_groups"):
            self.seen.append(req)
            return Response(200, {}, json.dumps({"elements": self.sets}).encode())
        if "/item_modifier_groups" in req.url:   # as category_items; an item shows the id and name of its sets
            self.seen.append(req)
            (link,) = json.loads(req.body)["elements"]
            item, group = self.items[link["item"]["id"]], link["modifierGroup"]["id"]
            had = [g for g in item["modifierGroups"]["elements"] if g["id"] != group]
            item["modifierGroups"] = {"elements": had if req.url.endswith("?delete=true") else [*had, {"id": group, "name": next(g["name"] for g in self.sets if g["id"] == group)}]}
            item["modifiedTime"] += 1
            return Response(200, {}, req.body)
        if "/category_items" in req.url:   # Clover's rule: the link is between the two ids; delete=true takes that link away
            self.seen.append(req)
            (link,) = json.loads(req.body)["elements"]
            item = self.items[link["item"]["id"]]
            had = [c for c in item.get("categories", {}).get("elements", []) if c["id"] != link["category"]["id"]]
            names = {c["id"]: c["name"] for c in self.__dict__.get("groups", ())}
            item["categories"] = {"elements": had if req.url.endswith("?delete=true") else [
                *had, {"id": link["category"]["id"], "name": names.get(link["category"]["id"], "Pantry")}]}
            item["modifiedTime"] += 1
            return Response(200, {}, req.body)
        tail = req.url.split("?", 1)[0].rsplit("/items/", 1)
        if len(tail) == 2 and tail[1] not in self.items:
            return Response(404, {}, b"{}")
        reply = super().__call__(req)
        if req.method == "PUT" and "/item_stocks/" in req.url:   # Clover answers with the count, not the item
            return Response(200, {}, json.dumps({"item": {"id": tail_id(req)}, **self.items[tail_id(req)]["itemStock"]}).encode())
        if req.method == "POST" and req.url.endswith("/items"):   # each new item its own id
            made = self.items.pop("NEWITEM")
            made["id"] = f"MADE{sum(i.startswith('MADE') for i in self.items) + 1:05d}"
            self.items[made["id"]] = made
            reply = Response(200, {}, json.dumps(made).encode())
        return reply


class Lists(Admitted):
    def setUp(self):
        super().setUp()
        self.write_token("fake-read")
        waits = mock.patch.object(batch, "READ_AGAIN", (0, 0, 0))
        waits.start()
        self.addCleanup(waits.stop)
        self.settings["listRows"] = 25   # the lists themselves are tested here; what ONE allows in class OneAtATime
        self.cfg = from_settings(self.settings)
        self.till = ListTill()
        self.till.items = {i["id"]: i for i in (raw(1, "Plum jam"), raw(2, "Rye loaf"), raw(3, "Fig bar"), raw(4, "Old tea", code="702168472063", sku="T-1"))}
        self.ids = {i["name"]: i["id"] for i in self.till.items.values()}
        self.engine = self.make()

    def make(self, cfg=None, transport=None):   # the production chat class, as hass/host.py and the attended sender build it
        def factory(token, check=None):
            return CloverWriteClient("FAKEMERCH0001", token, transport or self.till, min_interval=0, check=check)
        return BundleEngine(self.state, cfg or self.cfg, factory, mike=("mike", "private"), clock=self.clock, attended=True)

    def items(self):
        return parse_items(self.till.items.values())[0]

    def ask(self, *names):
        return [{"id": self.ids[n], "name": n, "code": CODES[n], "reads": [CODES[n]] * 2, "photo": PHOTO} for n in names]

    def offered(self, *names):
        return batch.offer(self.engine, batch.build("A", self.ask(*(names or CODES)), self.items()), sender="mike", chat="private")

    def outcome(self, code):
        made = batch.result(self.engine, code)
        return [o["status"] for o in made["outcome"]], made["stopped"], made["journal"]

    def said(self, code):
        """What the owner reads after his yes, through the real desk and the voice rules."""
        desk = chat.TillDesk(self.state, self.settings, engine=self.engine)
        text, ops = desk.approve(code, sender="mike", chat="private")
        self.assertEqual(ops, ())
        delivered, broken = voice.guard(text, long_ok=True)
        self.assertEqual(broken, [], text)
        return delivered

    def before_write(self, n, act):
        """`act` runs when the n-th write is about to be handed over (after its check, as another person or a crash would)."""
        real, seen = self.till, []

        def transport(req):
            if req.method != "GET":
                seen.append(1)
                if len(seen) == n:
                    act()
            return real(req)
        self.engine = self.make(transport=transport)

    def after_look(self, item_id, n, act):
        """`act` runs right after the n-th read of this item (None: of the whole list): another person typing in Clover between Hass's look and its write."""
        real, seen = self.till, []

        def transport(req):
            reply = real(req)
            path = req.url.split("?", 1)[0]
            if req.method == "GET" and (path.endswith("/items") if item_id is None else path.endswith(f"/items/{item_id}")):
                seen.append(1)
                if len(seen) == n:
                    act()
            return reply
        self.engine = self.make(transport=transport)


class OneYes(Lists):
    def test_every_row_is_sent_once_read_back_and_undone_by_one_code(self):
        self.open()
        code, text = self.offered()
        for name, value in CODES.items():
            self.assertIn(f"{voice.quote(name)}: barcode {voice.quote('none')} -> {voice.quote(value)}", text)
        self.assertEqual(self.writes(), [])
        self.assertEqual(voice.guard(voice.till(text), long_ok=True)[1], [])
        self.assertIn("Rows on the list: 3. Done and read back: 3.", self.said(code))
        self.assertEqual({i["name"]: i.get("code") for i in self.till.items.values()}, {**CODES, "Old tea": "702168472063"})
        self.assertEqual([json.loads(r.body) for r in self.till.seen if r.method != "GET"], [{"code": v} for v in CODES.values()])
        with self.assertRaisesRegex(d.DraftRefused, "not a current till approval code"):   # a code works once
            self.yes(code)
        self.till.items[self.ids["Rye loaf"]]["code"] = "012345678905"   # somebody corrected one since
        back, text = self.engine.undo(code, sender="mike", chat="private")
        self.assertIn("Left alone, changed since: " + voice.quote("Rye loaf"), text)
        self.assertIn("Done and read back: 2.", self.said(back))
        self.assertEqual([self.till.items[self.ids[n]]["code"] for n in CODES], ["", "012345678905", ""])
        with self.assertRaisesRegex(d.DraftRefused, "That was an undo"):
            self.engine.undo(back, sender="mike", chat="private")

    def test_the_code_covers_the_whole_page_and_the_session(self):
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.offered()
        self.open()
        code = self.offered()[0]
        self.assertEqual(self.offered()[0], code)                       # the same page is the same code
        self.assertNotEqual(self.offered("Plum jam", "Rye loaf")[0], code)   # a struck row is another
        with self.assertRaisesRegex(d.DraftRefused, "Only the owner"):
            batch.offer(self.engine, batch.build("A", self.ask("Fig bar"), self.items()), sender="other", chat="private")
        with self.engine.journal.locked() as db:   # a row changed behind the code
            db.execute("UPDATE changes SET draft=replace(draft,'850019701012','850019701029') WHERE code=?", (code,))
        with self.assertRaisesRegex(d.DraftRefused, "not a current till approval code"):
            self.yes(code)
        self.assertEqual(self.writes(), [])
        admission.close_session(self.engine.journal, self.clock)
        self.open()
        with self.assertRaisesRegex(d.DraftRefused, "earlier till session"):
            self.yes(self._other_session_code())

    def _other_session_code(self):
        with self.engine.journal.locked() as db:
            row = db.execute("SELECT code FROM changes WHERE status='draft' ORDER BY rowid DESC LIMIT 1").fetchone()
            db.execute("UPDATE changes SET expires=expires+999999 WHERE code=?", (row[0],))
        return row[0]

    def test_the_daily_cap_counts_rows_and_leaves_an_undo_free(self):
        self.engine = self.make(cfg=replace(self.cfg, daily_write_cap=4))
        self.open()
        self.yes(self.offered()[0])
        self.ids["Date bar"] = "BATCH00005"
        self.till.items["BATCH00005"] = raw(5, "Date bar")
        self.till.items["BATCH00006"] = raw(6, "Oat bar")
        two = [{"id": "BATCH00005", "name": "Date bar", "sku": True}, {"id": "BATCH00006", "name": "Oat bar", "sku": True}]
        with self.assertRaisesRegex(d.DraftRefused, "2 rows, and today I can still make 1 till"):
            batch.offer(self.engine, batch.build("A", two, self.items()), sender="mike", chat="private")
        batch.offer(self.engine, batch.build("A", two[:1], self.items()), sender="mike", chat="private")
        done = next(c for c, r in self.rows().items() if r["status"] == "applied")
        self.assertEqual(self.yes(self.engine.undo(done, sender="mike", chat="private")[0]), "applied")


class SkipAndStop(Lists):
    def test_a_row_that_changed_or_went_is_skipped_and_the_others_go_on(self):
        self.open()
        code = self.offered()[0]
        self.till.items[self.ids["Plum jam"]].update(price=550, modifiedTime=99)
        del self.till.items[self.ids["Rye loaf"]]
        text = self.said(code)
        self.assertEqual(self.outcome(code), (["skipped", "skipped", "done"], None, "applied"))
        self.assertIn("Rows on the list: 3. Done and read back: 1.", text)
        self.assertIn("Skipped, it changed on the till after this list was made: Plum jam.", text)
        self.assertIn("Skipped, it is not on the till any more: Rye loaf.", text)

    def test_a_number_taken_meanwhile_is_skipped(self):
        self.open()
        code = self.offered("Plum jam", "Rye loaf")[0]
        self.till.items[self.ids["Old tea"]]["code"] = "0" + CODES["Plum jam"]   # the same number in its 13-digit form
        self.assertEqual(self.yes(code), "applied")
        self.assertEqual(self.outcome(code)[0], ["skipped", "done"])

    def test_the_first_wrong_read_back_stops_the_list(self):
        self.open()
        code = self.offered()[0]
        self.before_write(2, lambda: setattr(self.till, "mismatch", True))
        text = self.said(code)
        self.assertEqual(self.outcome(code), (["done", "wrong", "waiting"], "wrong", "failed"))
        self.assertEqual(len(self.writes()), 2)
        self.assertIn("Does not show the approved value: Rye loaf.", text)
        self.assertIn("Not sent: Fig bar.", text)

    def test_a_lost_answer_is_settled_by_the_read_back_and_never_sent_again(self):
        self.open()
        code = self.offered("Plum jam", "Rye loaf")[0]
        self.till.lose = True
        self.assertEqual(self.yes(code), "applied")
        self.assertEqual(len(self.writes()), 2)

    def test_no_read_back_leaves_the_row_unclear_and_stops(self):
        self.open()
        code = self.offered()[0]
        real, dead = self.till, []

        def transport(req):
            if dead and req.method == "GET":
                raise OSError("line down")
            if req.method != "GET":
                dead.append(1)
            return real(req)
        self.engine = self.make(transport=transport)
        self.engine_client_never_waits()
        text = self.said(code)
        self.assertEqual(self.outcome(code), (["sent", "waiting", "waiting"], "unclear", "uncertain"))
        self.assertEqual(len(self.writes()), 1)
        self.assertIn("Unclear, please check on the till: Plum jam.", text)

    def engine_client_never_waits(self):
        real = self.engine.factory
        self.engine.factory = lambda token, check=None: self._quick(real(token, check=check))

    @staticmethod
    def _quick(client):
        client._sleep = lambda seconds: None
        return client

    def test_stop_and_fence_end_the_list_before_the_next_write(self):
        for marker in ("STOP", "FENCE"):
            with self.subTest(marker=marker):
                self.setUp()
                self.open()
                code = self.offered()[0]
                self.before_write(1, lambda: admission._put(self.engine.journal, marker))
                self.assertEqual(self.yes(code), "failed")
                self.assertEqual(self.outcome(code), (["done", "waiting", "waiting"], "ended", "failed"))
                self.assertEqual(len(self.writes()), 1)

    def test_a_value_typed_between_the_look_and_the_write_is_kept(self):
        jam = self.ids["Plum jam"]
        sku = [{"id": jam, "name": "Plum jam", "sku": True}, {"id": self.ids["Rye loaf"], "name": "Rye loaf", "sku": True}]
        for field, asked in (("code", self.ask("Plum jam", "Rye loaf")), ("sku", sku)):
            with self.subTest(field=field):
                self.setUp()
                self.open()
                code = batch.offer(self.engine, batch.build("A", asked, self.items()), sender="mike", chat="private")[0]
                self.after_look(jam, 1, lambda: self.till.items[jam].update({field: "MIKES-OWN", "modifiedTime": 99}))   # noqa: B023
                self.assertIn("Skipped, it changed on the till after this list was made: Plum jam.", self.said(code))
                self.assertEqual(self.outcome(code)[0], ["skipped", "done"])
                self.assertEqual(self.till.items[jam][field], "MIKES-OWN")
                self.assertEqual(len(self.writes()), 1)

    def test_a_save_while_the_write_is_on_its_way(self):
        """The last look has passed and the request is out: Clover has no conditional write (CLOVER-AUTO.md, gate 7). Another person's save of this
        item is caught when it touched anything else on it; a value typed into the same empty field alone, in that one round trip, is replaced."""
        jam = self.ids["Plum jam"]
        for field, asked, theirs in (("code", self.ask("Plum jam"), "012345678905"), ("sku", [{"id": jam, "name": "Plum jam", "sku": True}], "MIKES-OWN")):
            for undo in (False, True):
                for save, stop in (({"price": 650}, "edited"), ({field: theirs, "name": "Plum jam 8 oz"}, "edited"), ({field: theirs}, None)):
                    with self.subTest(field=field, undo=undo, save=save):
                        self.setUp()
                        self.open()
                        made = batch.build("A", asked, self.items())
                        code = batch.offer(self.engine, made, sender="mike", chat="private")[0]
                        if undo:
                            self.yes(code)
                            code = self.engine.undo(code, sender="mike", chat="private")[0]
                        self.before_write(1, lambda: self.till.items[jam].update(save, modifiedTime=99))   # noqa: B023
                        text = self.said(code)
                        self.assertEqual(self.outcome(code)[:2], (["done"], stop))
                        self.assertEqual("Somebody changed an item in Clover while I was working" in text, stop == "edited")
                        self.assertEqual(self.till.items[jam][field], "" if undo else made["rows"][0]["after"])

    def test_an_undo_keeps_a_value_typed_between_the_look_and_the_write(self):
        self.open()
        jam, code = self.ids["Plum jam"], self.offered("Plum jam")[0]
        self.yes(code)
        back = self.engine.undo(code, sender="mike", chat="private")[0]
        self.after_look(jam, 1, lambda: self.till.items[jam].update(code="012345678905", modifiedTime=99))
        self.assertIn("Done and read back: 0.", self.said(back))
        self.assertEqual((self.till.items[jam]["code"], len(self.writes())), ("012345678905", 1))

    def test_the_last_look_gone_or_unreadable_sends_nothing(self):
        jam = self.ids["Plum jam"]
        for act, outcome in ((lambda: self.till.items.pop(jam), (["skipped", "done"], None, "applied")),
                             (lambda: self.till.items[jam].update(name=7), (["waiting", "waiting"], "unread", "failed"))):
            with self.subTest(outcome=outcome):
                self.setUp()
                self.open()
                code = self.offered("Plum jam", "Rye loaf")[0]
                self.after_look(jam, 1, act)
                self.yes(code)
                self.assertEqual(self.outcome(code), outcome)

    def test_reads_that_lag_behind_our_own_writes(self):
        """Clover may answer a read from just before a write: a late read-back is read again, and our own earlier rows are not somebody's edit."""
        self.open()
        code = self.offered()[0]
        real, late, old = self.till, {}, {}

        def transport(req):
            item_id = req.url.split("?", 1)[0].rsplit("/items/", 1)[-1]
            if req.method == "POST":
                old.update({k: dict(v) for k, v in real.items.items()})
                late[item_id] = 1
                return real(req)
            if late.get(item_id):   # the first read of an item after its write still shows the old one
                late[item_id] -= 1
                return Response(200, {}, json.dumps(old[item_id]).encode())
            if req.url.split("?", 1)[0].endswith("/items") and old:   # the list is one write behind
                return Response(200, {}, json.dumps({"elements": list(old.values())}).encode())
            return real(req)
        self.engine = self.make(transport=transport)
        self.assertEqual(self.yes(code), "applied")
        self.assertEqual(self.outcome(code), (["done"] * 3, None, "applied"))
        self.assertEqual(len([r for r in real.seen if r.method == "POST"]), 3)

    def test_somebody_editing_in_clover_stops_the_list(self):
        self.open()
        code = self.offered()[0]
        self.before_write(1, lambda: self.till.items["BATCH00004"].update(price=650, modifiedTime=99))
        self.assertIn("Somebody changed an item in Clover while I was working, so I stopped there.", self.said(code))
        self.assertEqual(self.outcome(code), (["done", "waiting", "waiting"], "edited", "failed"))

    def test_a_second_item_with_the_sku_stops_the_list(self):
        self.open()
        rows = [{"id": self.ids[n], "name": n, "sku": True} for n in ("Plum jam", "Rye loaf")]
        made = batch.build("A", rows, self.items())
        code = batch.offer(self.engine, made, sender="mike", chat="private")[0]
        self.before_write(1, lambda: self.till.items["BATCH00004"].update(sku=made["rows"][0]["after"]))
        self.assertIn("Two till items now have the same barcode, SKU or name, so I stopped there.", self.said(code))

    def test_a_second_item_with_the_barcode_stops_the_list(self):
        self.open()
        code = self.offered()[0]
        self.before_write(1, lambda: self.till.items["BATCH00004"].update(code=CODES["Plum jam"]))   # typed in Clover at the same moment
        self.assertIn("Two till items now have the same barcode, SKU or name, so I stopped there.", self.said(code))
        self.assertEqual(self.outcome(code)[0], ["done", "waiting", "waiting"])

    def test_a_crash_mid_list_is_unclear_never_replayed_and_the_done_rows_can_be_undone(self):
        self.open()
        code = self.offered()[0]
        self.before_write(2, lambda: setattr(self.till, "crash", True))
        with self.assertRaises(KeyboardInterrupt):
            self.yes(code)
        self.till.crash = False
        self.assertEqual(self.outcome(code), (["done", "sent", "waiting"], "ended", "intent"))
        self.engine.recover()
        self.assertEqual(self.outcome(code)[2], "uncertain")
        self.assertEqual(len(self.writes()), 2)
        _, text = self.engine.undo(code, sender="mike", chat="private")
        self.assertIn("Undo 1 barcode or SKU change on the till?", text)


class OneAtATime(Lists):
    """Graham's choice of 2026-12-23: a yes for every single change. Without the setting no list of two gets a yes."""

    def one(self):
        return from_settings({k: v for k, v in self.settings.items() if k != "listRows"})

    def test_a_list_of_two_is_refused_and_one_change_goes_through(self):
        self.engine = self.make(cfg=self.one())
        self.open()
        with self.assertRaisesRegex(d.DraftRefused, "Each till change needs its own yes, and this list has 2. Nothing was changed."):
            self.offered("Plum jam", "Rye loaf")
        self.assertEqual(self.rows(), {})
        code = self.offered("Plum jam")[0]
        self.said(code)
        self.assertEqual(self.outcome(code), (["done"], None, "applied"))
        back = self.engine.undo(code, sender="mike", chat="private")[0]
        self.said(back)
        self.assertEqual(self.outcome(back)[0], ["done"])

    def test_a_list_from_before_the_setting_changed_gets_no_yes_but_can_go_back(self):
        self.open()
        done, waiting = self.offered("Plum jam", "Rye loaf")[0], self.offered("Fig bar", "Rye loaf")[0]
        self.said(done)
        wrote = len(self.writes())
        self.engine = self.make(cfg=self.one())
        self.assertIn("Each till change needs its own yes", self.said(waiting))
        self.assertEqual(len(self.writes()), wrote)
        back = self.engine.undo(done, sender="mike", chat="private")[0]
        self.said(back)
        self.assertEqual(self.outcome(back)[0], ["done", "done"])

    def test_two_counts_in_one_message_never_share_a_yes(self):
        """Not when he sends them, and not with a list from before the setting changed. One count goes through."""
        sent, text = Counts.AT, "counts on the till: Plum jam 7; Rye loaf 11"
        self.open()

        def says(text):
            desk = chat.TillDesk(self.state, self.settings, engine=self.engine)
            return voice.plain(desk.answer(desk.first(text, "mike", "private"), sent, sender="mike", chat="private"))
        self.assertIn("Make 2 counts on the till?", says(text))
        old = next(iter(self.rows()))
        self.engine = self.make(cfg=self.one())
        self.assertIn("Each till change needs its own yes", self.said(old))
        self.till.items[self.ids["Old tea"]]["itemStock"] = {"quantity": 1, "modifiedTime": 4_000_000_000_000}   # sold since
        for text in (text, "counts on the till: Plum jam 7; Unknown item 11", "counts on the till:\nPlum jam 7\nOld tea 3", "count on the till: Plum jam 7, Rye loaf 12", "counts on the till: Plum jam 7; Fig bar"):
            with self.subTest(text=text):   # an unknown one, a stale one, one that is right already, one without a number: still two that he sent
                self.assertIn("Each count needs its own yes, so send them one at a time, like: count on the till: Plum jam 7. Nothing was changed.", says(text))
        self.assertEqual((list(self.rows()), self.writes()), ([old], []))
        self.assertIn("  1. Plum jam: count ", says("count on the till: Plum jam 7"))
        self.said(next(c for c in self.rows() if c != old))
        self.assertEqual((len(self.writes()), self.till.items[self.ids["Plum jam"]]["itemStock"]["quantity"]), (1, 7))

    def test_a_window_that_is_open_already_asks_for_the_limit_at_the_yes(self):
        """The sender started with 25 and keeps running. The setting is lowered, or can't be read, between the question and the yes. A higher one waits for the next window."""
        for now, status in ((lambda: 1, "draft"), (lambda: 1 / 0, "draft"), (lambda: 2, "applied"), (lambda: 25, "applied")):
            with self.subTest(status=status):
                self.setUp()
                self.open()
                code = self.offered("Plum jam", "Rye loaf")[0]
                self.engine.rows_now = now
                text = self.said(code)
                self.assertEqual((self.rows()[code]["status"], len(self.writes())), (status, 0 if status == "draft" else 2))
                self.assertEqual("Each till change needs its own yes" in text, status == "draft")
        self.setUp()
        self.engine = self.make(cfg=self.one())
        self.engine.rows_now = lambda: 25
        self.open()
        with self.assertRaisesRegex(d.DraftRefused, "its own yes"):
            self.offered("Fig bar", "Rye loaf")

    def test_a_move_is_one_change(self):
        self.till.groups = [{"id": "FAKECAT00001", "name": "Pantry"}, {"id": "FAKECAT00002", "name": "Cheese"}]
        self.till.items[self.ids["Plum jam"]]["categories"] = {"elements": [self.till.groups[0]]}
        self.engine = self.make(cfg=self.one())
        self.open()
        code = batch.categorize(self.engine, "plum jam", "cheese", sender="mike", chat="private")[0]
        self.said(code)
        self.assertEqual(self.outcome(code)[0], ["done", "done"])

    def test_the_setting(self):
        self.assertEqual((self.one().list_rows, self.cfg.list_rows), (1, 25))
        for bad in (0, 26, True, "5", None):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigProblem, "listRows"):
                from_settings({**self.settings, "listRows": bad})


class NextTillChange(Lists):
    """`next till change`. Believable bugs caught: a change he said no to that keeps coming back; one that comes back after its undo; one stale row
    that blocks the rest; a prepared value written over what the till has now; a stranger who asks."""
    LISTS = [{"kind": "C", "rows": [{"name": "Fig bar", "hidden": True}]}, {"kind": "N", "rows": [{"name": "Plum jam", "to": "Damson jam"}, {"name": "Rye loaf", "to": "Rye bread"}]}]

    def setUp(self):
        super().setUp()
        self.engine = self.make(cfg=from_settings({k: v for k, v in self.settings.items() if k != "listRows"}))
        self.queue([{**p, "rows": [{**r, "id": self.ids[r["name"]]} for r in p["rows"]]} for p in self.LISTS])
        self.open()

    def queue(self, lists):
        (self.state / batch.PREPARED).write_text(json.dumps({"lists": lists}))

    def next(self, sender="mike", private_chat="private"):
        """(code or None, the answer) as the chat gives it."""
        desk = chat.TillDesk(self.state, self.settings, engine=self.engine)
        intent = desk.first("Next till change.", sender, private_chat)
        self.assertEqual(intent, ("till", "next", None, None))
        text = voice.plain(desk.answer(intent, None, sender=sender, chat=private_chat))
        found = re.search(r"yes ([0-9a-f]{8})", text)
        return found and found[1], text

    def test_preview_is_inert_outside_the_owner_window(self):
        desk = chat.TillDesk(self.state, self.settings, engine=self.engine)
        for state in ("stranger", "group", "closed", "expired"):
            with self.subTest(state=state):
                if state == "closed":
                    self.assertEqual(admission.close_session(self.engine.journal, self.clock)["result"], "ok")
                if state == "expired":
                    self.open(minutes=1)
                    self.clock.now += 61
                owner = "other" if state == "stranger" else "mike"
                private = "private;+;other" if state == "group" else "private"
                self.till.seen.clear()
                expected = "Only the owner" if state in ("stranger", "group") else "session is not open"
                self.assertIn(expected, self.next(owner, private)[1])
                counts = desk.first("count on the till: Fig bar 7", owner, private)
                self.assertIn(expected, voice.plain(desk.answer(counts, Counts.AT, sender=owner, chat=private)))
                self.assertEqual(self.till.seen, [])
                self.assertEqual(self.rows(), {})

    def test_preview_uses_only_read_authority(self):
        with (mock.patch("hass.clover.apply.load_token", wraps=credential.load_token) as read,
              mock.patch("hass.clover.apply.load_write_token", side_effect=AssertionError("preview tried the write loader")) as write):
            code, text = self.next()
        self.assertTrue(code, text)
        read.assert_called_once_with(self.engine.config.token_file)
        write.assert_not_called()
        self.assertTrue(self.till.seen)
        self.assertEqual(self.writes(), [])
        session = self.engine._preview_start("mike", "private")
        with self.assertRaisesRegex(SessionEnded, "a till preview cannot send"):
            self.engine._preview_client(session).write("POST", f"/items/{self.ids['Fig bar']}", {"hidden": True})
        self.assertEqual(self.writes(), [])

    def test_sibling_drafts_and_undo_refuse_before_reading_when_closed(self):
        applied, _ = self.next()
        self.said(applied)
        maker = chat.TillDesk(self.state, self.settings, engine=self.engine)
        owner = {"sender": "mike", "chat": "private"}
        single = "change the price of Plum jam to 4.70"
        preview = voice.plain(maker.answer(maker.parse(single), Counts.AT, **owner))
        match = re.search(r"yes ([0-9a-f]{8})", preview)
        if match is None:
            self.fail(preview)
        single_code = match[1]
        self.assertEqual(self.yes(single_code), "applied")
        self.assertEqual(admission.close_session(self.engine.journal, self.clock)["result"], "ok")
        for query in (
            "rename Plum jam to Damson jam on the till", "rename category Pantry to Bread on the till",
            "label Plum jam as Local on the till", "take the label Local off Plum jam on the till",
            "put Plum jam in Pantry on the till", "charge no tax on Plum jam on the till",
            "add the choices Slicing to Plum jam on the till", "take the choices Slicing off Plum jam on the till", single, f"undo {applied}", f"undo {single_code}",
        ):
            with self.subTest(query=query):
                self.till.seen.clear()
                intent = maker.first(query, **owner) or maker.parse(query)
                self.assertIsNotNone(intent)
                text = voice.plain(maker.answer(intent, Counts.AT, **owner))
                self.assertEqual(len(self.till.seen), 0)
                self.assertIn("session is not open", text)

    def test_inflight_preview_does_not_cross_into_the_next_window(self):
        real = self.engine._preview_client

        def change_window(*a, **kw):
            client = real(*a, **kw)
            self.assertEqual(admission.close_session(self.engine.journal, self.clock)["result"], "ok")
            self.clock.now += 1
            self.open()
            return client

        with mock.patch.object(self.engine, "_preview_client", change_window):
            code, answer = self.next()
        self.assertIsNone(code)
        self.assertIn("session changed while I was reading", answer)
        self.assertEqual(self.till.seen, [])
        self.assertEqual(self.rows(), {})
        self.assertTrue(self.next()[0])

    def test_preview_reads_recheck_at_each_request_boundary(self):
        from urllib.parse import urlsplit

        for command, edge in (("next", "close"), ("counts", "stop"), ("next", "categories"),
                              ("next", "page"), ("counts", "page"), ("counts", "retry")):
            with self.subTest(command=command, edge=edge):
                self.setUp()
                case = self
                sent = []
                original = self.engine.factory

                class Transport:
                    def __call__(self, request):
                        return self.send_checked(request, lambda: None)

                    def send_checked(self, request, before):
                        # Simulate the connection being up; no request byte has left yet.
                        if (not sent and edge in ("close", "stop")) or len(sent) == 1:
                            if edge == "close":
                                admission.close_session(case.engine.journal, case.clock)
                            else:
                                admission.assert_stop(case.engine.journal)
                        before()
                        sent.append(urlsplit(request.url).path.rsplit("/", 1)[1])
                        if edge == "retry" and len(sent) == 1:
                            return Response(503)
                        if edge == "page" and len(sent) > 1:
                            return Response(200, {}, b'{"elements":[]}')
                        return case.till(request)

                def factory(token, check=None):
                    client = original(token, check=check)
                    client._transport, client._sleep = Transport(), lambda _: None
                    if edge == "page":
                        client._page_size = 4  # ListTill returns all four on its first item page.
                    return client

                self.engine.factory = factory
                desk = chat.TillDesk(self.state, self.settings, engine=self.engine)
                intent = ("till", "next", None, None) if command == "next" else desk.first("count on the till: Fig bar 7", "mike", "private")
                reply = voice.plain(desk.answer(intent, Counts.AT, sender="mike", chat="private"))
                self.assertEqual(sent, [] if edge in ("close", "stop") else ["items"])
                self.assertIn("session is not open", reply)
                self.assertEqual(self.rows(), {})

    def test_preview_stop_after_native_connect_hands_over_no_request(self):
        conn = mock.Mock()
        conn.connect.side_effect = lambda: admission.assert_stop(self.engine.journal)
        transport = UrllibTransport()
        self.engine = self.make(transport=transport)
        with mock.patch.object(transport, "_connection", return_value=conn):
            code, reply = self.next()
        self.assertIsNone(code)
        self.assertIn("session is not open", reply)
        conn.connect.assert_called_once_with()
        conn.request.assert_not_called()
        conn.close.assert_called_once_with()
        self.assertEqual(self.rows(), {})

    def test_one_after_the_other_in_order(self):
        for name, left in (("Fig bar", "2 more are prepared. For the next one say: next till change."), ("Plum jam", "1 more is prepared."), ("Rye loaf", "This is the last prepared one.")):
            code, text = self.next()
            self.assertIn(f"  1. {name}: ", text)
            self.assertNotIn("  2. ", text)
            self.assertIn(left, text)
            self.said(code)
            self.assertEqual(self.outcome(code)[0], ["done"])
        self.assertEqual(self.next(), (None, "There is no prepared till change left."))
        self.assertEqual(len(self.writes()), 3)

    def test_asking_again_shows_the_same_one(self):
        self.assertEqual(self.next(), self.next())
        self.assertEqual(self.writes(), [])

    def test_a_no_and_an_undo_do_not_come_back(self):
        code, _ = self.next()
        chat.TillDesk(self.state, self.settings, engine=self.engine).answer(("no", code), None, sender="mike", chat="private")
        code, text = self.next()
        self.assertIn("Plum jam", text)
        self.said(code)
        self.said(self.engine.undo(code, sender="mike", chat="private")[0])
        self.assertIn("Rye loaf", self.next()[1])

    def test_an_answer_blocks_a_competing_prepared_code_before_admission(self):
        for decision in ("no", "yes and undo"):
            with self.subTest(decision=decision):
                self.setUp()
                item = self.till.items[self.ids["Fig bar"]]
                before = item["modifiedTime"]
                first, _ = self.next()
                item["modifiedTime"] = before + 2
                competing, _ = self.next()
                self.assertTrue(competing)
                self.assertNotEqual(first, competing)
                if decision == "no":
                    chat.TillDesk(self.state, self.settings, engine=self.engine).answer(("no", first), None, sender="mike", chat="private")
                else:
                    # Model a later read showing the first snapshot again. Apply and undo advance its time to the competing draft's base.
                    item["modifiedTime"] = before
                    self.assertEqual(self.yes(first), "applied")
                    undo, _ = self.engine.undo(first, sender="mike", chat="private")
                    self.assertEqual(self.yes(undo), "applied")
                self.assertFalse(item["hidden"])
                self.assertEqual(item["modifiedTime"], before + 2)
                requests = len(self.till.seen)
                self.assertIn("That prepared change has its answer already", voice.plain(self.said(competing)))
                self.assertEqual(len(self.till.seen), requests)
                self.assertNotIn(competing, self.rows("admissions"))
                self.assertIn("  1. Plum jam: ", self.next()[1])

    def test_a_stale_unsent_preview_does_not_consume_the_prepared_row(self):
        first, _ = self.next()
        self.till.items[self.ids["Fig bar"]]["modifiedTime"] += 1
        current, _ = self.next()
        self.assertTrue(current)
        self.assertNotEqual(first, current)
        self.assertEqual(self.yes(first), "failed")
        self.assertEqual(self.outcome(first)[0], ["skipped"])
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.next()[0], current)
        self.assertEqual(self.yes(current), "applied")
        self.assertEqual(len(self.writes()), 1)

    def test_another_change_of_the_same_item_is_another_change(self):
        """A no to one name says nothing about another name, and what he did himself, or took back, says nothing about a prepared change."""
        plum = {"id": self.ids["Plum jam"], "name": "Plum jam"}
        self.queue([{"kind": "N", "rows": [{**plum, "to": "Damson jam"}]}])
        desk = chat.TillDesk(self.state, self.settings, engine=self.engine)
        desk.answer(("no", self.next()[0]), None, sender="mike", chat="private")
        mine = batch.rename(self.engine, "plum jam", "Sloe jam", sender="mike", chat="private")[0]
        self.said(mine)
        self.said(self.engine.undo(mine, sender="mike", chat="private")[0])
        desk.answer(("no", batch.rename(self.engine, "plum jam", "Quince jam", sender="mike", chat="private")[0]), None, sender="mike", chat="private")
        self.queue([{"kind": "N", "rows": [{**plum, "to": "Damson jam"}, {**plum, "to": "Quince jam"}]}])
        code, text = self.next()
        self.assertIn("Plum jam: name Plum jam -> Quince jam", text)
        self.assertIn("This is the last prepared one.", text)
        self.said(code)
        self.assertEqual(self.outcome(code)[0], ["done"])

    def test_an_answer_while_the_till_is_read_counts(self):
        """Two requests at once. While the second reads the till, he says no, or yes and then undo, to the first; the item changed too, so the second makes another code."""
        for how in ("no", "yes and undo"):
            with self.subTest(how=how):
                self.setUp()
                first, real, once = self.next()[0], self.engine._preview_client, []

                def meanwhile(*a, **kw):
                    if not once:
                        once.append(1)
                        if how == "no":   # noqa: B023
                            chat.TillDesk(self.state, self.settings, engine=self.engine).answer(("no", first), None, sender="mike", chat="private")   # noqa: B023
                        else:
                            self.said(first)   # noqa: B023
                            self.said(self.engine.undo(first, sender="mike", chat="private")[0])   # noqa: B023
                        self.till.items[self.ids["Fig bar"]]["modifiedTime"] += 1000
                    return real(*a, **kw)   # noqa: B023
                with mock.patch.object(self.engine, "_preview_client", meanwhile):
                    text = self.next()[1]
                self.assertIn("  1. Plum jam: ", text)
                self.assertIn("1 more is prepared.", text)

    def test_what_no_longer_fits_is_counted_and_left_out(self):
        self.till.items[self.ids["Fig bar"]]["hidden"] = True   # Mike hid it himself
        self.till.items[self.ids["Plum jam"]]["name"] = "Plum jam 8 oz"
        code, text = self.next()
        self.assertIn("  1. Rye loaf: ", text)
        self.assertIn("2 prepared changes do not fit the till any more, so I leave them out.", text)
        self.said(code)
        self.assertEqual(self.next()[1], "There is no prepared till change left.\n2 prepared changes do not fit the till any more, so I leave them out.")

    def test_nobody_else_and_no_file(self):
        self.assertIn("Only the owner", self.next("other")[1])
        for odd in ("{", "[]", "{}"):
            (self.state / batch.PREPARED).write_text(odd)
            self.assertEqual(self.next()[1], "There is no prepared till change left.")
        (self.state / batch.PREPARED).unlink()
        self.assertEqual(self.next()[1], "There is no prepared till change left.")
        self.assertEqual(self.writes(), [])


class WhatMayBeOnAList(Lists):
    def refused(self, rows, why, kind="A"):
        with self.assertRaises(d.DraftRefused) as got:
            batch.build(kind, rows, self.items())
        self.assertIn(why, voiced(got.exception))

    def test_only_certain_rows(self):
        jam = self.ask("Plum jam")[0]
        self.refused([{**jam, "reads": [jam["code"]]}], "not read twice")
        self.refused([{**jam, "reads": [jam["code"], "850019701029"]}], "not read twice")
        self.refused([{**jam, "code": "850019701013", "reads": ["850019701013"] * 2}], "right check digit")
        self.refused([{**jam, "photo": None}], "photo of that barcode is missing")
        self.refused([{**jam, "name": "Plum butter"}], "no such item")
        self.refused([{**jam, "id": "BATCH00004", "name": "Old tea"}], "already has a barcode")
        self.refused([jam, jam], "already has a barcode")
        self.refused([{**jam, "code": "702168472063", "reads": ["0702168472063"] * 2}], "another till item already has")
        self.refused([{**jam, "price": 1}], "not one barcode or SKU change")
        self.refused([], "1 to 25 rows")
        self.refused([jam] * 26, "1 to 25 rows")
        self.refused([jam], "only fill empty", kind="X")

    def test_skus_on_one_list_never_repeat(self):
        self.till.items["BATCH00005"] = raw(5, "Olive oil from the big green hill 1")
        self.till.items["BATCH00006"] = raw(6, "Olive oil from the big green hill 2")
        rows = [{"id": i, "name": self.till.items[i]["name"], "sku": True, "category": "pantry"} for i in ("BATCH00005", "BATCH00006")]
        self.assertEqual([r["after"][-2:] for r in batch.build("A", rows, self.items())["rows"]], ["01", "02"])
        self.till.items["BATCH00006"]["name"] = self.till.items["BATCH00005"]["name"]
        self.refused([rows[0]], "two till items are called")


class SomebodyElse(Lists):
    """Another person works in Clover during a list (PR 872): what every kind notices, forward and undo, and the one round trip nobody can close."""
    JAM, TEA = "BATCH00001", "BATCH00004"

    def lists(self):
        """Two rows of every kind; the last one is a list that puts Plum jam's name back."""
        jam, rye = ({"id": self.ids[n], "name": n} for n in ("Plum jam", "Rye loaf"))
        return {"A": self.ask("Plum jam", "Rye loaf"), "N": [{**jam, "to": "Damson jam"}, {**rye, "to": "Rye bread"}],
                "C": [{**jam, "hidden": True}, {**rye, "hidden": True}], "G": [{**jam, "category": "Pantry"}, {**rye, "category": "Pantry"}], "B": [{"name": "Mint tea", "price": "4"}, {"name": "Fig jam", "price": "5"}]}

    def ready(self, kind, undo=False):
        self.setUp()
        self.open()
        code = batch.offer(self.engine, batch.build(kind, self.lists()[kind], self.items(), categories=Categories.HAVE), sender="mike", chat="private")[0]
        if undo:
            self.yes(code)
            code = self.engine.undo(code, sender="mike", chat="private")[0]
        return code, len(self.writes())

    def test_a_name_or_number_taken_after_the_list_was_read_is_never_sent(self):
        """After the first read of the whole till, after the row's first look and after its last look at the item: the read right before the write sees it."""
        for kind, undo, theirs in (("A", False, {"code": CODES["Plum jam"]}), ("N", False, {"name": "damson JAM"}), ("N", True, {"name": "Plum jam"}),
                                   ("B", False, {"name": "Mint tea"})):
            for item_id, n in ((None, 1), (self.JAM, 1), (self.JAM, 2)):
                if kind == "B" and item_id:
                    continue   # a new item has no look of its own
                with self.subTest(kind=kind, undo=undo, after=(item_id, n)):
                    code, before = self.ready(kind, undo)
                    self.after_look(item_id, n, lambda: self.till.items[self.TEA].update(theirs, modifiedTime=99))   # noqa: B023
                    text = self.said(code)
                    self.assertEqual(self.outcome(code), (["skipped", "waiting"], "edited", "failed"))
                    self.assertIn("Skipped, a till item has that number or name now", text)
                    self.assertIn("Somebody changed an item in Clover while I was working, so I stopped there.", text)
                    self.assertEqual(len(self.writes()), before)

    def test_an_edit_on_a_row_written_before_stops_the_list(self):
        for kind, undo in (("A", False), ("A", True), ("N", False), ("N", True), ("C", False), ("C", True), ("G", False), ("G", True), ("B", False)):
            for what in ("another field", "our value put back"):
                with self.subTest(kind=kind, undo=undo, what=what):
                    code, before = self.ready(kind, undo)
                    first = "MADE00001" if kind == "B" else self.JAM
                    old = dict(self.till.items.get(first, {"hidden": False}))
                    save = {"price": 650} if what == "another field" else {k: old.get(k, "") for k in ("code", "name", "hidden") if kind != "B" or k == "hidden"}
                    if kind == "G" and what != "another field":
                        save = {"categories": old.get("categories", {"elements": []})}
                    real, posts = self.till, []

                    def transport(req):
                        if req.method == "GET" and posts and not self.writes()[before + 1:] and req.url.split("?", 1)[0].endswith(f"/items/{first}"):   # noqa: B023
                            reply = real(req)                       # noqa: B023 - its read-back was right; then the person saves it
                            real.items[first].update(save, modifiedTime=99)   # noqa: B023
                            return reply
                        if req.method != "GET":
                            posts.append(1)                         # noqa: B023
                        return real(req)                            # noqa: B023
                    self.engine = self.make(transport=transport)
                    text = self.said(code)
                    # the read right after the first row shows it: the second row is never sent
                    self.assertEqual(self.outcome(code), (["done", "waiting"], "edited", "failed"))
                    self.assertIn("Somebody changed an item in Clover while I was working, so I stopped there.", text)
                    self.assertEqual(len(self.writes()), before + 1)
                    self.assertEqual({k: self.till.items[first][k] for k in save}, save)

    def test_an_edit_on_an_earlier_row_during_a_later_one_stops_before_the_next(self):
        """The first row was read back and listed as ours; the save comes while the second is looked at, or is on its way."""
        for during, outcome, sent in (("look", ["done", "waiting", "waiting"], 1), ("write", ["done", "done", "waiting"], 2)):
            with self.subTest(during=during):
                self.setUp()
                self.open()
                code = self.offered()[0]
                save = lambda: self.till.items[self.JAM].update(price=650, modifiedTime=99)   # noqa: E731
                self.after_look(self.ids["Rye loaf"], 1, save) if during == "look" else self.before_write(2, save)
                self.assertIn("Somebody changed an item in Clover while I was working", self.said(code))
                self.assertEqual(self.outcome(code), (outcome, "edited", "failed"))
                self.assertEqual(len(self.writes()), sent)

    def test_a_late_time_or_a_sale_is_no_edit(self):
        def sold():
            self.till.items[self.JAM].update(modifiedTime=99, itemStock={"quantity": 0, "modifiedTime": 8}, available=False)
        for hook in (lambda: self.before_write(1, sold), lambda: self.after_look(self.ids["Rye loaf"], 1, sold)):   # during its own write; after it
            self.setUp()
            self.till.items[self.JAM].update(itemStock={"quantity": 5, "modifiedTime": 7}, autoManage=True, available=True)
            self.open()
            code = self.offered()[0]
            hook()
            self.assertEqual((self.yes(code), self.outcome(code)[0]), ("applied", ["done"] * 3))

    def test_the_one_round_trip_per_kind(self):
        """Accepted limit (CLOVER-AUTO.md, gate 7), pinned: a hide loses nothing; a name saved on the same item is replaced; the same new item is there twice, is
        named, and ours is still hidden. Anything else saved on the item is caught."""
        for kind, undo, theirs, stop, kept in (("C", False, {"hidden": True}, None, True), ("C", True, {"hidden": False}, None, False),
                                               ("N", False, {"name": "Mike's jam"}, None, "Damson jam"), ("N", True, {"name": "Mike's jam"}, None, "Plum jam"),
                                               ("C", False, {"price": 650}, "edited", True), ("N", False, {"price": 650}, "edited", "Damson jam"),
                                               ("N", True, {"hidden": True}, "edited", "Plum jam")):
            with self.subTest(kind=kind, undo=undo, theirs=theirs):
                code, _ = self.ready(kind, undo)
                self.before_write(1, lambda: self.till.items[self.JAM].update(theirs))   # noqa: B023
                self.yes(code)
                self.assertEqual(self.outcome(code)[:2], (["done", "waiting"], stop) if stop else (["done", "done"], None))
                self.assertEqual(self.till.items[self.JAM]["hidden" if kind == "C" else "name"], kept)
        code, _ = self.ready("B")
        self.before_write(1, lambda: self.till.items.update(BATCH00009=raw(9, "mint TEA")))
        text = self.said(code)
        self.assertEqual(self.outcome(code), (["done", "waiting"], "twice", "failed"))
        self.assertIn("Please look at Mint tea on the till: there are two now.", text)
        self.assertEqual([i["hidden"] for i in self.till.items.values() if i["name"].casefold() == "mint tea"], [False, True])

    def test_a_double_that_the_reads_show_late(self):
        """In the moment of our first write somebody gives another item the same name or SKU, or adds the same one. The first `hidden` lists after it
        do not show that yet. Found at any of the later looks it stops the list, and always names the first row, not the last one done."""
        for kind, theirs, name in (("B", raw(9, "mint TEA"), "Mint tea"), ("N", {"name": "damson JAM"}, "Plum jam"), ("A", None, "Plum jam")):
            for hidden, outcome in ((1, ["done", "waiting"]), (2, ["done", "waiting"]), (3, ["done", "waiting"]), (4, ["done", "done"]), (6, ["done", "done"]), (99, None)):
                with self.subTest(kind=kind, hidden=hidden):
                    if kind == "A":
                        self.setUp()
                        self.open()
                        made = batch.build("A", [{"id": self.ids[n], "name": n, "sku": True} for n in ("Plum jam", "Rye loaf")], self.items())
                        code, theirs = batch.offer(self.engine, made, sender="mike", chat="private")[0], {"sku": made["rows"][0]["after"]}
                    else:
                        code, _ = self.ready(kind)
                    real, reads, other = self.till, [], "BATCH00009" if kind == "B" else "BATCH00004"
                    before = dict(real.items.get(other, {}))

                    def transport(req):
                        if req.method == "POST" and not reads:   # noqa: B023
                            real.items.setdefault(other, {}).update(theirs)   # noqa: B023
                            reads.append(0)   # noqa: B023
                        reply = real(req)   # noqa: B023
                        if req.method == "GET" and req.url.split("?", 1)[0].endswith("/items") and reads:   # noqa: B023
                            reads.append(1)   # noqa: B023
                            if sum(reads) <= hidden:   # noqa: B023
                                shown = [i for k, i in real.items.items() if k != other] + ([before] if before else [])   # noqa: B023
                                return Response(200, {}, json.dumps({"elements": shown}).encode())
                        return reply
                    self.engine = self.make(transport=transport)
                    text = self.said(code)
                    self.assertEqual(self.outcome(code), (outcome, "twice", "failed") if outcome else (["done", "done"], None, "applied"))
                    self.assertEqual(f"Please look at {name} on the till: there are two now." in text, bool(outcome))
                    self.assertEqual("I saw no double, but Clover can show one late." in text, not outcome)

    def test_a_double_is_named_also_when_the_same_read_shows_the_next_row_changed(self):
        """The last read before a row is sent shows two things at once: that row was edited or is gone, and a double of the first row. With and without rows after it."""
        for more in (False, True):
            for act in ("edited", "gone"):
                with self.subTest(more=more, act=act):
                    self.setUp()
                    self.open()
                    asked = [{"id": self.ids[n], "name": n, "to": to} for n, to in (("Plum jam", "Damson jam"), ("Rye loaf", "Rye bread"), ("Fig bar", "Fig roll"))[:3 if more else 2]]
                    code = batch.offer(self.engine, batch.build("N", asked, self.items()), sender="mike", chat="private")[0]
                    real, rye = self.till, self.ids["Rye loaf"]
                    looks = []

                    def transport(req):
                        reply = real(req)   # noqa: B023
                        if req.method == "GET" and f"/items/{rye}" in req.url:   # noqa: B023
                            looks.append(1)   # noqa: B023
                            if len(looks) == 2:   # noqa: B023  after the last look at this item alone, before the whole till is read
                                real.items[self.TEA]["name"] = "damson JAM"   # noqa: B023
                                real.items[rye].update(price=777, modifiedTime=99) if act == "edited" else real.items.pop(rye)   # noqa: B023
                        return reply
                    self.engine = self.make(transport=transport)
                    text = self.said(code)
                    self.assertEqual(self.outcome(code), (["done"] + ["waiting"] * (len(asked) - 1), "twice", "failed"))
                    self.assertIn("Please look at Plum jam on the till: there are two now.", text)
                    self.assertNotIn("I saw no double", text)

    def test_an_edit_does_not_end_the_looks_for_a_double(self):
        """Somebody edits something else in the moment of our write too: this very item, or another one. The double shows only at the second or third look."""
        for whose in ("BATCH00001", "BATCH00003"):
            for hidden, outcome in ((1, (["done", "waiting"], "twice", "failed")), (2, (["done", "waiting"], "twice", "failed")), (99, (["done", "waiting"], "edited", "failed"))):
                with self.subTest(whose=whose, hidden=hidden):
                    code, _ = self.ready("N")
                    real, looks, before = self.till, [], dict(self.till.items[self.TEA])

                    def transport(req):
                        if req.method == "POST":
                            real.items[self.TEA]["name"] = "damson JAM"   # noqa: B023
                            real.items[whose].update(price=777)   # noqa: B023
                            real.items[whose]["modifiedTime"] += 1   # noqa: B023
                            looks.append(0)   # noqa: B023
                        reply = real(req)   # noqa: B023
                        if looks and req.method == "GET" and req.url.split("?", 1)[0].endswith("/items"):   # noqa: B023
                            looks.append(1)   # noqa: B023
                            if sum(looks) <= hidden:   # noqa: B023
                                return Response(200, {}, json.dumps({"elements": [before if k == self.TEA else i for k, i in real.items.items()]}).encode())   # noqa: B023
                        return reply
                    self.engine = self.make(transport=transport)
                    text = self.said(code)
                    self.assertEqual((self.outcome(code), sum(looks)), (outcome, min(hidden + 1, 3)))
                    self.assertEqual("Please look at Plum jam on the till: there are two now." in text, hidden != 99)

    def test_the_preview_says_what_can_happen(self):
        for kind, words in (("A", "I could replace what you type without noticing"), ("N", "I could replace a name you save at the same moment without noticing"),
                            ("C", "until I answer: I would stop there"), ("B", "the till has it twice; I look for that for a few seconds, then stop and tell you which"),
                            ("G", "it is in both; I would stop and tell you which")):
            made = batch.build(kind, self.lists()[kind], self.items(), categories=Categories.HAVE)
            text = batch.render(made, "ab12cd34")
            self.assertIn(words, text)
            self.assertEqual(voice.guard(voice.till(text), long_ok=True)[1], [], text)

    def test_the_page_says_the_same_before_a_yes(self):
        """The page can be approved by itself (its own yes line): every note of the chat preview is on it, forward, undo and in a rehearsal."""
        def notes(made):
            return [line for line in batch.render(made, "ab12cd34").splitlines()[1:-1] if not line.startswith("  ")]
        for kind in ("A", "B", "C", "N", "G"):
            for undo in (False, True):
                with self.subTest(kind=kind, undo=undo):
                    self.setUp()
                    self.open()
                    made = batch.build(kind, self.lists()[kind], self.items(), categories=Categories.HAVE)
                    if undo:
                        code = batch.offer(self.engine, made, sender="mike", chat="private")[0]
                        self.yes(code)
                        for item in self.till.items.values():
                            item["hidden"] = item["hidden"] if kind == "C" else False   # a new item shown since is what an undo hides again
                        made = batch.build_undo(batch.result(self.engine, code), self.items())
                    self.assertIn(f"until I answer: {batch.RISK[made['batch']]}.", notes(made)[-1])
                    n = len(made["rows"])
                    for page in (batch.page(made, "ab12cd34"), batch.page(made, outcome=[{"status": "practiced", "why": None}] * n)):
                        for line in notes(made):
                            self.assertIn(html.escape(line), page)
                    self.assertNotIn("until I answer", batch.page(made, "ab12cd34", [{"status": "done", "why": None}] * n))


class HideAndRename(Lists):
    def row(self, name, **ask):
        return {"id": self.ids[name], "name": name, **ask}

    def offer_kind(self, kind, *rows):
        return batch.offer(self.engine, batch.build(kind, list(rows), self.items()), sender="mike", chat="private")

    def test_hide_a_list_and_put_it_back(self):
        self.open()
        code, text = self.offer_kind("C", self.row("Plum jam", hidden=True), self.row("Rye loaf", hidden=True))
        self.assertIn("Make 2 hide changes on the till?", text)
        self.assertIn(f"{voice.quote('Plum jam')}: at the register {voice.quote('showing')} -> {voice.quote('hidden')}", text)
        self.assertEqual(voice.guard(voice.till(text), long_ok=True)[1], [])
        self.assertIn("Done and read back: 2.", self.said(code))
        self.assertEqual([json.loads(r.body) for r in self.till.seen if r.method != "GET"], [{"hidden": True}] * 2)
        self.assertEqual([i["hidden"] for i in self.till.items.values()], [True, True, False, False])
        self.till.items[self.ids["Rye loaf"]]["hidden"] = False   # Mike showed one again himself
        back, text = self.engine.undo(code, sender="mike", chat="private")
        self.assertIn("Left alone, changed since: " + voice.quote("Rye loaf"), text)
        self.assertEqual(self.yes(back), "applied")
        self.assertEqual([i["hidden"] for i in self.till.items.values()], [False] * 4)

    def test_a_missing_or_odd_flag_never_proves_an_item_is_showing(self):
        for flag in (None, "false", 0):
            with self.subTest(flag=flag):
                self.setUp()
                self.open()
                code = self.offer_kind("C", self.row("Plum jam", hidden=True), self.row("Rye loaf", hidden=True))[0]
                self.yes(code)
                back = self.engine.undo(code, sender="mike", chat="private")[0]
                jam = self.ids["Plum jam"]

                def odd(req):
                    reply = self.till(req)
                    if req.method == "GET" and f"/items/{jam}" in req.url and not self.till.items[jam]["hidden"]:   # noqa: B023
                        return Response(200, {}, json.dumps({k: v for k, v in {**self.till.items[jam], "hidden": flag}.items() if v is not None}).encode())   # noqa: B023
                    return reply
                self.engine = self.make(transport=odd)
                self.assertIn("Does not show the approved value: Plum jam.", self.said(back))
                self.assertEqual(self.outcome(back), (["wrong", "waiting"], "wrong", "failed"))

    def test_rename_by_text_and_undo(self):
        self.open()
        desk = chat.TillDesk(self.state, self.settings, engine=self.engine)
        intent = desk.first("Rename plum jam to Plum Jam 8 oz on the till.", "mike", "private")
        self.assertEqual(intent, ("till", "rename", "plum jam", "Plum Jam 8 oz"))
        text = desk.answer(intent, None, sender="mike", chat="private")
        self.assertIn("Plum Jam 8 oz", text)
        code = next(c for c, r in self.rows().items() if r["status"] == "draft")
        self.assertIn("Done and read back: 1.", self.said(code))
        self.assertEqual(self.till.items[self.ids["Plum jam"]], {**raw(1, "Plum Jam 8 oz"), "modifiedTime": self.till.items[self.ids["Plum jam"]]["modifiedTime"]})
        self.assertEqual(self.yes(self.engine.undo(code, sender="mike", chat="private")[0]), "applied")
        self.assertEqual(self.till.items[self.ids["Plum jam"]]["name"], "Plum jam")
        self.assertIn("exactly that name", desk.answer(("till", "rename", "plum", "Jam"), None, sender="mike", chat="private"))
        self.assertIn("Only the owner", desk.answer(intent, None, sender="other", chat="private"))

    def test_a_name_taken_meanwhile_is_skipped(self):
        self.open()
        code = self.offer_kind("N", self.row("Plum jam", to="Damson jam"), self.row("Rye loaf", to="Rye bread"))[0]
        self.till.items[self.ids["Fig bar"]]["name"] = "damson  JAM"
        self.assertIn("Skipped, a till item has that number or name now: Plum jam.", self.said(code))
        self.assertEqual(self.outcome(code)[0], ["skipped", "done"])

    def test_a_name_or_hide_typed_between_the_look_and_the_write_is_kept(self):
        jam = self.ids["Plum jam"]
        for kind, row, theirs in (("N", {"to": "Damson jam"}, {"name": "Mike's jam"}), ("C", {"hidden": True}, {"hidden": True})):
            with self.subTest(kind=kind):
                self.setUp()
                self.open()
                code = self.offer_kind(kind, self.row("Plum jam", **row))[0]
                self.after_look(jam, 1, lambda: self.till.items[jam].update(theirs, modifiedTime=99))   # noqa: B023
                self.yes(code)
                self.assertEqual((self.outcome(code)[0], self.writes()), (["skipped"], []))
                self.assertEqual({k: self.till.items[jam][k] for k in theirs}, theirs)

    def test_a_second_item_with_the_name_stops_the_list(self):
        self.open()
        code = self.offer_kind("N", self.row("Plum jam", to="Damson jam"), self.row("Rye loaf", to="Rye bread"))[0]
        self.before_write(1, lambda: self.till.items[self.ids["Fig bar"]].update(name="Damson jam"))
        self.assertIn("Two till items now have the same barcode, SKU or name, so I stopped there.", self.said(code))

    def test_what_is_refused(self):
        self.till.items[self.ids["Fig bar"]]["hidden"] = True
        for kind, rows, why in (("C", [self.row("Plum jam", hidden=False)], "not one hide change"),   # showing stays its own yes
                                ("C", [self.row("Fig bar", hidden=True)], "already hidden"),
                                ("C", [self.row("Plum jam", hidden=True)] * 2, "on this list twice"),
                                ("C", [self.row("Plum jam", to="Jam")], "not one hide change"),
                                ("N", [self.row("Plum jam", to="Plum jam")], "already has that name"),
                                ("N", [self.row("Plum jam", to=" rye LOAF")], "already called"),
                                ("N", [self.row("Plum jam", to="<b>")], "markup"), ("N", [self.row("Plum jam", to="")], "1 to"),
                                ("N", [self.row("Plum jam", to="Jam", hidden=True)], "not one name change"),
                                ("A", [self.row("Plum jam", hidden=True)], "not one barcode or SKU change")):
            with self.subTest(why=why), self.assertRaises(d.MapError) as got:
                batch.build(kind, rows, self.items())
            self.assertIn(why, voiced(got.exception))


class Categories(Lists):
    HAVE = (("FAKECAT00001", "Pantry"),)

    def pantry(self, *names):
        return batch.build("G", [{"id": self.ids[n], "name": n, "category": "pantry"} for n in names], self.items(), categories=self.HAVE)

    def held(self, name):
        return [c["name"] for c in self.till.items[self.ids[name]].get("categories", {}).get("elements", [])]

    def test_fill_a_list_and_take_only_our_links_away(self):
        self.open()
        code, text = batch.offer(self.engine, self.pantry("Plum jam", "Rye loaf", "Fig bar"), sender="mike", chat="private")
        self.assertIn(f"{voice.quote('Plum jam')}: category {voice.quote('none')} -> {voice.quote('Pantry')}", text)
        self.assertIn("Rows on the list: 3. Done and read back: 3.", self.said(code))
        self.assertEqual([self.held(n) for n in self.ids], [["Pantry"]] * 3 + [[]])
        self.till.items[self.ids["Fig bar"]]["categories"]["elements"].append({"id": "FAKECAT00002", "name": "Snacks"})   # somebody added a second one since
        back, text = self.engine.undo(code, sender="mike", chat="private")
        self.assertIn("Left alone, changed since: " + voice.quote("Fig bar"), text)
        self.assertIn("Done and read back: 2.", self.said(back))
        self.assertEqual([self.held(n) for n in self.ids], [[], [], ["Pantry", "Snacks"], []])
        sent = [(r.url.partition("/FAKEMERCH0001")[2], json.loads(r.body)["elements"]) for r in self.till.seen if r.method != "GET"]
        self.assertEqual(sent, [(path, [{"category": {"id": "FAKECAT00001"}, "item": {"id": self.ids[n]}}]) for path, names in (
            ("/category_items", ("Plum jam", "Rye loaf", "Fig bar")), ("/category_items?delete=true", ("Plum jam", "Rye loaf"))) for n in names])

    def test_by_text(self):
        self.open()
        self.till.items[self.ids["Fig bar"]]["name"] = "Beans in a jar"   # the last "in" is the one that counts
        desk = chat.TillDesk(self.state, self.settings, engine=self.engine)
        intent = desk.first("Put beans in a jar in Pantry on the till.", "mike", "private")
        self.assertEqual(intent, ("till", "category", "beans in a jar", "Pantry"))
        self.assertIn("Pantry", desk.answer(intent, None, sender="mike", chat="private"))
        self.assertIn("Done and read back: 1.", self.said(next(c for c, r in self.rows().items() if r["status"] == "draft")))
        self.assertEqual(self.held("Fig bar"), ["Pantry"])
        self.assertIn("no category with that name", desk.answer(("till", "category", "rye loaf", "Bread"), None, sender="mike", chat="private"))
        self.assertIn("Only the owner", desk.answer(("till", "category", "rye loaf", "Pantry"), None, sender="other", chat="private"))

    def test_a_category_given_meanwhile_is_never_doubled(self):
        self.open()
        snacks = {"categories": {"elements": [{"id": "FAKECAT00002", "name": "Snacks"}]}}
        for look, status, stop in ((0, "skipped", None), (1, "skipped", None), (2, "skipped", None), ("write", "wrong", "wrong")):   # the last: ours is on its way
            with self.subTest(look=look):
                self.setUp()
                self.open()
                jam = self.ids["Plum jam"]
                code = batch.offer(self.engine, self.pantry("Plum jam", "Rye loaf"), sender="mike", chat="private")[0]
                act = lambda: self.till.items[jam].update(snacks, modifiedTime=99)   # noqa: B023, E731
                self.before_write(1, act) if look == "write" else self.after_look(jam, look, act) if look else act()
                self.assertEqual("Does not show the approved value: Plum jam." in self.said(code), look == "write")
                self.assertEqual((self.outcome(code)[0][0], self.outcome(code)[1]), (status, stop))
                self.assertIn("Snacks", self.held("Plum jam"))   # theirs stays in every case

    CHEESE = {"id": "FAKECAT00002", "name": "Cheese"}
    IN_PANTRY = {"id": "FAKECAT00001", "name": "Pantry"}

    def moving(self, undo=False, **jam):
        """The jam is in Pantry and is asked to go to Cheese: (code, preview), or the same of the undo of that move."""
        self.setUp()
        self.open()
        self.till.groups = [self.IN_PANTRY, self.CHEESE]
        self.till.items[self.ids["Plum jam"]].update(categories={"elements": [self.IN_PANTRY]}, **jam)
        code, text = batch.categorize(self.engine, "plum jam", "cheese", sender="mike", chat="private")
        if undo:
            self.said(code)
            code, text = self.engine.undo(code, sender="mike", chat="private")
        self.till.seen.clear()
        return code, text

    def links(self):
        return [(r.url.partition("/FAKEMERCH0001")[2], *(json.loads(r.body)["elements"][0]["category"].values())) for r in self.till.seen if r.method != "GET"]

    def test_a_category_renamed_after_the_question_gets_no_items(self):
        """A list, a move and the undo of a move: the id would still work, but it is not the category the owner said yes to."""
        for how in ("list", "move", "undo"):
            for n in (0, 1, 2, "till"):   # "till": after the last look read the whole till
                for gone in (False, True):
                    with self.subTest(how=how, n=n, gone=gone):
                        if how == "list":
                            self.setUp()
                            self.open()
                            self.till.groups = [self.IN_PANTRY, self.CHEESE]
                            code = batch.offer(self.engine, self.pantry("Plum jam", "Rye loaf"), sender="mike", chat="private")[0]
                        else:
                            code = self.moving(how == "undo")[0]
                        held, to = self.held("Plum jam"), self.CHEESE if how == "move" else self.IN_PANTRY
                        act = lambda: setattr(self.till, "groups", [*(g for g in (self.IN_PANTRY, self.CHEESE) if g != to), *([] if gone else [{**to, "name": "Gifts"}])])   # noqa: B023,E731
                        self.after_look(None, 2, act) if n == "till" else self.after_look(self.ids["Plum jam"], n, act) if n else act()
                        text = self.said(code)
                        self.assertEqual((self.links(), self.outcome(code)[0], self.held("Plum jam")), ([], ["skipped", "skipped"], held))
                        self.assertIn("has another name on the till now, or is gone: Plum jam", text)

    def test_names_that_come_in_pages_prove_nothing(self):
        """A thousand categories need a second read, and the first page can be old by then: renamed in between, or not, nothing goes out. Lists, moves, undos and labels."""
        many = [{"id": f"MANY{n:08d}", "name": f"Shelf {n}"} for n in range(998)]
        for how in ("list", "move", "undo", "label"):
            for count, sent in ((998, False), (997, True)):   # with the two that are there: exactly a full page, and one less
                with self.subTest(how=how, count=count):
                    if how == "label":
                        self.setUp()
                        self.open()
                        self.till.tags = [self.IN_PANTRY, self.CHEESE]
                        self.till.items[self.ids["Plum jam"]]["tags"] = {"elements": []}
                        code = batch.label(self.engine, "plum jam", "cheese", sender="mike", chat="private")[0]
                        self.till.tags = [*self.till.tags, *many[:count]]
                    else:
                        if how == "list":
                            self.setUp()
                            self.open()
                            self.till.groups = [self.IN_PANTRY, self.CHEESE]
                            code = batch.offer(self.engine, self.pantry("Plum jam"), sender="mike", chat="private")[0]
                        else:
                            code = self.moving(how == "undo")[0]
                        self.till.groups = [*self.till.groups, *many[:count]]
                    self.till.seen.clear()
                    self.said(code)
                    self.assertEqual((any(r.method != "GET" for r in self.till.seen), self.outcome(code)[1]), (sent, None if sent else "unread"))

    def test_an_edit_while_the_name_of_the_category_is_read_loses_nothing(self):
        """The name is the last read, so the item has that one small read more before the write. Our link goes in, the edit stays, the list stops and says so."""
        jam = self.till.items[self.ids["Plum jam"]]
        for what, change, status, stop in (("price", {"price": 777}, "done", "edited"), ("category", {"categories": {"elements": [self.CHEESE]}}, "wrong", "wrong")):
            with self.subTest(what=what):
                self.setUp()
                self.open()
                self.till.groups = [self.IN_PANTRY, self.CHEESE]
                jam = self.till.items[self.ids["Plum jam"]]
                code = batch.offer(self.engine, self.pantry("Plum jam", "Rye loaf"), sender="mike", chat="private")[0]
                self.after_look(None, 2, lambda: jam.update(change, modifiedTime=99))   # noqa: B023
                self.said(code)
                self.assertEqual(self.outcome(code)[:2], ([status, "waiting"], stop))
                self.assertIn("Pantry", self.held("Plum jam"))
                self.assertEqual("Cheese" in self.held("Plum jam") if what == "category" else jam["price"] == 777, True)

    def test_a_move_goes_in_first_then_out_and_back(self):
        add, take = "/category_items", "/category_items?delete=true"
        for undo, sent, end, head in ((False, [(add, "FAKECAT00002"), (take, "FAKECAT00001")], ["Cheese"], "Move Plum jam on the till?"),
                                      (True, [(add, "FAKECAT00001"), (take, "FAKECAT00002")], ["Pantry"], "Undo: move Plum jam on the till?")):
            with self.subTest(undo=undo):
                code, text = self.moving(undo)
                plain = voice.plain(text)
                self.assertTrue(plain.startswith(head), plain)
                was, new = ("Cheese", "Pantry") if undo else ("Pantry", "Cheese")
                self.assertIn(f"  1. Plum jam: category {was} -> Cheese, Pantry", plain)
                self.assertIn(f"  2. Plum jam: category Cheese, Pantry -> {new}", plain)
                self.assertIn("if you take it out of the new category in the very second I take it out of the old one, it is in none; one you add stays", plain)
                self.assertIn("Done and read back: 2.", self.said(code))
                self.assertEqual((self.links(), self.held("Plum jam")), (sent, end))
        with self.assertRaisesRegex(d.DraftRefused, "That was an undo"):
            self.engine.undo(code, sender="mike", chat="private")

    def test_a_move_that_stops_in_between_leaves_it_in_both_and_can_go_back(self):
        for undo in (False, True):
            with self.subTest(undo=undo):
                code, _ = self.moving(undo)
                jam = self.ids["Plum jam"]
                self.after_look(jam, 3, lambda: self.till.items[jam].update(price=777, modifiedTime=99))   # an edit right after the first step was read back
                text = self.said(code)
                self.assertEqual(self.outcome(code)[0], ["done", "waiting"])
                self.assertIn("Somebody changed an item in Clover while I was working", text)
                self.assertEqual((sorted(self.held("Plum jam")), len(self.links())), (["Cheese", "Pantry"], 1))
                if not undo:   # the first step alone goes back
                    self.engine = self.make()
                    self.till.seen.clear()
                    back, text = self.engine.undo(code, sender="mike", chat="private")
                    self.assertIn("Done and read back: 1.", self.said(back))
                    self.assertEqual((self.held("Plum jam"), self.links()), (["Pantry"], [("/category_items?delete=true", "FAKECAT00002")]))

    def test_somebody_changes_its_categories_during_a_move(self):
        """Whatever they put in stays, at every moment; the old category is only taken away while the item is exactly as the first step left it."""
        jam, snacks = "BATCH00001", {"id": "FAKECAT00003", "name": "Snacks"}
        add = lambda: self.till.items[jam].update(categories={"elements": [*self.till.items[jam]["categories"]["elements"], snacks]}, modifiedTime=99)   # noqa: E731
        for undo in (False, True):
            for when, act, outcome, writes in (("before", None, ["skipped", "skipped"], 0), ("first look", 1, ["skipped", "skipped"], 0), ("last look", 2, ["skipped", "skipped"], 0),
                                               ("first step on its way", "w1", ["wrong", "waiting"], 1), ("second step on its way", "w2", ["done", "wrong"], 2)):
                with self.subTest(undo=undo, when=when):
                    code, _ = self.moving(undo)
                    if act is None:
                        add()
                    elif isinstance(act, int):
                        self.after_look(jam, act, add)
                    else:
                        self.before_write(int(act[1]), add)
                    self.said(code)
                    self.assertEqual((self.outcome(code)[0], len(self.links())), (outcome, writes))
                    self.assertIn("Snacks", self.held("Plum jam"))

    def test_somebody_takes_it_out_of_the_category_it_goes_to(self):
        """At a look of the second step nothing more is sent and it stays in the old one. In its round trip it ends in none: said before, named after, and one yes puts it back."""
        jam = "BATCH00001"
        for undo in (False, True):
            new, old = ("Pantry", "Cheese") if undo else ("Cheese", "Pantry")
            for when, writes, outcome, held in ((4, 1, ["done", "waiting"], [old]), (5, 1, ["done", "skipped"], [old]), ("w", 2, ["done", "wrong"], [])):
                with self.subTest(undo=undo, when=when):
                    code, text = self.moving(undo)
                    self.assertIn("it is in none", text)

                    def take():
                        left = [c for c in self.till.items[jam]["categories"]["elements"] if c["name"] != new]   # noqa: B023
                        self.till.items[jam].update(categories={"elements": left}, modifiedTime=99)
                    self.before_write(2, take) if when == "w" else self.after_look(jam, when - 1, take)
                    text = self.said(code)
                    self.assertEqual((self.outcome(code)[0], len(self.links()), self.held("Plum jam")), (outcome, writes, held))
                    self.assertEqual("It may be in no category now." in text, when == "w")
                    self.assertEqual(f"put Plum jam in {new} on the till" in voice.plain(text), when == "w")
                    if when == "w":
                        self.engine = self.make()
                        self.said(batch.categorize(self.engine, "plum jam", new, sender="mike", chat="private")[0])
                        self.assertEqual(self.held("Plum jam"), [new])

    def test_a_list_from_before_moves_still_runs_and_goes_back(self):
        """Rows stored by the version before this one have the category and no `ids`."""
        self.open()
        self.till.groups = [self.IN_PANTRY]
        jam = self.ids["Plum jam"]
        self.till.items[jam]["categories"] = {"elements": []}
        made = batch.build("G", [{"id": jam, "name": "Plum jam", "category": "Pantry"}], self.items(), categories=[("FAKECAT00001", "Pantry")])
        for row in made["rows"]:
            del row["ids"]
        code = batch.offer(self.engine, made, sender="mike", chat="private")[0]
        self.assertIn("Done and read back: 1.", self.said(code))
        self.assertEqual(self.held("Plum jam"), ["Pantry"])
        self.assertIn("Done and read back: 1.", self.said(self.engine.undo(code, sender="mike", chat="private")[0]))
        self.assertEqual((self.held("Plum jam"), len(self.links())), ([], 2))

    def test_a_move_that_is_refused(self):
        jam = self.ids["Plum jam"]
        self.open()
        self.till.groups = [self.IN_PANTRY, self.CHEESE]
        for has, to, why in (([self.IN_PANTRY], "Pantry", "already. Nothing to change"), ([self.IN_PANTRY], "Bread", "no category with that name"),
                             ([self.IN_PANTRY, self.CHEESE], "Cheese", "more than one category"), ([{"name": "Pantry"}], "Cheese", "did not say which"),
                             ([{"id": "FAKECAT00009", "name": "cheese"}], "Cheese", "two categories called")):
            with self.subTest(why=why), self.assertRaises(d.DraftRefused) as got:
                self.till.items[jam]["categories"] = {"elements": has}
                batch.categorize(self.engine, "plum jam", to, sender="mike", chat="private")
            self.assertIn(why, voice.plain(str(got.exception)))
        with self.assertRaisesRegex(d.DraftRefused, "With a list I can only"):   # by text only
            batch.build("M", [{"id": jam, "name": "Plum jam", "category": "Cheese"}], self.items(), categories=((self.CHEESE["id"], "Cheese"),))
        code, _ = self.moving()
        self.said(code)
        self.till.items[jam]["categories"] = {"elements": [self.IN_PANTRY]}
        with self.assertRaisesRegex(d.DraftRefused, "its categories were changed since"):
            self.engine.undo(code, sender="mike", chat="private")
        self.assertEqual(len(self.links()), 2)

    PARTIAL = (None, {"elements": None}, {"elements": [{"id": "FAKECAT00002"}]}, {"elements": [{"name": "Snacks"}]}, {"elements": [], "next": "?offset=1"},
               {"elements": [], "count": 1}, {"elements": [{"id": f"FAKECAT{n:05d}", "name": f"C{n}"} for n in range(100)]})

    def test_categories_the_till_did_not_give_in_full_are_not_none(self):
        """Left out or half an answer, at every read of the forward list and of its undo: nothing is sent, or the result is not called done."""
        jam = self.ids["Plum jam"]

        def cut(partial, reads):   # Clover's answers about this item come without whole categories, from its read number `reads` on
            real, seen = self.till, []

            def transport(req):
                reply = real(req)
                if req.method != "GET" or "/items" not in req.url or "/category_items" in req.url:
                    return reply
                body = json.loads(reply.body)
                rows = [i for i in body.get("elements", [body]) if i.get("id") == jam]
                if rows:
                    seen.append(1)
                    if len(seen) >= reads:
                        rows[0].pop("categories") if partial is None else rows[0].update(categories=partial)
                return Response(200, {}, json.dumps(body).encode())
            self.engine = self.make(transport=transport)
        for partial in self.PARTIAL:
            for undo in (False, True):
                # the whole till at the start, the first look, the last look at the item and at the whole till, the read-back
                for reads, status in ((1, "skipped"), (2, "skipped"), (3, "skipped"), (4, "skipped"), (5, "wrong")):
                    with self.subTest(partial=partial, undo=undo, reads=reads):
                        self.setUp()
                        self.open()
                        code = batch.offer(self.engine, self.pantry("Plum jam", "Rye loaf"), sender="mike", chat="private")[0]
                        if undo:
                            self.said(code)
                            code = self.engine.undo(code, sender="mike", chat="private")[0]
                        self.till.seen.clear()
                        cut(partial, reads)
                        self.said(code)
                        self.assertEqual(self.outcome(code)[0][0], status)
                        self.assertEqual(len([r for r in self.till.seen if r.method != "GET" and jam.encode() in r.body]), 0 if status == "skipped" else 1)
            with self.subTest(partial=partial, at="the list and its undo"):
                self.setUp()
                self.open()
                self.till.items[jam]["categories"] = partial
                with self.assertRaisesRegex(d.DraftRefused, "did not say in full|already has a category"):
                    self.pantry("Plum jam")
                self.till.items[jam]["categories"] = {"elements": []}
                code = batch.offer(self.engine, self.pantry("Plum jam"), sender="mike", chat="private")[0]
                self.said(code)
                self.till.items[jam]["categories"] = partial
                with self.assertRaisesRegex(d.DraftRefused, "nothing in that list I can undo|nothing to undo"):
                    self.engine.undo(code, sender="mike", chat="private")

    def test_two_categories_with_one_name_are_two(self):
        twin = {"id": "FAKECAT00009", "name": "Pantry"}
        jam = self.ids["Plum jam"]
        add = lambda: self.till.items[jam].update(categories={"elements": [*self.till.items[jam]["categories"]["elements"], twin]}, modifiedTime=99)   # noqa: E731
        self.open()
        code = batch.offer(self.engine, self.pantry("Plum jam", "Rye loaf"), sender="mike", chat="private")[0]
        self.before_write(1, add)   # somebody puts it in the other "Pantry" while ours is on its way
        self.assertIn("Does not show the approved value: Plum jam.", self.said(code))
        self.assertEqual(self.outcome(code), (["wrong", "waiting"], "wrong", "failed"))
        for when in ("before the undo is asked", "before its last look", "while it is on its way"):
            with self.subTest(when=when):
                self.setUp()
                self.open()
                code = batch.offer(self.engine, self.pantry("Plum jam", "Rye loaf"), sender="mike", chat="private")[0]
                self.said(code)
                if when == "before the undo is asked":
                    add()
                    self.assertIn("Left alone, changed since: " + voice.quote("Plum jam"), self.engine.undo(code, sender="mike", chat="private")[1])
                    continue
                back = self.engine.undo(code, sender="mike", chat="private")[0]
                self.after_look(jam, 1, add) if when == "before its last look" else self.before_write(1, add)
                self.said(back)
                self.assertEqual(self.outcome(back)[0][0], "skipped" if when == "before its last look" else "wrong")
                self.assertIn(twin, self.till.items[jam]["categories"]["elements"])   # theirs stays

    def test_what_is_refused(self):
        self.till.items[self.ids["Rye loaf"]]["categories"] = {"elements": [{"id": "FAKECAT00001", "name": "Pantry"}]}
        jam = {"id": self.ids["Plum jam"], "name": "Plum jam", "category": "Pantry"}
        twice = (*self.HAVE, ("FAKECAT00009", "PANTRY"))
        for rows, have, why in (([{**jam, "id": self.ids["Rye loaf"], "name": "Rye loaf"}], self.HAVE, "already has a category, and I never replace one"),
                                ([jam, jam], self.HAVE, "already has a category|on this list twice"), ([jam], (), "no category"), ([jam], twice, "two categories"),
                                ([{**jam, "category": ["Pantry"]}], self.HAVE, "no category"), ([{**jam, "price": "1"}], self.HAVE, "not one category change")):
            with self.subTest(why=why), self.assertRaisesRegex(d.DraftRefused, why):
                batch.build("G", rows, self.items(), categories=have)


class NewCategories(Lists):
    HAVE = (("FAKECAT00001", "Pantry"),)

    def offered(self, *names):
        return batch.offer(self.engine, batch.build("K", [{"name": n} for n in names], self.items(), categories=self.HAVE), sender="mike", chat="private")

    def names(self):
        return [c["name"] for c in self.till.__dict__.get("groups", [{"name": "Pantry"}])]

    def test_made_empty_once_and_ready_for_a_category_list(self):
        self.open()
        code, text = self.offered("Cheese", "Jam and honey")
        self.assertIn(f"{voice.quote('Cheese')}: new category {voice.quote('not on the till')} -> {voice.quote('empty, no items in it yet')}", text)
        self.assertIn("Make 2 new categories on the till?", text)
        page = batch.page(batch.build("K", [{"name": "Cheese"}], self.items(), categories=self.HAVE), code)
        for said in ("This one has no undo: I never delete a category.", "if you make the same category at the same moment, the till has it twice"):
            self.assertIn(said, text)
            self.assertIn(said, page)
        self.assertEqual(voice.guard(voice.till(text), long_ok=True)[1], [])
        self.assertEqual(self.names(), ["Pantry"])
        self.assertIn("Rows on the list: 2. Done and read back: 2.", self.said(code))
        self.assertEqual(self.names(), ["Pantry", "Cheese", "Jam and honey"])
        self.assertEqual([json.loads(r.body) for r in self.till.seen if r.method != "GET"], [{"name": "Cheese"}, {"name": "Jam and honey"}])
        with self.assertRaisesRegex(d.DraftRefused, "never delete a category"):
            self.engine.undo(code, sender="mike", chat="private")

    def test_made_by_hand_meanwhile_is_skipped(self):
        self.open()
        code = self.offered("Cheese", "Eggs")[0]
        self.till.groups = [{"id": "FAKECAT00001", "name": "Pantry"}, {"id": "FAKECAT00002", "name": "CHEESE"}]
        self.assertIn("Skipped, the till has that category now: Cheese.", self.said(code))
        self.assertEqual(self.names(), ["Pantry", "CHEESE", "Eggs"])

    def test_somebody_else_in_the_categories(self):
        """Made or renamed by a person after the n-th read of the categories, or while our write is on its way (the accepted round trip: two, and named)."""
        cheese, rename = {"id": "FAKECAT00002", "name": "CHEESE"}, "Hard cheese"
        for when, act, outcome, kept in ((1, "make", (["skipped", "waiting"], "edited", "failed"), ["Pantry", "CHEESE"]),
                                         ("write", "make", (["done", "waiting"], "pair", "failed"), ["Pantry", "CHEESE", "Cheese"]),
                                         (3, "rename", (["done", "waiting"], "edited", "failed"), ["Pantry", rename])):   # 3: our own read-back
            with self.subTest(when=when, act=act):
                self.setUp()
                self.open()
                real, reads = self.till, []

                def person():
                    groups = real.__dict__.setdefault("groups", [{"id": "FAKECAT00001", "name": "Pantry"}])   # noqa: B023
                    groups.append(cheese) if act == "make" else groups[-1].update(name=rename)   # noqa: B023

                def transport(req):
                    if req.method == "POST" and when == "write":   # noqa: B023
                        person()   # noqa: B023
                    reply = real(req)   # noqa: B023
                    if req.method == "GET" and req.url.split("?", 1)[0].endswith("/categories"):
                        reads.append(1)   # noqa: B023
                        if len(reads) == when:   # noqa: B023
                            person()   # noqa: B023
                    return reply
                self.engine = self.make(transport=transport)
                code = self.offered("Cheese", "Eggs")[0]
                text = self.said(code)
                self.assertEqual(self.outcome(code), outcome)
                self.assertEqual(self.names(), kept)
                self.assertEqual("The till now has two categories with one name, so I stopped there." in text, when == "write")
                self.assertEqual("Please look at Cheese on the till: there are two now." in text, when == "write")

    def test_a_double_that_the_reads_show_late(self):
        """Somebody makes CHEESE while our Cheese is on its way. Ours shows at once; theirs is missing from the first `hidden` reads after it."""
        cheese = {"id": "FAKECAT00002", "name": "CHEESE"}
        for names, hidden, outcome in ((("Cheese",), 1, (["done"], "pair", "failed")), (("Cheese",), 3, (["done"], "pair", "failed")),
                                       (("Cheese", "Eggs"), 3, (["done", "waiting"], "pair", "failed")),
                                       (("Cheese", "Eggs"), 4, (["done", "waiting"], "pair", "failed")),    # the first look for Eggs
                                       (("Cheese", "Eggs"), 5, (["done", "waiting"], "pair", "failed")),    # the last look before Eggs is sent
                                       (("Cheese", "Eggs"), 6, (["done", "done"], "pair", "failed")),       # after Eggs: the double is still Cheese
                                       (("Cheese",), 99, (["done"], None, "applied"))):                     # no read shows it: said, not claimed
            with self.subTest(names=names, hidden=hidden):
                self.setUp()
                self.open()
                real, reads = self.till, []

                def transport(req):
                    path = req.url.split("?", 1)[0]
                    if req.method == "POST" and path.endswith("/categories") and cheese not in real.__dict__.setdefault("groups", [{"id": "FAKECAT00001", "name": "Pantry"}]):   # noqa: B023
                        real.groups.append(cheese)   # noqa: B023
                    reply = real(req)   # noqa: B023
                    if req.method == "GET" and path.endswith("/categories") and cheese in real.__dict__.get("groups", ()):   # noqa: B023
                        reads.append(1)   # noqa: B023
                        if len(reads) <= hidden:   # noqa: B023
                            return Response(200, {}, json.dumps({"elements": [g for g in real.groups if g != cheese]}).encode())   # noqa: B023
                    return reply
                self.engine = self.make(transport=transport)
                code = self.offered(*names)[0]
                text = self.said(code)
                self.assertEqual(self.outcome(code), outcome)
                self.assertEqual("Please look at Cheese on the till: there are two now." in text, hidden != 99)
                self.assertEqual("I saw no double, but Clover can show one late." in text, hidden == 99)

    def test_another_new_category_does_not_end_the_looks_for_a_double(self):
        """Somebody makes Tea and CHEESE while our Cheese is on its way; Tea shows at once, CHEESE from the third look on."""
        self.open()
        real, reads = self.till, []

        def transport(req):
            if req.method == "POST" and not reads:
                real.groups += [{"id": "FAKECAT00002", "name": "CHEESE"}, {"id": "FAKECAT00003", "name": "Tea"}]
                reads.append(0)
            reply = real(req)
            if req.method == "GET" and req.url.split("?", 1)[0].endswith("/categories") and reads:
                reads.append(1)
                if sum(reads) <= 3:   # the read-back and two looks
                    return Response(200, {}, json.dumps({"elements": [g for g in real.groups if g["name"] != "CHEESE"]}).encode())
            return reply
        self.till.groups = [{"id": "FAKECAT00001", "name": "Pantry"}]
        self.engine = self.make(transport=transport)
        code = self.offered("Cheese", "Eggs")[0]
        self.assertIn("Please look at Cheese on the till: there are two now.", self.said(code))
        self.assertEqual(self.outcome(code), (["done", "waiting"], "pair", "failed"))

    def test_a_double_that_only_one_read_shows(self):
        """Reads can also go back: whichever one shows it, the read-back or a look, stops the list."""
        cheese = {"id": "FAKECAT00002", "name": "CHEESE"}
        for shows in (1, 2, 3, 4):
            with self.subTest(shows=shows):
                self.setUp()
                self.open()
                real, reads = self.till, []

                def transport(req):
                    reply = real(req)   # noqa: B023
                    if req.url.split("?", 1)[0].endswith("/categories") and (reads or req.method == "POST"):   # noqa: B023
                        reads.append(1)   # noqa: B023
                        if len(reads) == shows + 1:   # noqa: B023
                            return Response(200, {}, json.dumps({"elements": [*real.groups, cheese]}).encode())   # noqa: B023
                    return reply
                self.engine = self.make(transport=transport)
                code = self.offered("Cheese")[0]
                self.assertIn("Please look at Cheese on the till: there are two now.", self.said(code))
                self.assertEqual(self.outcome(code), (["done"], "pair", "failed"))

    def test_a_double_that_shows_before_our_own_or_before_the_till_goes_silent(self):
        """Theirs is there, ours is not yet, or the next read fails: it is still a double, and it is named. With an earlier row done as well."""
        for names, fails, rows in ((("Cheese",), False, ["wrong"]), (("Eggs", "Cheese"), False, ["done", "wrong"]), (("Cheese", "Eggs"), False, ["wrong", "waiting"]),
                                   (("Cheese",), True, ["sent"]), (("Eggs", "Cheese"), True, ["done", "sent"])):
            with self.subTest(names=names, fails=fails):
                self.setUp()
                self.open()
                real, reads = self.till, []

                def transport(req):
                    ours = req.method == "POST" and json.loads(req.body) == {"name": "Cheese"}
                    if ours or reads and req.method == "GET":   # noqa: B023
                        reads.append(1)   # noqa: B023
                    if len(reads) > 2 and fails:   # noqa: B023
                        raise OSError("no answer")
                    reply = real(req)   # noqa: B023
                    if not reads or ours:   # noqa: B023
                        return reply
                    shown = [g for g in real.groups if g["name"] != "Cheese"]   # noqa: B023
                    return Response(200, {}, json.dumps({"elements": [*shown, {"id": "FAKECAT00002", "name": "CHEESE"}]}).encode())
                self.engine = self.make(transport=transport)
                code = self.offered(*names)[0]
                text = self.said(code)
                self.assertEqual(self.outcome(code), (rows, "pair", "uncertain" if fails else "failed"))
                self.assertIn("Please look at Cheese on the till: there are two now.", text)
                self.assertNotIn("I saw no double", text)

    def test_a_read_that_lags_is_repeated_and_a_lost_answer_is_unclear(self):
        for lose, lag, want in ((False, 2, (["done"], None, "applied")), (False, 9, (["wrong"], "wrong", "failed")), (True, 0, (["sent"], "unclear", "uncertain"))):
            with self.subTest(lose=lose, lag=lag):
                self.setUp()
                self.open()
                real = self.till

                def transport(req):
                    reply = real(req)   # noqa: B023
                    if req.method == "POST":
                        real.lag = lag   # noqa: B023
                        if lose:   # noqa: B023
                            raise OSError("the answer got lost")
                    return reply
                self.engine = self.make(transport=transport)
                code = self.offered("Cheese")[0]
                self.yes(code)
                self.assertEqual(self.outcome(code), want)
                self.assertEqual(self.names(), ["Pantry", "Cheese"])   # sent once, whatever happened

    def test_what_is_refused(self):
        for rows, why in (([{"name": "pantry"}], "already has the category"), ([{"name": "Eggs"}, {"name": "EGGS"}], "on this list twice"),
                          ([{"name": "Eggs", "price": "1"}], "not one new category"), (["Eggs"], "not one new category")):
            with self.subTest(why=why), self.assertRaisesRegex(d.DraftRefused, why):
                batch.build("K", rows, self.items(), categories=self.HAVE)


class CategoryName(Lists):
    """`rename category X to Y on the till`."""

    def setUp(self):
        super().setUp()
        self.till.groups = [{"id": "FAKECAT00001", "name": "Pantry"}, {"id": "FAKECAT00002", "name": "Snacks"}]

    def names(self):
        return [c["name"] for c in self.till.groups]

    def writes(self):
        return [(r.method, r.url.split("FAKEMERCH0001", 1)[1], json.loads(r.body)) for r in self.till.seen if r.method != "GET"]

    def renaming(self, undo=False):
        """The code of a waiting rename of Snacks to Chips, or of its undo."""
        self.open()
        code = batch.rename_category(self.engine, "snacks", "Chips", sender="mike", chat="private")[0]
        if undo:
            self.said(code)
            code = self.engine.undo(code, sender="mike", chat="private")[0]
        self.till.seen.clear()
        return code

    def at_read(self, n, act):
        """`act` runs right after the n-th read of the categories from now on ("write": while our write is on its way)."""
        real, reads = self.till, []

        def transport(req):
            if req.method == "POST" and n == "write":
                act()
            reply = real(req)
            if req.method == "GET" and req.url.split("?", 1)[0].endswith("/categories"):
                reads.append(1)
                if len(reads) == n:
                    act()
            return reply
        self.engine = self.make(transport=transport)

    def test_by_text_and_back(self):
        self.open()
        desk = chat.TillDesk(self.state, self.settings, engine=self.engine)
        intent = desk.first("Rename category snacks to Chips and nuts on the till.", "mike", "private")
        self.assertEqual(intent, ("till", "category_name", "snacks", "Chips and nuts"))
        text = desk.answer(intent, None, sender="mike", chat="private")
        for said in ("Make 1 category name change on the till?", "Chips and nuts", "I could replace a name you give this category at the same moment without noticing",
                     "if you make one with the new name, the till has it twice"):
            self.assertIn(said, text)
        self.assertEqual(self.writes(), [])
        code = next(c for c, r in self.rows().items() if r["status"] == "draft")
        text = self.said(code)
        for said in ("Done and read back: 1.", "I sent only the new name, so its items stay in it.", f"say undo {code}", "Clover can show one late"):
            self.assertIn(said, text)
        self.assertEqual(self.names(), ["Pantry", "Chips and nuts"])
        back, asked = self.engine.undo(code, sender="mike", chat="private")
        self.assertIn("Undo 1 category name change on the till?", asked)
        self.assertNotIn("say undo", self.said(back))
        self.assertEqual(self.names(), ["Pantry", "Snacks"])
        self.assertEqual(self.writes(), [("POST", "/categories/FAKECAT00002", {"name": "Chips and nuts"}), ("POST", "/categories/FAKECAT00002", {"name": "Snacks"})])
        with self.assertRaisesRegex(d.DraftRefused, "That was an undo"):
            self.engine.undo(back, sender="mike", chat="private")
        self.assertEqual(desk.first("rename plum jam to Category jam on the till", "mike", "private")[1], "rename")   # an item's own rename stays one

    def test_capitals_only(self):
        self.open()
        code = batch.rename_category(self.engine, "Snacks", "SNACKS", sender="mike", chat="private")[0]
        self.said(code)
        self.assertEqual((self.outcome(code), self.names()), ((["done"], None, "applied"), ["Pantry", "SNACKS"]))

    def test_any_other_change_of_a_category_between_the_looks_sends_nothing(self):
        """Not only its name: the order or the deleted mark, of this category or another. A rename, its undo, and a list of new ones."""
        for how in ("rename", "undo", "new"):
            for n in (0, 1):
                for change in ({"sortOrder": 7}, {"deleted": True}):
                    with self.subTest(how=how, n=n, change=change):
                        self.setUp()
                        if how == "new":
                            self.open()
                            code = batch.offer(self.engine, batch.build("K", [{"name": "Tea"}, {"name": "Eggs"}], self.items(), categories=[(c["id"], c["name"]) for c in self.till.groups]),
                                               sender="mike", chat="private")[0]
                            self.till.seen.clear()
                        else:
                            code = self.renaming(how == "undo")
                        self.at_read(1, lambda: self.till.groups[n].update(change))   # noqa: B023
                        self.said(code)
                        self.assertEqual((self.outcome(code), self.writes()), ((["waiting"] * (2 if how == "new" else 1), "edited", "failed"), []))

    def test_somebody_else_at_either_look_sends_nothing(self):
        for undo in (False, True):
            new = "Snacks" if undo else "Chips"
            for read in (1, 2):   # after the first look and before the last one; and after it: that is the accepted round trip
                for what, act, outcome in (
                        ("renamed", lambda: self.till.groups[1].update(name="Nibbles"), (["skipped"], None, "failed")),
                        ("deleted", lambda: self.till.groups.pop(1), (["skipped"], None, "failed")),
                        ("name taken", lambda: self.till.groups.append({"id": "FAKECAT00003", "name": new.upper()}), (["skipped"], None, "failed")),   # noqa: B023
                        ("another one", lambda: self.till.groups.append({"id": "FAKECAT00003", "name": "Tea"}), (["waiting"], "edited", "failed"))):
                    if read == 2 and what == "deleted":
                        continue   # nothing left to rename: the fake has no such answer
                    with self.subTest(undo=undo, read=read, what=what):
                        self.setUp()
                        code = self.renaming(undo)
                        self.at_read(read, act)
                        text = self.said(code)
                        if read == 1:
                            self.assertEqual((self.outcome(code), self.writes()), (outcome, []))
                            self.assertNotIn(f"category {new}", text)
                        else:
                            self.assertEqual(len(self.writes()), 1)
                            self.assertEqual(self.outcome(code)[1], "pair" if what == "name taken" else None)

    def test_a_double_is_named_also_when_it_shows_late(self):
        for hidden in (0, 1, 3):
            with self.subTest(hidden=hidden):
                self.setUp()
                code, real, reads = self.renaming(), self.till, []

                def transport(req):
                    reply = real(req)   # noqa: B023
                    if req.method == "POST":
                        reads.append(1)   # noqa: B023
                    elif reads and req.url.split("?", 1)[0].endswith("/categories"):   # noqa: B023
                        reads.append(1)   # noqa: B023
                        if len(reads) > hidden + 1:   # noqa: B023
                            return Response(200, {}, json.dumps({"elements": [*real.groups, {"id": "FAKECAT00009", "name": "CHIPS"}]}).encode())   # noqa: B023
                    return reply
                self.engine = self.make(transport=transport)
                text = self.said(code)
                self.assertEqual(self.outcome(code), (["done"], "pair", "failed"))
                self.assertIn("Please look at Chips on the till: there are two now.", text)
                self.assertNotIn("I saw no double", text)

    def test_no_proof_is_no_done(self):
        """The answer says yes and the name is not there; the answer is lost and it is; it can't be read back at all."""
        def answer(real, req, how):
            if how == "ignored" and req.method == "POST":
                self.till.seen.append(req)
                return Response(200, {}, b"{}")
            reply = real(req)
            if how == "lost" and req.method == "POST" or how == "silent" and self.writes():
                raise OSError("no answer")
            return reply
        for how, outcome, name in (("ignored", (["wrong"], "wrong", "failed"), "Snacks"), ("lost", (["done"], None, "applied"), "Chips"),
                                   ("silent", (["sent"], "unclear", "uncertain"), "Chips")):
            with self.subTest(how=how):
                self.setUp()
                code, real = self.renaming(), self.till
                self.engine = self.make(transport=lambda req: answer(real, req, how))   # noqa: B023
                self.said(code)
                self.assertEqual((self.outcome(code), len(self.writes()), self.names()[1]), (outcome, 1, name))
                if how != "lost":
                    self.engine = self.make()   # the till answers again
                    with self.assertRaisesRegex(d.DraftRefused, "was not renamed"):
                        self.engine.undo(code, sender="mike", chat="private")

    def test_an_undo_never_replaces_a_newer_name(self):
        code = self.renaming()
        self.said(code)
        self.till.groups[1]["name"] = "Nibbles"
        with self.assertRaisesRegex(d.DraftRefused, "its name was changed since"):
            self.engine.undo(code, sender="mike", chat="private")
        self.till.groups = [{"id": "FAKECAT00002", "name": "Chips"}, {"id": "FAKECAT00003", "name": "snacks"}]
        with self.assertRaisesRegex(d.DraftRefused, "already has a category"):
            self.engine.undo(code, sender="mike", chat="private")

    def test_what_is_refused(self):
        self.open()
        for old, new, why in (("Bread", "Loaves", "no category with that name"), ("Snacks", "pantry", "already has a category"), ("Snacks", "Snacks", "already has that name")):
            with self.subTest(old=old, new=new), self.assertRaisesRegex(d.DraftRefused, why):
                batch.rename_category(self.engine, old, new, sender="mike", chat="private")
        with self.assertRaisesRegex(d.DraftRefused, "Only the owner"):
            batch.rename_category(self.engine, "Snacks", "Chips", sender="other", chat="private")
        with self.assertRaises(d.DraftRefused):
            batch.build("R", [{"name": "Snacks", "to": "Chips"}], self.items(), categories=[("FAKECAT00002", "Snacks")])   # by text only
        with self.assertRaisesRegex(d.DraftRefused, "that setting has to change first"):
            batch._renamed(("FAKECAT00002", "Snacks"), "Chips", [("FAKECAT00002", "Snacks")], {"pantry": "snacks"})
        self.till.groups.append({"id": "FAKECAT00003", "name": "SNACKS"})
        with self.assertRaisesRegex(d.DraftRefused, "two categories"):
            batch.rename_category(self.engine, "Snacks", "Chips", sender="mike", chat="private")
        for path, body in (("/categories/FAKECAT00002", {"name": "Chips", "items": []}), ("/categories/FAKECAT00002", {"name": " "}), ("/categories/a/b", {"name": "Chips"}),
                           ("/categories/FAKECAT00002?x=1", {"name": "Chips"}), ("/categories/FAKECAT00002", {"deleted": True})):
            with self.subTest(path=path, body=body), self.assertRaises(CloverRefused):
                check_write("POST", path, body)


class ItemLabels(Lists):
    """`label X as Y on the till` and `take the label Y off X on the till`."""
    LOCAL, SALE, TEA = {"id": "FAKETAG00001", "name": "Local"}, {"id": "FAKETAG00002", "name": "Sale"}, {"id": "FAKETAG00003", "name": "Tea"}

    def setUp(self):
        super().setUp()
        self.till.tags = [self.LOCAL, self.SALE, self.TEA]
        for item in self.till.items.values():
            item["tags"] = {"elements": []}
        self.jam = self.till.items[self.ids["Plum jam"]]
        self.jam["tags"] = {"elements": [self.SALE]}

    def on(self):
        return sorted(t["name"] for t in self.jam["tags"]["elements"])

    def writes(self):
        return [(r.url.split("FAKEMERCH0001", 1)[1], json.loads(r.body)) for r in self.till.seen if r.method != "GET"]

    def waiting(self, way):
        """The code of a waiting change: Local goes "on", or "off" again, or the undo of either."""
        self.open()
        if way in ("off", "undo off"):
            self.jam["tags"] = {"elements": [self.SALE, self.LOCAL]}
        code = (batch.unlabel if way in ("off", "undo off") else batch.label)(self.engine, "plum jam", "local", sender="mike", chat="private")[0]
        if way.startswith("undo"):
            self.said(code)
            code = self.engine.undo(code, sender="mike", chat="private")[0]
        self.till.seen.clear()
        return code

    def test_a_label_renamed_after_the_question_is_not_put_on(self):
        for way in ("on", "undo off"):
            for n in (0, 1, 2, "till"):   # before the yes; after the item was read in the first look; in the last one; and after the whole till was read there
                for gone in (False, True):
                    with self.subTest(way=way, n=n, gone=gone):
                        self.setUp()
                        code = self.waiting(way)
                        act = lambda: setattr(self.till, "tags", [self.SALE, self.TEA, *([] if gone else [{**self.LOCAL, "name": "Kitchen printer"}])])   # noqa: B023,E731
                        self.after_look(None, 2, act) if n == "till" else self.after_look(self.jam["id"], n, act) if n else act()
                        text = self.said(code)
                        self.assertEqual((self.writes(), self.outcome(code)[0], self.on()), ([], ["skipped"], ["Sale"]))
                        self.assertIn("has another name on the till now, or is gone: Plum jam.", text)

    def test_on_and_off_by_text_and_back(self):
        self.open()
        desk = chat.TillDesk(self.state, self.settings, engine=self.engine)
        link = {"elements": [{"tag": {"id": "FAKETAG00001"}, "item": {"id": self.jam["id"]}}]}
        for sentence, intent, after, path in (
                ("Label plum jam as Local on the till.", ("till", "label", "plum jam", "Local"), ["Local", "Sale"], "/tag_items"),
                ("take the label local off Plum jam on the till", ("till", "unlabel", "plum jam", "local"), ["Sale"], "/tag_items?delete=true")):
            with self.subTest(sentence=sentence):
                self.till.seen.clear()
                self.assertEqual(desk.first(sentence, "mike", "private"), intent)
                before, drafts = self.on(), {c for c, r in self.rows().items() if r["status"] == "draft"}
                text = desk.answer(intent, None, sender="mike", chat="private")
                for said in ("Make 1 label change on the till?", "A label can belong to a printer in Clover. Then its items print there, and only there.", "yours stay too"):
                    self.assertIn(said, text)
                self.assertEqual(self.writes(), [])
                code = next(c for c, r in self.rows().items() if r["status"] == "draft" and c not in drafts)
                self.assertIn(f"say undo {code}", self.said(code))
                self.assertEqual((self.on(), self.writes()), (after, [(path, link)]))
                self.said(self.engine.undo(code, sender="mike", chat="private")[0])
                self.assertEqual(self.on(), before)
                self.jam["tags"] = {"elements": [self.SALE, self.LOCAL]}   # for the second sentence

    def test_somebody_else_at_either_look(self):
        """Another label, or the same change by hand: nothing goes out. After the last look it stays as that person left it, and the list stops."""
        for way in ("on", "off", "undo on", "undo off"):
            for look in (1, 2, 3):   # reads of the whole till: before anything, the last look, and right after it
                with self.subTest(way=way, look=look):
                    self.setUp()
                    code = self.waiting(way)
                    before = self.on()

                    def tea():
                        self.jam["tags"] = {"elements": [*self.jam["tags"]["elements"], self.TEA]}   # noqa: B023
                        self.jam["modifiedTime"] += 1
                    if look == 3:
                        self.before_write(1, tea)
                    else:
                        self.after_look(None if look == 1 else self.jam["id"], 1, tea)
                    text = self.said(code)
                    if look < 3:
                        self.assertEqual((self.outcome(code), self.writes(), self.on()), ((["skipped"], None, "failed"), [], sorted([*before, "Tea"])))
                    else:
                        self.assertEqual((self.outcome(code), len(self.writes())), ((["wrong"], "wrong", "failed"), 1))
                        self.assertIn("Tea", self.on())
                        self.assertIn("Does not show the approved value: Plum jam.", text)

    def test_labels_the_till_did_not_give_in_full_are_not_none(self):
        for odd in ("left out", None, {}, {"elements": None}, {"elements": [{"id": "FAKETAG00002"}]}, {"elements": [{"name": "Sale"}]},
                    {"elements": [self.SALE], "next": "?offset=1"}, {"elements": [self.SALE], "count": 2}, {"elements": [{"id": f"FAKETAG{n:05d}", "name": f"L{n}"} for n in range(100)]}):
            with self.subTest(odd=odd):
                self.setUp()
                self.open()
                self.jam["tags"] = odd
                if odd == "left out":
                    del self.jam["tags"]
                for ask in (batch.label, batch.unlabel):
                    with self.assertRaisesRegex(d.DraftRefused, "did not say in full"):
                        ask(self.engine, "plum jam", "Local", sender="mike", chat="private")
                for reads in (2, 3, 4, 5):   # this answer only from the n-th read of the item or the till on: three in the two looks, then the read-back
                    self.setUp()
                    code, real, seen = self.waiting("on"), self.till, []

                    def transport(req):
                        reply = real(req)   # noqa: B023
                        if req.method != "GET" or "/items" not in req.url:
                            return reply
                        seen.append(1)   # noqa: B023
                        body = json.loads(reply.body)
                        for item in body.get("elements", [body]) if len(seen) >= reads else ():   # noqa: B023
                            if item["id"] == self.jam["id"]:
                                item.pop("tags")
                                item.update({} if odd == "left out" else {"tags": odd})   # noqa: B023
                        return Response(200, {}, json.dumps(body).encode())
                    self.engine = self.make(transport=transport)
                    self.said(code)
                    self.assertEqual((len(self.writes()), self.outcome(code)[0]), (1, ["wrong"]) if reads == 5 else (0, ["skipped"]))

    def test_what_is_refused(self):
        self.open()
        for ask, item, name, why in ((batch.label, "plum jam", "Sale", "already has the label"), (batch.unlabel, "plum jam", "Local", "does not have the label"),
                                     (batch.label, "plum jam", "Organic", "no label with that name")):
            with self.subTest(name=name), self.assertRaisesRegex(d.DraftRefused, why):
                ask(self.engine, item, name, sender="mike", chat="private")
        with self.assertRaisesRegex(d.DraftRefused, "Only the owner"):
            batch.label(self.engine, "plum jam", "Local", sender="other", chat="private")
        with self.assertRaises(d.DraftRefused):
            batch.build("L", [{"id": self.jam["id"], "name": "Plum jam", "label": "Local"}], self.items())   # by text only
        self.till.tags = [self.LOCAL, {"id": "FAKETAG00009", "name": "LOCAL"}]
        with self.assertRaisesRegex(d.DraftRefused, "two labels"):
            batch.label(self.engine, "plum jam", "Local", sender="mike", chat="private")
        self.till.tags = [self.LOCAL]   # the one it has is not in the list of labels
        with self.assertRaisesRegex(d.DraftRefused, "can't tell the labels"):
            batch.label(self.engine, "plum jam", "Local", sender="mike", chat="private")
        tag, item = {"id": "FAKETAG00001"}, {"id": self.jam["id"]}
        for path, body in (("/tag_items", {"elements": [{"item": item}]}), ("/tag_items", {"elements": [{"tag": tag}]}), ("/tag_items?delete=true", {"elements": [{"tag": tag}]}),
                           ("/tag_items", {"elements": []}), ("/tag_items", {"elements": [{"tag": tag, "item": item}] * 2}), ("/tag_items", {"elements": [{"tag": {**tag, "name": "x"}, "item": item}]}),
                           ("/tag_items?delete=true&x=1", {"elements": [{"tag": tag, "item": item}]}), ("/tags", {"name": "New"}), ("/tags/FAKETAG00001", {"name": "New"})):
            with self.subTest(path=path, body=body), self.assertRaises(CloverRefused):
                check_write("POST", path, body)


class ItemTax(Lists):
    """`charge tax on X on the till` and `charge no tax on X on the till`."""
    USUAL, OWN = {"id": "FAKETAX00001", "name": "Sales tax", "isDefault": True}, {"id": "FAKETAX00002", "name": "Bag fee", "isDefault": False}

    def setUp(self):
        super().setUp()
        self.jam = self.till.items[self.ids["Plum jam"]]
        for item in self.till.items.values():
            item.update(defaultTaxRates=True, taxRates={"elements": []})

    def writes(self):
        return [(r.url.split("FAKEMERCH0001", 1)[1], json.loads(r.body)) for r in self.till.seen if r.method != "GET"]

    def at_tax_read(self, n, act):
        """`act` runs right after the n-th read of the item's tax from now on."""
        real, reads = self.till, []

        def transport(req):
            reply = real(req)
            if "expand=taxRates" in req.url:
                reads.append(1)
                if len(reads) == n:
                    act()
            return reply
        self.engine = self.make(transport=transport)

    def test_rates_that_can_be_cut_off_prove_nothing(self):
        usual = {"id": "FAKETAX00001", "name": "Sales tax", "isDefault": True}
        for rates in ({"elements": [], "next": "?offset=1"}, {"elements": [usual], "count": 2}, {"elements": [usual] * 100}):
            for on in (True, False):
                with self.subTest(rates=len(rates["elements"]), on=on):
                    self.assertIsNone(batch._taxed({"defaultTaxRates": on, "taxRates": rates}))
        self.assertEqual([batch._taxed({"defaultTaxRates": on, "taxRates": {"elements": [], "href": "x"}}) for on in (True, False)], [True, False])

    def test_off_and_on_by_text_and_back(self):
        for listed in ([], [self.USUAL]):   # Clover may list the usual rate on the item, or not
            for sentence, none, after in (("Charge no tax on plum jam on the till.", "no ", False), ("charge the usual tax on Plum jam on the till", None, True),
                                          ("charge no sales tax on plum jam on the till", "no ", False)):
                with self.subTest(sentence=sentence, listed=listed):
                    self.setUp()
                    self.open()
                    self.jam.update(defaultTaxRates=not after, taxRates={"elements": [] if after else listed})
                    if not after and listed:
                        self.before_write(1, lambda: self.jam.update(taxRates={"elements": []}))   # the till drops it together with the setting
                    desk = chat.TillDesk(self.state, self.settings, engine=self.engine)
                    drafts = {c for c, r in self.rows().items() if r["status"] == "draft"}
                    intent = desk.first(sentence, "mike", "private")
                    self.assertEqual(intent, ("till", "tax", "plum jam", none))
                    text = desk.answer(intent, None, sender="mike", chat="private")
                    for said in ("Make 1 tax change on the till?", "This changes what customers pay at the register", "a question for your bookkeeper",
                                 "if you give it a tax rate of its own at the same moment, yours stays too"):
                        self.assertIn(said, text)
                    self.assertEqual(self.writes(), [])
                    code = next(c for c, r in self.rows().items() if r["status"] == "draft" and c not in drafts)
                    self.assertIn(f"say undo {code}", self.said(code))
                    self.assertEqual((self.jam["defaultTaxRates"], self.writes()), (after, [(f"/items/{self.jam['id']}", {"defaultTaxRates": after})]))
                    back, asked = self.engine.undo(code, sender="mike", chat="private")
                    self.assertIn("Undo 1 tax change on the till?", asked)
                    self.said(back)
                    self.assertEqual(self.jam["defaultTaxRates"], not after)
        self.assertIsNone(desk.first("charge my phone on the till", "mike", "private"))

    def test_only_a_full_answer_proves_a_tax(self):
        """A rate of its own, a part of the answer or an odd value: no draft, nothing sent at either look, and no "done" at the read-back."""
        gone = object()
        for n, odd in enumerate(({"taxRates": {"elements": [self.OWN]}}, {"taxRates": gone}, {"taxRates": None}, {"taxRates": {}}, {"defaultTaxRates": gone}, {"defaultTaxRates": "true"},
                    {"defaultTaxRates": None}, {"taxRates": {"elements": [{"id": "FAKETAX00001", "isDefault": "true"}]}}, {"defaultTaxRates": False, "taxRates": {"elements": [self.USUAL]}})):
            def answer(raw):
                return {k: v for k, v in {**raw, **odd}.items() if v is not gone}   # noqa: B023
            with self.subTest(odd=str(odd)):
                self.assertIsNone(batch._taxed(answer({"defaultTaxRates": True, "taxRates": {"elements": []}})))
                for undo in (False, True) if n < 2 else (False,):   # an undo goes the same way
                    for read in (0, 1, 2, 3):   # 0: when it is asked; the two looks; the read-back
                        self.setUp()
                        self.open()
                        code = batch.tax(self.engine, "plum jam", "no ", sender="mike", chat="private")[0] if read or undo else None
                        if undo:
                            self.said(code)
                            code = self.engine.undo(code, sender="mike", chat="private")[0] if read else code
                        self.till.seen.clear()
                        real, reads = self.till, []

                        def transport(req):
                            reply = real(req)   # noqa: B023
                            if "expand=taxRates" not in req.url:
                                return reply
                            reads.append(1)   # noqa: B023
                            return Response(200, {}, json.dumps(answer(json.loads(reply.body))).encode()) if len(reads) >= read else reply   # noqa: B023
                        self.engine = self.make(transport=transport)
                        if not read:
                            with self.assertRaisesRegex(d.DraftRefused, "tax rate of its own, or the till did not say in full"):
                                self.engine.undo(code, sender="mike", chat="private") if undo else batch.tax(self.engine, "plum jam", "no ", sender="mike", chat="private")
                            self.assertEqual(self.writes(), [])
                            continue
                        self.said(code)
                        self.assertEqual((len(self.writes()), self.outcome(code)[0]), (1, ["wrong"]) if read == 3 else (0, ["skipped"]))

    def test_the_tax_read_shows_an_edit_of_the_item(self):
        """Edited, renamed or answered with another item, seen only by the tax read of a look: nothing is sent. At the read-back another item is no proof."""
        for change in ({"modifiedTime": 99, "price": 777}, {"name": "Damson jam"}, {"id": "BATCH00002"}):
            for read in (1, 2, 3):
                if read == 3 and "id" not in change:
                    continue
                with self.subTest(change=change, read=read):
                    self.setUp()
                    self.open()
                    code = batch.tax(self.engine, "plum jam", "no ", sender="mike", chat="private")[0]
                    self.till.seen.clear()
                    real, reads = self.till, []

                    def transport(req):
                        reply = real(req)   # noqa: B023
                        if "expand=taxRates" not in req.url:
                            return reply
                        reads.append(1)   # noqa: B023
                        return Response(200, {}, json.dumps({**json.loads(reply.body), **change}).encode()) if len(reads) >= read else reply   # noqa: B023
                    self.engine = self.make(transport=transport)
                    self.said(code)
                    self.assertEqual((len(self.writes()), self.outcome(code)[0]), (1, ["wrong"]) if read == 3 else (0, ["skipped"]))

    def test_somebody_else_changes_it(self):
        def own():
            self.jam["taxRates"] = {"elements": [self.OWN]}

        def flip():
            self.jam["defaultTaxRates"] = False
        for act in (own, flip):
            for read, writes, outcome in ((1, 0, (["skipped"], None, "failed")), (2, 1, (["wrong"], "wrong", "failed") if act is own else (["done"], None, "applied"))):
                with self.subTest(act=act.__name__, read=read):   # 2: after the last look, the accepted round trip
                    self.setUp()
                    self.open()
                    code = batch.tax(self.engine, "plum jam", "no ", sender="mike", chat="private")[0]
                    self.till.seen.clear()
                    self.at_tax_read(read, act)
                    self.said(code)
                    self.assertEqual((self.outcome(code), len(self.writes())), (outcome, writes))

    def test_the_preview_and_its_undo_only_read_and_only_in_the_window(self):
        owner = {"sender": "mike", "chat": "private"}
        self.open()
        asks = [lambda: batch.tax(self.engine, "plum jam", "no ", **owner)]
        for _ in range(2):   # the change, then its undo
            with mock.patch("hass.clover.apply.load_write_token", side_effect=AssertionError("preview tried the write loader")):
                code = asks[-1]()[0]
            self.said(code)
            asks.append(lambda code=code: self.engine.undo(code, **owner))
        self.assertEqual(len(self.writes()), 2)
        self.assertEqual(admission.close_session(self.engine.journal, self.clock)["result"], "ok")
        self.till.seen.clear()
        for ask in asks[:2]:
            with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
                ask()
        self.assertEqual(self.till.seen, [])

    def test_what_is_refused(self):
        self.open()
        with self.assertRaisesRegex(d.DraftRefused, "already has your till's usual tax"):
            batch.tax(self.engine, "plum jam", None, sender="mike", chat="private")
        with self.assertRaisesRegex(d.DraftRefused, "Only the owner"):
            batch.tax(self.engine, "plum jam", "no ", sender="other", chat="private")
        with self.assertRaises(d.DraftRefused):
            batch.build("T", [{"id": self.jam["id"], "name": "Plum jam", "taxed": False}], self.items())   # by text only
        code = batch.tax(self.engine, "plum jam", "no ", sender="mike", chat="private")[0]
        self.said(code)
        self.jam["defaultTaxRates"] = True   # put back by hand
        with self.assertRaisesRegex(d.DraftRefused, "Nothing to change"):
            self.engine.undo(code, sender="mike", chat="private")
        for path, body in (("/items/A1", {"defaultTaxRates": "false"}), ("/items/A1", {"defaultTaxRates": None}), ("/items/A1", {"defaultTaxRates": False, "price": 100}),
                           ("/items", {"defaultTaxRates": False}), ("/items", {"name": "Jam", "price": 100, "defaultTaxRates": False}), ("/items/A1", {"isRevenue": False}),
                           ("/items/A1", {"taxRates": []}), ("/tax_rate_items", {"elements": []}), ("/tax_rates", {"name": "x"})):
            with self.subTest(path=path, body=body), self.assertRaises(CloverRefused):
                check_write("POST", path, body)


class ItemChoices(Lists):
    """`add the choices Y to X on the till` and `take the choices Y off X on the till`."""
    OWNER = {"sender": "mike", "chat": "private"}

    def setUp(self):
        super().setUp()
        self.slicing = {"id": "FAKESET00001", "name": "Slicing", "minRequired": 1, "maxAllowed": 1, "modifiers": {"elements": [
            {"id": "FAKEMOD00001", "name": "Whole", "price": 0}, {"id": "FAKEMOD00002", "name": "Sliced", "price": 50}]}}
        self.wrap = {"id": "FAKESET00002", "name": "Gift wrap", "modifiers": {"elements": [{"id": "FAKEMOD00003", "name": "Paper", "price": 200}]}}
        self.till.sets = [self.slicing, self.wrap]
        for item in self.till.items.values():
            item["modifierGroups"] = {"elements": []}
        self.loaf = self.till.items[self.ids["Rye loaf"]]
        self.put("FAKESET00002")

    def put(self, *ids):
        self.loaf["modifierGroups"] = {"elements": [{"id": i, "name": next(g["name"] for g in self.till.sets if g["id"] == i)} for i in ids]}

    def on(self):
        return sorted(g["name"] for g in self.loaf["modifierGroups"]["elements"])

    def writes(self):
        return [(r.url.split("FAKEMERCH0001", 1)[1], json.loads(r.body)) for r in self.till.seen if r.method != "GET"]

    def waiting(self, way):
        """The code of a waiting change: Slicing goes "on", or "off" again, or the undo of either."""
        self.open()
        if way.endswith("off"):
            self.put("FAKESET00002", "FAKESET00001")
        code = (batch.unchoices if way.endswith("off") else batch.choices)(self.engine, "rye loaf", "slicing", **self.OWNER)[0]
        if way.startswith("undo"):
            self.said(code)
            code = self.engine.undo(code, **self.OWNER)[0]
        self.till.seen.clear()
        return code

    def at_read(self, part, n, act):
        """`act` runs right after the n-th read whose address has `part` in it."""
        real, reads = self.till, []

        def transport(req):
            reply = real(req)
            if req.method == "GET" and part in req.url:
                reads.append(1)
                if len(reads) == n:
                    act()
            return reply
        self.engine = self.make(transport=transport)

    def test_on_and_off_by_text_and_back(self):
        self.open()
        desk = chat.TillDesk(self.state, self.settings, engine=self.engine)
        link = {"elements": [{"modifierGroup": {"id": "FAKESET00001"}, "item": {"id": self.loaf["id"]}}]}
        for sentence, intent, after, path, says in (
                ("Add the choices slicing to rye loaf on the till.", ("till", "choices", "rye loaf", "slicing"), ["Gift wrap", "Slicing"], "/item_modifier_groups",
                 ("Slicing offers: Whole free, Sliced +$0.50. The cashier has to pick at least 1 and at most 1.", "A price in it is added to what the customer pays.",
                  "choices Gift wrap -> Gift wrap, Slicing")),
                ("take the choices Slicing off Rye loaf on the till", ("till", "unchoices", "rye loaf", "Slicing"), ["Gift wrap"], "/item_modifier_groups?delete=true",
                 ("stops offering Slicing with this item. The set itself stays in Clover.",))):
            with self.subTest(sentence=sentence):
                self.till.seen.clear()
                self.assertEqual(desk.first(sentence, "mike", "private"), intent)
                before, drafts = self.on(), {c for c, r in self.rows().items() if r["status"] == "draft"}
                text = desk.answer(intent, None, **self.OWNER)
                for said in ("Make 1 change of choices on the till?", "I would stop and tell you", *says):
                    self.assertIn(said, voice.plain(text))
                self.assertEqual(self.writes(), [])
                code = next(c for c, r in self.rows().items() if r["status"] == "draft" and c not in drafts)
                self.assertIn(f"say undo {code}", self.said(code))
                self.assertEqual((self.on(), self.writes()), (after, [(path, link)]))
                self.said(self.engine.undo(code, **self.OWNER)[0])
                self.assertEqual(self.on(), before)
                self.put("FAKESET00002", "FAKESET00001")   # for the second sentence

    def changes(self):
        """What somebody can do to the set in Clover."""
        def renamed():
            self.slicing["name"] = "Kitchen"

        def dearer():
            self.slicing["modifiers"]["elements"][1]["price"] = 5000

        def one_more():
            self.slicing["modifiers"]["elements"].append({"id": "FAKEMOD00009", "name": "Buttered", "price": 100})

        def off():
            self.slicing["modifiers"]["elements"][0]["available"] = False

        def rule():
            self.slicing["minRequired"] = 0

        def asks():
            self.slicing["showByDefault"] = False

        def cut():
            self.slicing["modifiers"]["next"] = "?offset=1"

        def gone():
            self.till.sets.remove(self.slicing)
        return renamed, dearer, one_more, off, rule, asks, cut, gone

    def test_only_the_set_the_owner_saw_goes_on(self):
        """Its name, a price, a new or missing choice, the rule for the cashier, or the whole set gone: seen up to the last read before the write."""
        for way in ("on", "undo off"):
            for k in range(len(self.changes())):
                for n in (0, 1, "last"):   # before the yes; after the first look; after the item's own last read
                    with self.subTest(way=way, k=k, n=n):
                        self.setUp()
                        act = self.changes()[k]
                        code = self.waiting(way)
                        self.at_read("/modifier_groups", 1, act) if n == 1 else self.at_read("expand=modifierGroups", 2, act) if n else act()
                        text = self.said(code)
                        self.assertEqual((self.writes(), self.outcome(code)[0], self.on()), ([], ["skipped"], ["Gift wrap"]))
                        self.assertIn("has another name on the till now, or offers something else, or is gone: Rye loaf.", text)

    def test_the_set_changes_in_the_open_round_trip(self):
        """After the last look nothing can stop it, so the read-back has to see it: never "done", and the owner reads how to take it off."""
        for way in ("on", "undo off"):
            for k in range(len(self.changes()) - 1):   # a set that is gone can't be linked
                self.setUp()
                act = self.changes()[k]
                with self.subTest(way=way, act=act.__name__):
                    code = self.waiting(way)
                    self.before_write(1, act)
                    text = self.said(code)
                    self.assertEqual((len(self.writes()), self.outcome(code)), (1, (["wrong"], "wrong", "failed")))
                    self.assertIn("Does not show the approved value: Rye loaf.", text)
                    self.assertIn("take the choices Slicing off Rye loaf on the till", text)
        self.setUp()
        code = self.waiting("off")   # to take a set off, what it offers does not matter
        self.before_write(1, self.changes()[1])
        self.said(code)
        self.assertEqual(self.outcome(code), (["done"], None, "applied"))

    def test_somebody_else_changes_the_item(self):
        """Another set on it, seen at either look: nothing goes out. In the one round trip after them it stays, and the read-back stops."""
        self.tea = {"id": "FAKESET00003", "name": "Tea", "modifiers": {"elements": [{"id": "FAKEMOD00004", "name": "Green", "price": 0}]}}
        for way in ("on", "off", "undo on", "undo off"):
            for read in (0, 1, 2):
                with self.subTest(way=way, read=read):
                    self.setUp()
                    self.till.sets.append(self.tea)
                    code = self.waiting(way)

                    def add():   # Clover may not move the item's own time for a link
                        self.loaf["modifierGroups"]["elements"].append({"id": "FAKESET00003", "name": "Tea"})
                    self.at_read("expand=modifierGroups", read, add) if read else add()
                    self.said(code)
                    self.assertEqual((self.outcome(code), len(self.writes())), ((["wrong"], "wrong", "failed"), 1) if read == 2 else ((["skipped"], None, "failed"), 0))
                    self.assertIn("Tea", self.on())

    def test_only_a_full_answer_proves_the_choices(self):
        gone = object()
        for odd in (gone, None, {}, {"elements": None}, {"elements": [{"name": "Slicing"}]}, {"elements": [], "next": "?offset=1"}, {"elements": [{"id": f"FAKESET{n:05d}"} for n in range(100)]}):
            for read in (0, 1, 2, 3):   # 0: when it is asked; the two looks; the read-back
                with self.subTest(odd=str(odd)[:40], read=read):
                    self.setUp()
                    code = self.waiting("on") if read else self.open()
                    real, reads = self.till, []

                    def transport(req):
                        reply = real(req)   # noqa: B023
                        if "expand=modifierGroups" not in req.url:
                            return reply
                        reads.append(1)   # noqa: B023
                        body = {**json.loads(reply.body), "modifierGroups": odd}   # noqa: B023
                        if odd is gone:   # noqa: B023
                            del body["modifierGroups"]
                        return Response(200, {}, json.dumps(body).encode()) if len(reads) >= read else reply   # noqa: B023
                    self.engine = self.make(transport=transport)
                    if not read:
                        with self.assertRaisesRegex(d.DraftRefused, "did not say in full which choices"):
                            batch.choices(self.engine, "rye loaf", "Slicing", **self.OWNER)
                        continue
                    self.said(code)
                    self.assertEqual((len(self.writes()), self.outcome(code)[0]), (1, ["wrong"]) if read == 3 else (0, ["skipped"]))

    def test_the_read_of_the_choices_is_of_this_very_item(self):
        for change in ({"id": "BATCH00001"}, {"name": "Seed loaf"}, {"modifiedTime": 99}):
            for read in (1, 2, 3):
                if read == 3 and "id" not in change:
                    continue
                with self.subTest(change=change, read=read):
                    self.setUp()
                    code, real, reads = self.waiting("on"), self.till, []

                    def transport(req):
                        reply = real(req)   # noqa: B023
                        if "expand=modifierGroups" not in req.url:
                            return reply
                        reads.append(1)   # noqa: B023
                        return Response(200, {}, json.dumps({**json.loads(reply.body), **change}).encode()) if len(reads) >= read else reply   # noqa: B023
                    self.engine = self.make(transport=transport)
                    self.said(code)
                    self.assertEqual((len(self.writes()), self.outcome(code)[0]), (1, ["wrong"]) if read == 3 else (0, ["skipped"]))

    def test_what_is_refused(self):
        self.open()
        for ask, name, why in ((batch.choices, "Gift wrap", "already has the choices"), (batch.unchoices, "Slicing", "does not have the choices"), (batch.choices, "Engraving", "no set of choices")):
            with self.subTest(name=name), self.assertRaisesRegex(d.DraftRefused, why):
                ask(self.engine, "rye loaf", name, **self.OWNER)
        with self.assertRaisesRegex(d.DraftRefused, "Only the owner"):
            batch.choices(self.engine, "rye loaf", "Slicing", sender="other", chat="private")
        with self.assertRaises(d.DraftRefused):
            batch.build("O", [{"id": self.loaf["id"], "name": "Rye loaf", "choices": "Slicing"}], self.items())   # by text only
        for odd in ({"modifiers": {"elements": []}}, {"modifiers": None}, {"minRequired": "1"}, {"modifiers": {"elements": [{"name": "Sliced"}]}},
                    {"modifiers": {"elements": [{"name": "Sliced", "price": -50}]}}, {"modifiers": {"elements": [{"name": " ", "price": 50}]}}):
            with self.subTest(odd=odd), self.assertRaisesRegex(d.DraftRefused, "is empty, or the till did not say in full"):
                self.till.sets = [{**self.slicing, **odd}, self.wrap]
                batch.choices(self.engine, "rye loaf", "Slicing", **self.OWNER)
        self.till.sets = [self.slicing, self.wrap, {**self.slicing, "id": "FAKESET00009"}]
        with self.assertRaisesRegex(d.DraftRefused, "two sets"):
            batch.choices(self.engine, "rye loaf", "Slicing", **self.OWNER)
        self.till.sets = [self.slicing]   # the one it has is not in the till's list
        with self.assertRaisesRegex(d.DraftRefused, "did not say in full"):
            batch.choices(self.engine, "rye loaf", "Slicing", **self.OWNER)
        self.assertEqual(self.writes(), [])
        group, item = {"id": "FAKESET00001"}, {"id": self.loaf["id"]}
        link = {"modifierGroup": group, "item": item}
        for path, body in (("/item_modifier_groups", {"elements": [{"item": item}]}), ("/item_modifier_groups?delete=true", {"elements": [{"modifierGroup": group}]}),
                           ("/item_modifier_groups", {"elements": []}), ("/item_modifier_groups", {"elements": [link] * 2}), ("/item_modifier_groups", {"elements": [{"tag": group, "item": item}]}),
                           ("/tag_items", {"elements": [link]}), ("/item_modifier_groups?delete=true&x=1", {"elements": [link]}), ("/modifier_groups", {"name": "New"}),
                           ("/modifier_groups/FAKESET00001", {"name": "New"}), ("/modifier_groups/FAKESET00001/modifiers", {"name": "New", "price": 1})):
            with self.subTest(path=path, body=body), self.assertRaises(CloverRefused):
                check_write("POST", path, body)

    def test_an_undo_only_of_what_is_still_ours(self):
        for act in (lambda: self.put("FAKESET00002"), lambda: self.put("FAKESET00001"), lambda: self.loaf.update(name="Seed loaf"), lambda: self.till.sets.remove(self.slicing)):
            self.setUp()
            code = self.waiting("on")
            self.said(code)
            act()
            with self.assertRaisesRegex(d.DraftRefused, "were changed since"):
                self.engine.undo(code, **self.OWNER)
        self.setUp()
        code = self.waiting("undo on")
        self.said(code)
        with self.assertRaisesRegex(d.DraftRefused, "That was an undo"):
            self.engine.undo(code, **self.OWNER)


class NewItems(Lists):
    FIG = {"name": "Fig jam 8 oz", "price": "12.50", "category": "pantry", "code": "850019701012", "reads": ["850019701012"] * 2, "photo": PHOTO}
    TEA = {"name": "Mint tea", "price": "4"}

    def offer_new(self, *rows):
        return batch.offer(self.engine, batch.build("B", list(rows), self.items()), sender="mike", chat="private")

    def made(self):
        return [i for k, i in self.till.items.items() if k.startswith(("MADE", "NEWITEM"))]

    def test_added_hidden_with_the_typed_price_and_the_barcode_follows(self):
        self.open()
        code, text = self.offer_new(self.FIG, self.TEA)
        self.assertIn("Make 2 new items on the till?", text)
        self.assertIn("hidden, $12.50 each, SKU ", text)
        self.assertIn("Please check every price.", text)
        self.assertEqual(voice.guard(voice.till(text), long_ok=True)[1], [])
        said = self.said(code)
        self.assertIn("Done and read back: 2.", said)
        self.assertIn("They are hidden at the register.", said)
        self.assertEqual([(i["name"], i["price"], i["priceType"], i["hidden"], "code" in i) for i in self.made()],
                         [("Fig jam 8 oz", 1250, "FIXED", True, False), ("Mint tea", 400, "FIXED", True, False)])
        self.assertEqual(self.writes(), [("POST", "/items")] * 2)
        rows = batch.barcodes(batch.result(self.engine, code), [self.FIG, self.TEA])
        self.assertEqual([(r["id"], r["code"]) for r in rows], [("MADE00001", "850019701012")])
        self.yes(batch.offer(self.engine, batch.build("A", rows, self.items()), sender="mike", chat="private")[0])
        self.assertEqual(self.till.items["MADE00001"]["code"], "850019701012")

    def test_a_price_per_pound(self):
        self.open()
        rows = [{"name": n, "price": p} for n, p in (("Lobster mushrooms", "49.99 per lb"), ("Horseradish", "$14.99/lb"), ("Honeydew", "5.00 each"))]
        code, text = self.offer_new(*rows)
        for said in ("hidden, $49.99 per lb, SKU", "hidden, $14.99 per lb, SKU", "hidden, $5.00 each, SKU"):
            self.assertIn(said, text)
        self.assertEqual(self.yes(code), "applied")
        self.assertEqual([(i["price"], i["priceType"], i.get("unitName")) for i in self.made()], [(4999, "PER_UNIT", "lb"), (1499, "PER_UNIT", "lb"), (500, "FIXED", None)])

    def test_undo_only_hides_what_was_shown_since(self):
        self.open()
        code = self.offer_new(self.FIG, self.TEA)[0]
        self.yes(code)
        with self.assertRaisesRegex(d.DraftRefused, "hidden already"):
            self.engine.undo(code, sender="mike", chat="private")
        self.till.items["MADE00002"]["hidden"] = False
        back, text = self.engine.undo(code, sender="mike", chat="private")
        self.assertIn("Undo 1 hide change on the till?", text)
        self.assertEqual(self.yes(back), "applied")
        self.assertEqual([i["hidden"] for i in self.made()], [True, True])

    def test_what_is_refused(self):
        self.till.items[self.ids["Rye loaf"]]["hidden"] = True
        for rows, why in (([{"name": "Fig jam"}], "has no price yet"), ([{"name": "Fig jam", "price": ""}], "has no price yet"),
                          ([{"name": "Fig jam", "price": 12.5}], "could not read that as a price"), ([{"name": "Fig jam", "price": "0"}], "more than $0.00"),
                          ([{"name": "Fig jam", "price": "1250.00"}], "too high"), ([{"name": "rye  LOAF", "price": "5"}], "already on the till"),
                          ([self.TEA, self.TEA], "twice on this list"), ([{**self.TEA, "id": "BATCH00001"}], "not one new item"),
                          ([{**self.FIG, "reads": ["850019701012"]}], "not read twice"), ([{**self.FIG, "photo": None}], "photo of that barcode is missing"),
                          ([{**self.FIG, "code": "702168472063", "reads": ["702168472063"] * 2}], "another till item already has"),
                          ([self.FIG, {**self.FIG, "name": "Fig jam 16 oz"}], "another till item already has"), ([{**self.TEA, "category": "toys"}], "that category")):
            with self.subTest(why=why), self.assertRaises(d.MapError) as got:
                batch.build("B", rows, self.items())
            self.assertIn(why, voiced(got.exception))

    def test_added_by_hand_meanwhile_is_skipped(self):
        self.open()
        code = self.offer_new(self.FIG, self.TEA)[0]
        self.till.items["BATCH00009"] = raw(9, "Fig jam", code="850019701012")   # Mike added it himself, under another name
        self.assertIn("Skipped, a till item has that number or name now: Fig jam 8 oz.", self.said(code))
        self.assertEqual((self.outcome(code)[0], len(self.writes())), (["skipped", "done"], 1))

    def test_a_lost_answer_or_a_known_id_is_unclear_and_never_sent_again(self):
        def lost(req):
            reply = self.till(req)
            if req.method == "POST":
                raise OSError("answer lost")
            return reply

        def old_id(req):
            reply = self.till(req)
            return Response(200, {}, json.dumps({"id": "BATCH00001"}).encode()) if req.method == "POST" else reply
        for transport in (lost, old_id):
            with self.subTest(transport=transport.__name__):
                self.setUp()
                self.open()
                self.engine = self.make(transport=transport)
                code = self.offer_new(self.FIG, self.TEA)[0]
                self.assertIn("Unclear, please check on the till: Fig jam 8 oz.", self.said(code))
                self.assertEqual(self.outcome(code), (["sent", "waiting"], "unclear", "uncertain"))
                self.assertEqual(len(self.writes()), 1)
                with self.assertRaisesRegex(d.DraftRefused, "already on the till"):   # the same list again can't make a second one
                    batch.build("B", [self.FIG], self.items())

    def test_a_wrong_read_back_stops_the_list(self):
        self.open()
        code = self.offer_new(self.FIG, self.TEA)[0]
        real = self.till

        def shown(req):
            reply = real(req)
            for i in self.made():
                i["hidden"] = False   # the till did not keep it hidden
            return reply
        self.engine = self.make(transport=shown)
        self.said(code)
        self.assertEqual(self.outcome(code), (["wrong", "waiting"], "wrong", "failed"))


class Counts(Lists):
    """Kind D. Believable bugs caught: an old shelf count written over a sale; a list that stops because the shop sells; a first count "undone" to 0."""
    AT = "2026-12-01T10:00:00-08:00"
    SEEN = 1_000   # the till's last sale of each item, long before AT

    def setUp(self):
        super().setUp()
        for name, quantity in (("Plum jam", -3), ("Rye loaf", 12)):
            self.till.items[self.ids[name]]["itemStock"] = {"quantity": quantity, "modifiedTime": self.SEEN}
        self.till.items[self.ids["Fig bar"]].update(priceType="PER_UNIT", unitName="lb")   # never counted

    def counts(self, **counts):
        asked = [{"id": self.ids[n], "name": n, "count": c, "counted": self.AT} for n, c in (counts or {"Plum jam": 7, "Rye loaf": 11, "Fig bar": "2.5"}).items()]
        return batch.offer(self.engine, batch.build("D", asked, self.items()), sender="mike", chat="private")

    def stock(self, name):
        return self.till.items[self.ids[name]].get("itemStock", {}).get("quantity")

    def sells(self, name, by=1):
        kept = self.till.items[self.ids[name]]["itemStock"]
        self.till.items[self.ids[name]]["itemStock"] = {"quantity": kept["quantity"] - by, "modifiedTime": kept["modifiedTime"] + 5}

    def test_counts_go_in_and_back(self):
        self.open()
        code, text = self.counts()
        for line in ("Make 3 counts on the till?", "  1. Plum jam: count -3 -> 7", "  2. Rye loaf: count 12 -> 11", "  3. Fig bar: count not counted -> 2.5",
                     "Only the counts on the till change, not the website.", "in the very second I write it, that is missing from the count."):
            self.assertIn(line, voice.plain(text))
        self.assertIn("Done and read back: 3.", self.said(code))
        self.assertEqual([(r.url.partition("/FAKEMERCH0001")[2], json.loads(r.body)) for r in self.till.seen if r.method != "GET"],
                         [(f"/item_stocks/{self.ids[n]}", {"quantity": q}) for n, q in (("Plum jam", 7), ("Rye loaf", 11), ("Fig bar", 2.5))])
        self.sells("Rye loaf")
        back, text = self.engine.undo(code, sender="mike", chat="private")
        for name in ("Rye loaf", "Fig bar"):
            self.assertIn(f"Left alone, sold or counted since, or it had no count before: {name}", voice.plain(text))
        self.assertIn("Done and read back: 1.", self.said(back))
        self.assertEqual([self.stock(n) for n in ("Plum jam", "Rye loaf", "Fig bar")], [-3, 10, 2.5])

    def test_undo_leaves_a_later_count_alone_also_at_our_number(self):
        """We wrote 7; one was sold and a person counted 7 again. That 7 is his: after our read-back, or already before it. And when Clover's
        answer to our write was lost or doesn't say when it saved it or how many, nothing proves the 7 on the till is ours."""
        def again():
            self.sells("Plum jam")
            self.sells("Plum jam", by=-1)
        for what in ("later", "before the read-back", "no time", "no number", "another item", "no item", "no item id", "lost"):
            with self.subTest(what=what):
                self.setUp()
                self.open()
                code = self.counts(**{"Plum jam": 7, "Rye loaf": 11})[0]
                real, wrote = self.till, []

                def transport(req):
                    reply = real(req)   # noqa: B023
                    if req.method == "GET" or wrote:   # noqa: B023
                        return reply
                    wrote.append(1)   # noqa: B023
                    said = json.loads(reply.body)
                    if what == "before the read-back":   # noqa: B023
                        again()
                    elif what == "lost":   # noqa: B023
                        raise OSError("lost")
                    elif what != "later":   # noqa: B023
                        said.update(item={"another item": {"id": self.ids["Rye loaf"]}, "no item id": {}}[what]) if what in ("another item", "no item id") else said.pop(   # noqa: B023
                            {"no time": "modifiedTime", "no number": "quantity", "no item": "item"}[what])   # noqa: B023
                    return Response(200, {}, json.dumps(said).encode())
                self.engine = self.make(transport=transport)
                self.said(code)
                self.assertEqual((self.outcome(code)[0], self.stock("Plum jam")), (["done", "done"], 7))
                if what == "later":
                    again()
                back, text = self.engine.undo(code, sender="mike", chat="private")
                self.assertIn("Left alone, sold or counted since, or it had no count before: Plum jam", voice.plain(text))
                self.said(back)
                self.assertEqual((self.stock("Plum jam"), self.stock("Rye loaf")), (7, 12))

    def test_no_undo_is_offered_that_can_not_be(self):
        self.open()
        text = self.said(self.counts(**{"Fig bar": "2.5"})[0])   # never counted before
        self.assertIn("I can't undo this: the till had no count before, or did not say when it saved mine.", text)
        self.assertNotIn("say undo", text)

    def test_a_moment_just_ahead_is_no_moment(self):
        """Counted, then one sold, and the count says half a minute from now: it would look newer than the sale."""
        now = time.time()
        self.till.items[self.ids["Rye loaf"]]["itemStock"]["modifiedTime"] = int(now * 1000) - 1000
        with self.assertRaisesRegex(d.DraftRefused, "when was"):
            batch.build("D", [{"id": self.ids["Rye loaf"], "name": "Rye loaf", "count": 7, "counted": datetime.fromtimestamp(now + 30, timezone.utc).isoformat()}], self.items())

    def test_what_is_no_count(self):
        row = {"id": self.ids["Rye loaf"], "name": "Rye loaf", "count": 7, "counted": self.AT}
        for change, why in (({"counted": None}, "when was"), ({"counted": "2026-12-01T10:00:00"}, "when was"), ({"counted": "2999-01-01T00:00:00+00:00"}, "when was"),
                            ({"counted": "1970-01-01T00:00:00.900+00:00"}, "sold, or counted again, after that shelf count"), ({"count": 12}, "already shows 12"),
                            ({"count": 1.5}, "whole items"), ({"count": -1}, "less than 0"), ({"count": "1e2"}, "could not read"), ({"count": 5000}, "too high"),
                            ({"count": True}, "could not read"), ({"price": "1"}, "is not one count"), ({"name": "Plum jam"}, "no such item")):
            with self.subTest(change=change), self.assertRaisesRegex(d.DraftRefused, why):
                batch.build("D", [{**row, **change}], self.items(), max_stock=1000)
        with self.assertRaisesRegex(d.DraftRefused, "on this list twice"):
            batch.build("D", [row, {**row, "count": 8}], self.items())
        del row["counted"]
        with self.assertRaisesRegex(d.DraftRefused, "when was"):
            batch.build("D", [row], self.items())
        del self.till.items[self.ids["Rye loaf"]]["itemStock"]["modifiedTime"]   # the till doesn't say when it sold one last
        with self.assertRaisesRegex(d.DraftRefused, "count it once more"):
            batch.build("D", [{**row, "counted": self.AT}], self.items())

    def test_a_sale_while_a_list_of_counts_runs(self):
        """Up to the last look a sale skips that row, is named, and the rest goes on. In the one round trip after it the sale is missing (the limit the
        preview names). After the write the count reads one less than approved: that stops the list. Forward and undo."""
        jam = self.ids["Plum jam"]
        for undo in (False, True):
            old, new = (7, -3) if undo else (-3, 7)
            for when, outcome, stop, left in (("before the yes", ["skipped", "done"], None, old - 1), (1, ["skipped", "done"], None, old - 1), (2, ["skipped", "done"], None, old - 1),
                                              ("write", ["done", "done"], None, new), ("read back", ["wrong", "waiting"], "wrong", new - 1)):
                with self.subTest(undo=undo, when=when):
                    self.setUp()
                    self.open()
                    code = self.counts(**{"Plum jam": 7, "Rye loaf": 11})[0]
                    if undo:
                        self.yes(code)
                        code, text = self.engine.undo(code, sender="mike", chat="private")
                        self.assertIn("that is missing from the count", text)
                    sold = lambda: self.sells("Plum jam")   # noqa: E731
                    if when == "before the yes":
                        sold()
                    elif when == "write":
                        self.before_write(1, sold)
                    elif when == "read back":
                        self.sold_after_the_write(sold)
                    else:
                        self.after_look(jam, when, sold)   # 2: between the last look at the item and the last read of the whole till
                    text = self.said(code)
                    self.assertEqual(self.outcome(code)[:2], (outcome, stop))
                    self.assertEqual(self.stock("Plum jam"), left)
                    self.assertEqual("Skipped, sold or counted again since, so please count it once more: Plum jam." in text, outcome[0] == "skipped")

    def sold_after_the_write(self, act):
        real, wrote = self.till, []

        def transport(req):
            reply = real(req)
            if req.method != "GET" and not wrote:
                wrote.append(1)
                act()
            return reply
        self.engine = self.make(transport=transport)

    def test_counts_in_one_message(self):
        self.open()
        desk = chat.TillDesk(self.state, self.settings, engine=self.engine)
        self.till.items[self.ids["Old tea"]].update(name="Old tea no. 5", itemStock={"quantity": 1, "modifiedTime": 4_000_000_000_000})   # sold after the message
        for text in ("Counts on the till: plum jam 7; Rye loaf: 11; Old tea no. 5 3; Figs 2; Fig bar",
                     "count on the till:\nplum jam 7\n\nRye loaf = 11\nOld tea no. 5 3\nFigs 2\nFig bar\n", "counts on the till: Plum jam 7, RYE loaf 11, Old tea no. 5 3, Figs 2, Fig bar"):
            with self.subTest(text=text):
                intent = desk.first(text, "mike", "private")
                self.assertEqual(intent[:2], ("till", "counts"))
                said = voice.plain(desk.answer(intent, self.AT, sender="mike", chat="private"))
                for line in ("Make 2 counts on the till?", "  1. Plum jam: count -3 -> 7", "  2. Rye loaf: count 12 -> 11", "I take these as counted when you sent your message.",
                             "Not on the list. Old tea no. 5 was sold, or counted again, after that shelf count.", "Not on the list. Figs: I can't find an item with exactly that name",
                             "Not on the list. Fig bar: I need a name and then one number."):
                    self.assertIn(line, said)
        code = next(c for c, r in self.rows().items() if r["status"] == "draft")
        self.assertIn("Done and read back: 2.", self.said(code))
        self.assertEqual([self.stock(n) for n in ("Plum jam", "Rye loaf")], [7, 11])

    def test_counts_that_are_refused(self):
        self.open()
        desk = chat.TillDesk(self.state, self.settings, engine=self.engine)
        for text, sent, why in (("Plum jam 7", None, "I can't tell when you sent those counts"), ("Plum jam 7; plum jam 8", self.AT, "on this list twice"),
                                ("Fig bar 2,5", self.AT, "could not take any of those counts"), ("Plum jam 1,200", self.AT, "could not take any of those counts"),
                                ("Plum jam -7", self.AT, "a name and then one number"), ("Plum jam 7.5", self.AT, "whole items")):
            with self.subTest(text=text):
                said = voice.plain(desk.answer(desk.first("counts on the till: " + text, "mike", "private"), sent, sender="mike", chat="private"))
                self.assertIn(why, said)
                self.assertNotIn("Reply yes", said)
        self.assertIn("Only the owner", desk.answer(("till", "counts", "Plum jam 7", None), self.AT, sender="other", chat="private"))
        self.assertIsNone(desk.first("how are the counts on the till?", "mike", "private"))
        self.assertEqual(self.writes(), [])

    def test_a_count_from_the_saved_till_keeps_its_clock(self):
        kept = parse_items(batch.CachedTill(self.items()).list_items())[0]
        self.assertEqual([(i.stock, i.stock_modified) for i in kept], [(i.stock, i.stock_modified) for i in self.items()])


class Shapes(NoNetwork):
    def test_a_barcode_travels_alone(self):
        for body in ({"code": "850019701012"}, {"code": ""}):
            check_write("POST", "/items/ABC123", body)
        for path, body in (("/items/ABC123", {"code": "850019701012", "price": 100}), ("/items/ABC123", {"code": "850019701012", "sku": "A"}),
                           ("/items/ABC123", {"code": "850019701013"}), ("/items/ABC123", {"code": 850019701012}), ("/items", {"code": "850019701012"}),
                           ("/items", {"name": "Jam", "price": 1, "code": "850019701012"})):
            with self.subTest(body=body), self.assertRaises(CloverRefused):
                check_write("POST", path, body)
        self.assertEqual([barcode(t) for t in ("0850019701012", "4006381333931", "85001970101", "https://x.example", None)],
                         ["850019701012", "4006381333931", "", "", ""])


class Rehearsal(CliCase):
    """The installed command with writes off: the page, the yes and the report from the cached till; no token is opened, nothing is sent."""

    def test_rehearse_writes_the_page_and_needs_no_token(self):
        rows = [raw(n, name) for n, name in enumerate(CODES, 1)]
        cache.write_items(self.state, [{**dict.fromkeys(cache.COLUMNS), "id": r["id"], "name": r["name"], "sku": "", "code": "", "price_cents": 500,
                                        "price_type": "FIXED", "unit_name": "", "category_ids": "[]", "categories": "[]", "hidden": 0, "available": 1,
                                        "modified_time": r["modifiedTime"]} for r in rows],
                          datetime(2032, 3, 4, tzinfo=timezone.utc), cache.identity_of(from_settings(self.block())))
        self.token_file.unlink()
        photo = self.root / "side.jpg"
        photo.write_bytes(b"\xff\xd8 not really a picture")
        asked = [{"id": r["id"], "name": r["name"], "code": CODES[r["name"]], "reads": [CODES[r["name"]]] * 2, "photo": str(photo)} for r in rows[:2]]
        asked.append({"id": rows[2]["id"], "name": rows[2]["name"], "sku": True})
        source, out = self.root / "rows.json", self.root / "pages"
        source.write_text(json.dumps({"kind": "A", "rows": asked}))
        source.chmod(0o600)
        out.mkdir()
        code, got, _ = self.run_cli("batch", "rehearse", "--file", str(source), "--out", str(out))
        self.assertEqual((code, got["result"], got["rows"], got["wouldSend"]), (0, "rehearsed", 3, 3), got)
        page = (out / got["page"]).read_text()
        for text in (*CODES, CODES["Plum jam"], "AS-GEN-FIG-BAR-01", "data:image/jpeg;base64,", "Nothing was sent", "practice: would be sent"):
            self.assertIn(text, page)
        self.assertNotIn("text Hass", page)
        self.assertEqual([p.name for p in (self.state / "clover").iterdir()], ["cache.sqlite3"])   # no journal, no code to approve
        code, got, _ = self.run_cli("batch", "rehearse", "--strike", "1,3", "--file", str(source), "--out", str(out))
        self.assertEqual((code, got["rows"]), (0, 1))
        code, got, _ = self.run_cli("batch", "offer", "--file", str(source), "--out", str(out))
        self.assertEqual((code, got["result"]), (2, "refused"), got)   # no owner, no session, no key: nothing is offered
        new = [{"name": "Fig jam 8 oz", "price": "12.50", "code": "850019701098", "reads": ["850019701098"] * 2, "photo": str(photo)}, {"name": "Mint tea", "price": "4"}]
        source.write_text(json.dumps({"kind": "B", "rows": new}))
        code, got, _ = self.run_cli("batch", "rehearse", "--file", str(source), "--out", str(out))
        self.assertEqual((code, got["rows"], got["wouldSend"]), (0, 2, 2), got)
        page = (out / got["page"]).read_text()
        for text in ("not on the till", "hidden, $12.50 each, SKU AS-GEN-", "data:image/jpeg;base64,"):
            self.assertIn(text, page)
        with mock.patch.object(batch, "result", return_value={**batch.build("B", [{"name": "Fig jam 8 oz", "price": "12.50"}], ()), "journal": "applied", "stopped": None,
                                                              "outcome": [{"status": "done", "why": None}]}) as made:
            made.return_value["rows"][0].update(id="MADE00001", code="850019701098")
            code, got, _ = self.run_cli("batch", "show", "--code", "ab12cd34", "--file", str(source), "--out", str(out))
        self.assertEqual((code, got["barcodes"]), (0, "till-list-ab12cd34-barcodes.json"), got)
        self.assertEqual(json.loads((out / got["barcodes"]).read_text()), {"kind": "A", "rows": [{"id": "MADE00001", **{k: v for k, v in new[0].items() if k != "price"}}]})
        self.assertEqual((out / got["barcodes"]).stat().st_mode & 0o777, 0o600)
        source.write_text(json.dumps({"kind": "G", "rows": [{"id": r["id"], "name": r["name"], "category": "Jam and honey"} for r in rows]}))
        code, got, _ = self.run_cli("batch", "rehearse", "--file", str(source), "--out", str(out))
        self.assertEqual((code, got["wouldSend"], got["categoriesNotSeen"]), (0, 3, ["Jam and honey"]), got)   # a kind K list makes it first
        source.write_text(json.dumps({"kind": "K", "rows": [{"name": "Jam and honey"}]}))
        code, got, _ = self.run_cli("batch", "rehearse", "--file", str(source), "--out", str(out))
        self.assertEqual((code, got["wouldSend"]), (0, 1), got)


class Queue(CliCase):
    """`batch queue`: what `next till change` offers. It reads no key and no till."""

    def test_queue_replaces_what_was_there_and_is_not_in_the_backup(self):
        self.token_file.unlink()
        source = self.root / "lists.json"
        hide, named = {"id": "BATCH00001", "name": "Plum jam", "hidden": True}, {"id": "BATCH00002", "name": "Rye loaf", "to": "Rye bread"}

        def queue(doc):
            source.write_text(doc if isinstance(doc, str) else json.dumps(doc))
            source.chmod(0o600)
            return self.run_cli("batch", "queue", "--file", str(source), "--out", str(self.root))[:2]
        first = {"lists": [{"kind": "C", "rows": [hide]}, {"kind": "N", "rows": [named]}, {"kind": "K", "rows": [{"name": "Honey"}]},
                           {"kind": "A", "rows": [{"id": "BATCH00001", "name": "Plum jam", "sku": True}]}]}
        self.assertEqual(queue(first), (0, {"result": "queued", "rows": 4}))
        kept = self.state / batch.PREPARED
        self.assertEqual((json.loads(kept.read_text()), kept.stat().st_mode & 0o777), (first, 0o600))
        for bad in ("{", {"lists": 1}, {"rows": []}, {"lists": [{"kind": "B", "rows": [{"name": "Fig jam", "price": "4"}]}]}, {"lists": [{"kind": "N", "rows": [{**named, "id": 7}]}]},
                    {"lists": [{"kind": "A", "rows": [{"id": "BATCH00001", "name": "Plum jam", "code": "850019701012", "reads": ["850019701012"] * 2}]}]},
                    {"lists": [{"kind": "A", "rows": [{"id": "BATCH00001", "name": "Plum jam", "sku": True, "code": "850019701012"}]}]},
                    {"lists": [{"kind": "C", "rows": [named]}]}, {"lists": [{"kind": "C", "rows": ["Plum jam"]}]},
                    {"lists": [{"kind": "A", "rows": [{"id": "BATCH00001", "name": "Plum jam", "code": "850019701012", "reads": ["850019701012"] * 2, "photo": "x.jpg"}]}]}):
            with self.subTest(bad=bad):
                self.assertEqual(queue(bad), (2, {"result": "refused", "problem": "file"}))
        self.assertEqual(json.loads(kept.read_text()), first)
        self.assertEqual(queue({"lists": [{"kind": "C", "rows": [hide]}]})[1]["rows"], 1)
        self.assertEqual([p.name for p in kept.parent.iterdir()], ["prepared.json"])
        self.assertEqual(statebackup._scan(self.state), ([], []))


class TheSenderLooksAgain(CliCase):
    def test_the_senders_engine_reads_host_json_at_each_yes(self):
        """The engine the attended window really runs with (cli._run_sender), not one made for this test."""
        made, real = [], cli.sender_engine

        def child(journal, minutes, run, clock, **kw):
            with mock.patch.object(cli, "sender_engine", lambda *a: made.append(real(*a)) or made[0]), mock.patch("hass.clover.sender.serve"), \
                    mock.patch.object(dryrun, "make_client_factory"):
                run(None)
            return mock.Mock(run=lambda: {"result": "ok"})
        doc = json.loads(self.host.read_text())
        clover, state = cli._setup(str(self.host))[:2]
        with mock.patch("hass.clover.sender.Supervisor", child):
            cli._run_sender(mock.Mock(minutes=5, host=str(self.host)), clover, state, mock.Mock(), lambda: 0)
        self.assertEqual(made[0].rows_now(), 1)
        for rows in (25, 3):
            doc["clover"]["listRows"] = rows
            self.host.write_text(json.dumps(doc))
            self.assertEqual(made[0].rows_now(), rows)
        self.host.write_text("{")
        with self.assertRaises(Exception):
            made[0].rows_now()


class Practice(Lists):
    def test_a_practice_yes_records_and_sends_nothing(self):
        client = dryrun.DryRunWriteClient(CloverWriteClient("FAKEMERCH0001", None, self.till, min_interval=0))
        client._read_client = batch.CachedTill(self.items())
        engine = dryrun.DryRunEngine(self.state, self.cfg, lambda token: client, read_loader=lambda path: None, mike=("mike", "private"), clock=self.clock)
        code, _ = batch.offer(engine, batch.build("A", self.ask("Plum jam", "Fig bar"), self.items()), sender="mike", chat="private")
        self.assertEqual(engine.handle("yes " + code, sender="mike", chat="private"), "dry-run")
        self.assertEqual([r["json"] for r in client.requests], [{"code": CODES["Plum jam"]}, {"code": CODES["Fig bar"]}])
        self.assertIn("Practice only: nothing was sent to the till. Rows on the list: 2. Would be sent: 2.", batch.report(batch.result(engine, code), code))
        self.assertEqual(self.writes(), [])
