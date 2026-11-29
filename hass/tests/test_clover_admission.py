"""C-FIX (part of #679): one owner yes = one admission = one till change, only inside the attended session.

Synthetic till only (hass.tests.test_clover_apply.Till), fake token files in temp folders, sockets patched.
Run: python3 -B -m unittest hass.tests.test_clover_admission -v
"""
import json
import os
import sqlite3
import tempfile
import threading
from pathlib import Path

from hass.clover import admission, drafts as d
from hass.clover.apply import ApplyEngine
from hass.clover.client import CloverWriteClient, Request, Response
from hass.clover.config import from_settings
from hass.clover.transport import UrllibTransport
from hass.tests.test_clover_client import FAKE_TOKEN, NoNetwork
from hass.tests.test_clover_cli import CliCase
from hass.tests.test_clover_one_item import NewItemTill

IMAGE = "ab" * 32


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class Admitted(NoNetwork):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        os.chmod(self.state, 0o700)
        self.token = self.write_token("fake-write")
        self.settings = {"environment": "sandbox", "merchantId": "FAKEMERCH0001", "tokenFile": str(self.state / "fake-read"),
                         "writeTokenFile": str(self.token), "writes": True, "liveApproved": True, "writeMode": "live"}
        self.cfg = from_settings(self.settings)
        self.till, self.clock = NewItemTill(), Clock()
        self.engine = self.make()

    def write_token(self, name):
        path = self.state / name
        path.write_text(FAKE_TOKEN)
        path.chmod(0o600)
        return path

    def make(self, cfg=None, transport=None):
        def factory(token, check=None):
            return CloverWriteClient("FAKEMERCH0001", token, transport or self.till, min_interval=0, check=check)
        return ApplyEngine(self.state, cfg or self.cfg, factory, mike=("mike", "private"), clock=self.clock, attended=True)

    def open(self, minutes=60):
        out = admission.open_session(self.engine.journal, self.cfg, minutes, self.clock())
        self.assertEqual(out["result"], "ok", out)
        return out

    def offer(self, draft, engine=None, **kw):
        return (engine or self.engine).offer(draft, sender="mike", chat="private", **kw)[0]

    def yes(self, code, engine=None):
        return (engine or self.engine).handle("yes " + code, sender="mike", chat="private")

    def counted(self, name="Blue mug", qty="5"):
        return d.build_create_counted(name, "14.00", None, qty, [], self.cfg)

    def writes(self):
        return [(r.method, r.url.split("/FAKEMERCH0001")[1]) for r in self.till.seen if r.method != "GET"]

    def stop(self):
        return admission.put_stop(self.engine.journal)

    def clear(self, now=None):
        """The two attended steps: list, then confirm exactly the ids listed."""
        journal, now = self.engine.journal, self.clock() if now is None else now
        shown = admission.clear_stop(journal, now)
        if shown["result"] != "confirm":
            return shown
        return admission.clear_stop(journal, now, shown["markers"])

    def rows(self, table="changes"):
        with self.engine.journal.locked() as db:
            db.executescript(admission.SCHEMA)
            return {r[0]: dict(r) for r in db.execute(f"SELECT * FROM {table}")}


class SessionTests(Admitted):
    def test_no_session_no_draft_no_write(self):
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.offer(self.counted())
        self.assertEqual(self.writes(), [])

    def test_one_yes_creates_item_with_price_and_count_then_read_back(self):
        self.open()
        code = self.offer(self.counted(), image_sha256=IMAGE)
        self.assertEqual(self.yes(code), "applied")
        self.assertEqual(self.writes(), [("POST", "/items"), ("PUT", "/item_stocks/NEWITEM")])
        made = self.till.items["NEWITEM"]
        self.assertEqual((made["name"], made["price"], made["itemStock"]["quantity"]), ("Blue mug", 1400, 5))
        self.assertEqual(json.loads(self.rows()[code]["draft"])["image_sha256"], IMAGE)
        self.assertEqual(self.rows("admissions")[code]["state"], "spent")
        with self.assertRaisesRegex(d.DraftRefused, "not a current till approval"):
            self.yes(code)    # the yes is spent: never a second write
        self.assertEqual(len(self.writes()), 2)

    def test_picture_binding_is_checked(self):
        self.open()
        for bad in ("AB" * 32, "ab" * 31, 7):
            with self.subTest(bad=bad), self.assertRaisesRegex(d.DraftRefused, "picture"):
                self.offer(self.counted(), image_sha256=bad)
        self.till.items["FAKEITEM00001"]["itemStock"] = {"quantity": 12, "modifiedTime": 1}
        from hass.clover.mapper import parse_item
        with self.assertRaisesRegex(d.DraftRefused, "picture"):
            self.offer(d.build_set_stock(parse_item(self.till.items["FAKEITEM00001"]), 3, self.cfg), image_sha256=IMAGE)


class CompetingApprovals(Admitted):
    def test_same_code_twice_at_once_writes_once(self):
        self.open()
        code = self.offer(self.counted())
        results, gate = [], threading.Barrier(2)

        def approve():
            engine = self.make()
            gate.wait()
            try:
                results.append(self.yes(code, engine))
            except d.DraftRefused as exc:
                results.append(str(exc))
        threads = [threading.Thread(target=approve) for _ in range(2)]
        [t.start() for t in threads]
        [t.join(10) for t in threads]
        self.assertEqual(sorted(results)[0], "That is not a current till approval code.")
        self.assertIn("applied", results)
        self.assertEqual(self.writes(), [("POST", "/items"), ("PUT", "/item_stocks/NEWITEM")])

    def test_an_unspent_admission_blocks_another_yes_until_it_expires(self):
        self.open()
        first, second = self.offer(self.counted()), self.offer(self.counted("Red mug"))
        with self.engine.journal.locked() as db:   # a yes that was admitted but never spent (a crash between the two)
            db.executescript(admission.SCHEMA)
            db.execute("INSERT INTO admissions VALUES(?,?,?,?,?,'admitted')",
                       (first, "x", "y", self.clock(), self.clock() + admission.ADMISSION_SECONDS))
        with self.assertRaisesRegex(d.DraftRefused, "Another till approval"):
            self.yes(second)
        self.assertEqual(self.writes(), [])
        self.clock.now += admission.ADMISSION_SECONDS
        self.assertEqual(self.yes(second), "applied")   # the refused yes was never admitted: its code still waits
        self.assertEqual(self.rows("admissions")[first]["state"], "expired")

    def test_draft_changed_after_the_yes_is_not_sent(self):
        self.open()
        code = self.offer(self.counted())
        other = json.dumps(self.counted("Other mug").to_dict())
        real = self.till.__call__

        def tamper(req):   # the pre-write SKU check runs after admission: swap the stored draft under it
            if req.method == "GET":
                with sqlite3.connect(self.engine.journal.path) as db:
                    db.execute("UPDATE changes SET draft=? WHERE code=?", (other, code))
            return real(req)
        engine = self.make(transport=tamper)
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.yes(code, engine)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.rows()[code]["status"], "failed")


class ExpiryAndStop(Admitted):
    def test_expiry_mid_write_sends_nothing_more_and_reads_back(self):
        self.open()
        code = self.offer(self.counted())
        real = self.till.__call__

        def slow(req):
            response = real(req)
            if req.method == "POST":
                self.clock.now += admission.ADMISSION_SECONDS   # the create answered after the approval's end
            return response
        self.assertEqual(self.yes(code, self.make(transport=slow)), "uncertain")
        self.assertEqual(self.writes(), [("POST", "/items")])   # the count was NOT sent
        row = self.rows()[code]
        self.assertEqual(row["status"], "uncertain")
        self.assertEqual(json.loads(row["result"])["result_item_id"], "NEWITEM")   # read back: the item to check/hide
        with self.assertRaisesRegex(d.DraftRefused, "not a current"):
            self.yes(code)
        self.assertEqual(len(self.writes()), 1)

    def test_stop_mid_change_holds_before_the_next_call(self):
        self.open()
        code = self.offer(self.counted())
        real = self.till.__call__

        def stop_after_create(req):
            response = real(req)
            if req.method == "POST":
                self.stop()     # `session close` puts STOP down first (its lock wait comes after)
            return response
        self.assertEqual(self.yes(code, self.make(transport=stop_after_create)), "uncertain")
        self.assertEqual(self.writes(), [("POST", "/items")])
        self.assertTrue(admission.stopped(self.engine.journal))

    def test_session_end_before_first_write_is_failed_nothing_sent(self):
        self.open(minutes=1)
        code = self.offer(self.counted())
        real = self.till.__call__

        def late(req):
            self.clock.now += 61     # the pre-write SKU check crosses the session end
            return real(req)
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.yes(code, self.make(transport=late))
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.rows()[code]["status"], "failed")


class Reload(Admitted):
    def test_reload_after_session_end_admits_nothing(self):
        self.open(minutes=1)
        waiting = self.offer(self.counted())
        self.clock.now += 60
        reloaded = self.make(cfg=from_settings(dict(self.settings)))   # a restart reads the same live host.json again
        for attempt in (lambda: self.yes(waiting, reloaded), lambda: self.offer(self.counted("Red mug"), reloaded)):
            with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
                attempt()
        self.assertEqual(self.writes(), [])

    def test_repointed_settings_are_refused_in_an_open_session(self):
        self.open()
        code = self.offer(self.counted())
        other = self.write_token("other-write")
        repointed = self.make(cfg=from_settings({**self.settings, "writeTokenFile": str(other)}))
        with self.assertRaisesRegex(d.DraftRefused, "settings changed"):
            self.yes(code, repointed)
        os.replace(other, self.token)     # same path, another file
        with self.assertRaisesRegex(d.DraftRefused, "settings changed"):
            self.yes(code)
        self.assertEqual(self.writes(), [])

    def test_session_cannot_be_extended_reopened_while_open_or_opened_under_stop(self):
        out = self.open(minutes=1)
        again = admission.open_session(self.engine.journal, self.cfg, 120, self.clock())
        self.assertEqual(again, {"result": "refused", "reason": "session-open"})
        admission.close_session(self.engine.journal, self.clock())
        self.assertEqual(admission.open_session(self.engine.journal, self.cfg, 5, self.clock())["reason"], "stop-present")
        for minutes in (0, 121, "5"):
            self.assertEqual(admission.open_session(self.engine.journal, self.cfg, minutes, self.clock())["reason"], "minutes")
        read_only = from_settings({k: v for k, v in self.settings.items() if k != "writeMode"})
        self.assertEqual(admission.open_session(self.engine.journal, read_only, 5, self.clock())["reason"], "not-live")
        self.assertNotIn(FAKE_TOKEN, json.dumps(self.rows("meta")) + json.dumps(out))


class Uncertain(Admitted):
    def test_lost_reply_is_read_back_never_resent(self):
        self.open()
        code = self.offer(self.counted())
        self.till.lose = True          # the create reached the till, its reply was lost
        self.assertEqual(self.yes(code), "uncertain")
        self.till.lose = False
        self.assertEqual(self.writes(), [("POST", "/items")])
        self.assertTrue(any("filter=sku" in r.url for r in self.till.seen if r.method == "GET"))   # one read-back by SKU
        with self.assertRaisesRegex(d.DraftRefused, "not a current"):
            self.yes(code)
        self.assertEqual(len(self.writes()), 1)

    def test_lost_reply_that_reads_back_exactly_is_applied(self):
        self.open()
        self.till.items["FAKEITEM00001"]["itemStock"] = {"quantity": 12, "modifiedTime": 1}
        from hass.clover.mapper import parse_item
        code = self.offer(d.build_set_stock(parse_item(self.till.items["FAKEITEM00001"]), 3, self.cfg))
        self.till.lose = True
        self.assertEqual(self.yes(code), "applied")
        self.assertEqual(self.writes(), [("PUT", "/item_stocks/FAKEITEM00001")])
        self.assertEqual(self.rows()[code]["status"], "applied")


class SessionCli(CliCase):
    """The attended commands: one JSON line each, never the token; open/close/status as the runbook uses them."""

    def test_open_status_close_reopen(self):
        write = self.secret_dir / "production-write.token"
        write.write_text(FAKE_TOKEN + "-WRITE\n")
        write.chmod(0o600)
        self.write_host(clover=self.block(liveApproved=True, writes=True, writeTokenFile=str(write), writeMode="live"))
        steps = [(("session", "open", "--minutes", "30"), 0, {"result": "ok"}),
                 (("session", "status"), 0, {"open": True, "stop": False, "unspent": 0}),
                 (("session", "open"), 2, {"reason": "session-open"}),
                 (("session", "close"), 0, {"stop": True}),
                 (("session", "status"), 0, {"open": False, "stop": True}),
                 (("session", "open"), 2, {"reason": "stop-present"}),
                 (("session", "clear-stop"), 0, {"result": "confirm", "stop": True}),
                 (("session", "clear-stop", "--confirm", None), 0, {"result": "ok", "stop": False}),
                 (("session", "open", "--minutes", "5"), 0, {"result": "ok"})]
        listed: list = []
        for argv, want_code, want in steps:
            if argv[-1] is None:
                argv = argv[:-1] + (",".join(listed),)   # exactly the ids the listing showed
            with self.subTest(argv=argv):
                code, out, text = self.run_cli(*argv)
                self.assertEqual(code, want_code, out)
                self.assertEqual({k: out.get(k) for k in want}, want)
                self.assertNotIn(FAKE_TOKEN, text)
                if out.get("result") == "confirm":
                    listed = out["markers"]

    def test_read_only_block_cannot_open(self):
        code, out, _ = self.run_cli("session", "open")
        self.assertEqual((code, out["reason"]), (2, "not-live"))

    def test_clear_stop_is_refused_while_a_session_is_open_and_open_never_clears_it(self):
        """#691 RETURN items 3 + RETURN 2 item 2: STOP put down by hand while a session is open; clear-stop is refused and STOP
        stays; open never removes STOP; only clear-stop with no session open does, and a new open is still needed."""
        write = self.secret_dir / "production-write.token"
        write.write_text(FAKE_TOKEN + "-WRITE\n")
        write.chmod(0o600)
        self.write_host(clover=self.block(liveApproved=True, writes=True, writeTokenFile=str(write), writeMode="live"))
        self.assertEqual(self.run_cli("session", "open")[0], 0)
        folder = self.state / "clover" / "STOP.d"
        self.assertTrue(folder.is_dir())   # #695: open made the private STOP folder
        by_hand = folder / "1-00112233aabbccdd"
        by_hand.touch(0o600)
        code, out, _ = self.run_cli("session", "clear-stop")
        self.assertEqual((code, out["reason"], by_hand.exists()), (2, "session-open", True))
        self.assertEqual({k: v for k, v in self.run_cli("session", "status")[1].items() if k in ("stop",)}, {"stop": True})
        code, closed, _ = self.run_cli("session", "close")
        self.assertEqual((code, closed["stop"]), (0, True))
        code, out, _ = self.run_cli("session", "open", "--minutes", "5")
        self.assertEqual((code, out["reason"], by_hand.exists()), (2, "stop-present", True))
        with self.assertRaises(SystemExit):   # the old `open --clear-stop` flag is gone (argparse refusal)
            self.run_cli("session", "open", "--clear-stop")
        code, shown, _ = self.run_cli("session", "clear-stop")   # step 1: list only, nothing removed
        self.assertEqual((code, shown["result"], sorted(shown["markers"])), (0, "confirm", sorted([by_hand.name, closed["marker"]])))
        self.assertTrue(by_hand.exists())
        code, out, _ = self.run_cli("session", "clear-stop", "--confirm", by_hand.name)   # only one of the two confirmed
        self.assertEqual((code, out["result"], out["markers"]), (2, "still-stopped", [closed["marker"]]))
        code, out, _ = self.run_cli("session", "clear-stop", "--confirm", "../STOP")
        self.assertEqual((code, out["reason"]), (2, "confirm"))
        code, out, _ = self.run_cli("session", "clear-stop", "--confirm", closed["marker"])
        self.assertEqual((code, out["stop"], os.listdir(folder)), (0, False, []))
        code, out, _ = self.run_cli("session", "open", "--minutes", "5")
        self.assertEqual((code, out["result"], out["stop"]), (0, "ok", False))


class StopDuringOpen(Admitted):
    """#691 RETURN 2 item 2: a STOP put down while `open` runs - before or after its new session row is written - is kept."""

    def test_stop_after_the_new_session_row_is_kept_and_nothing_is_sent(self):
        """The checker's interleaving: STOP goes down after the new row is written, while open still holds the journal lock."""
        journal = self.engine.journal
        locked = journal.locked
        from contextlib import contextmanager

        @contextmanager
        def stop_after_body():
            with locked() as db:
                yield db
                if admission.session(db):   # the new session row is written
                    self.stop()
        journal.locked = stop_after_body
        try:
            out = admission.open_session(journal, self.cfg, 10, self.clock())
        finally:
            journal.locked = locked
        self.assertEqual(out["result"], "ok")   # the row was written before STOP went down ...
        self.assertTrue(admission.stopped(journal))   # ... and open did not erase it
        with self.assertRaises(d.DraftRefused):
            self.offer(self.counted())
        self.assertEqual(self.writes(), [])
        self.assertTrue(admission.stopped(journal))

    def test_stop_between_the_first_check_and_the_row_is_refused_under_the_lock(self):
        journal, real = self.engine.journal, admission.bound_settings
        with journal.locked() as db:   # the journal folder exists (STOP lives beside the journal)
            db.executescript(admission.SCHEMA)

        def stop_then_bind(config):
            self.stop()
            return real(config)
        from unittest.mock import patch
        with patch.object(admission, "bound_settings", side_effect=stop_then_bind):
            out = admission.open_session(journal, self.cfg, 10, self.clock())
        self.assertEqual(out, {"result": "refused", "reason": "stop-present"})
        self.assertTrue(admission.stopped(journal))
        with journal.locked() as db:
            db.executescript(admission.SCHEMA)
            self.assertIsNone(admission.session(db))

    def test_clear_stop_needs_no_open_session(self):
        self.open()
        self.stop()
        self.assertEqual(admission.clear_stop(self.engine.journal, self.clock()), {"result": "refused", "reason": "session-open"})
        self.assertTrue(admission.stopped(self.engine.journal))
        self.clock.now += 3601   # ended by time: nothing can be written in it; clearing is allowed, a new open is needed
        self.assertEqual(self.clear(), {"result": "ok", "stop": False, "markers": []})
        with self.assertRaises(d.DraftRefused):
            self.offer(self.counted())
        self.assertEqual(self.writes(), [])


class EarlierSession(Admitted):
    """#691 RETURN item 2: a draft and its code belong to the session that showed them."""

    def reopen(self):
        admission.close_session(self.engine.journal, self.clock())
        self.clock.now += 10
        assert self.clear()["result"] == "ok"
        return admission.open_session(self.engine.journal, self.cfg, 60, self.clock())

    def test_code_from_a_closed_session_writes_nothing_in_the_next(self):
        first = self.open()
        code = self.offer(self.counted())
        second = self.reopen()
        self.assertEqual(second["result"], "ok")
        self.assertNotEqual(first["session"], second["session"])
        with self.assertRaisesRegex(d.DraftRefused, "earlier till session"):
            self.yes(code)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.rows("admissions"), {})
        fresh = self.offer(self.counted())   # a fresh draft shown in this session is approvable
        self.assertEqual(json.loads(self.rows()[fresh]["draft"])["session"], second["session"])
        self.assertEqual(self.yes(fresh), "applied")

    def test_draft_without_a_session_is_refused(self):
        self.open()
        code = self.offer(self.counted())
        with self.engine.journal.locked() as db:   # e.g. a draft queued by a non-attended engine
            entry = json.loads(db.execute("SELECT draft FROM changes WHERE code=?", (code,)).fetchone()[0])
            entry.pop("session")
            db.execute("UPDATE changes SET draft=? WHERE code=?", (json.dumps(entry), code))
        with self.assertRaisesRegex(d.DraftRefused, "earlier till session"):
            self.yes(code)
        self.assertEqual(self.writes(), [])


class CreateReceipt(Admitted):
    """#691 RETURN item 1: a dependent count goes only to the id the create made, verified as new and with the drafted SKU."""

    def receipt_says(self, item_id):
        def transport(req):
            reply = self.till(req)
            if req.method == "POST" and req.url.endswith("/items"):
                return Response(reply.status, reply.headers, json.dumps({**json.loads(reply.body), "id": item_id}).encode())
            return reply
        return self.make(transport=transport)

    def test_receipt_naming_a_neighbour_sends_no_count(self):
        self.till.items["FAKEITEM00001"]["itemStock"] = {"quantity": 12, "modifiedTime": 1}
        self.open()
        code = self.offer(self.counted())
        self.assertEqual(self.yes(code, self.receipt_says("FAKEITEM00001")), "uncertain")
        self.assertEqual(self.writes(), [("POST", "/items")])      # the count was NOT sent anywhere
        self.assertEqual(self.till.items["FAKEITEM00001"]["itemStock"]["quantity"], 12)
        result = json.loads(self.rows()[code]["result"])
        self.assertEqual(result["result_item_id"], "NEWITEM")   # read back by the drafted SKU: the item to hide
        with self.assertRaisesRegex(d.DraftRefused, "not a current"):
            self.yes(code)
        self.assertEqual(len(self.writes()), 1)

    def test_receipt_without_an_id_sends_no_count(self):
        self.open()
        code = self.offer(self.counted())
        self.assertEqual(self.yes(code, self.receipt_says(None)), "uncertain")
        self.assertEqual(self.writes(), [("POST", "/items")])

    def test_receipt_of_a_new_id_with_another_sku_sends_no_count(self):
        self.open()
        code = self.offer(self.counted())
        real = self.till.__call__

        def other_sku(req):
            reply = real(req)
            if req.method == "POST" and req.url.endswith("/items"):
                self.till.items["NEWITEM"]["sku"] = "SOMEONE-ELSE"
            return reply
        self.assertEqual(self.yes(code, self.make(transport=other_sku)), "uncertain")
        self.assertEqual(self.writes(), [("POST", "/items")])

    def test_receipt_naming_a_preexisting_item_that_now_matches_is_never_applied_or_undone(self):
        """#691 RETURN 2 item 1 (the checker's fixture): no new item was made; the receipt names an existing id and that existing
        item drifted to the drafted values. The SKU read-back must not adopt it: uncertain, no result, no undo target."""
        self.open()
        draft = self.counted()
        neighbour = "FAKEITEM00001"

        def transport(req):
            if req.method == "POST" and req.url.endswith("/items"):
                self.till.seen.append(req)
                self.till.items[neighbour].update(name=draft.after["name"], sku=draft.after["sku"], price=draft.after["price"],
                                                  hidden=False, itemStock={"quantity": 5, "modifiedTime": 1})
                return Response(200, {}, json.dumps({"id": neighbour}).encode())
            return self.till(req)
        engine = self.make(transport=transport)
        code = self.offer(draft, engine)
        self.assertEqual(self.yes(code, engine), "uncertain")
        self.assertEqual(self.writes(), [("POST", "/items")])
        row = self.rows()[code]
        self.assertEqual((row["status"], json.loads(row["result"] or "null")), ("uncertain", None))   # no undo target
        observed = json.loads(self.rows("meta")["observed:" + code]["v"])
        self.assertEqual((observed["item_id"], observed["preexisting"]), (neighbour, True))
        with self.assertRaisesRegex(d.DraftRefused, "No applied till change"):
            engine.undo(code, sender="mike", chat="private")
        self.assertFalse(self.till.items[neighbour]["hidden"])
        self.assertEqual(len(self.writes()), 1)

    def test_lost_create_reply_finding_a_preexisting_item_is_not_adopted(self):
        """The same guard on the lost-reply path: the create's reply is lost and the SKU find returns an id seen before it."""
        self.open()
        draft = self.counted()
        neighbour = "FAKEITEM00001"
        real = self.till.__call__

        def lost(req):
            if req.method == "POST" and req.url.endswith("/items"):
                self.till.seen.append(req)
                self.till.items[neighbour].update(name=draft.after["name"], sku=draft.after["sku"], price=draft.after["price"],
                                                  hidden=False, itemStock={"quantity": 5, "modifiedTime": 1})
                raise OSError("reply lost")
            return real(req)
        engine = self.make(transport=lost)
        code = self.offer(draft, engine)
        self.assertEqual(self.yes(code, engine), "uncertain")
        self.assertIsNone(json.loads(self.rows()[code]["result"] or "null"))
        self.assertEqual(self.writes(), [("POST", "/items")])

    def test_recover_never_applies_an_interrupted_create(self):
        self.open()
        code = self.offer(self.counted())
        with self.engine.journal.locked() as db:   # an intent left by a crash right after the create went out
            db.execute("UPDATE changes SET status='intent' WHERE code=?", (code,))
        self.till.items["NEWITEM"] = {**self.till.items["FAKEITEM00001"], "id": "NEWITEM", "itemStock": {"quantity": 5},
                                      **{k: v for k, v in json.loads(self.rows()[code]["draft"])["after"].items()
                                         if k in ("name", "sku", "price")}}
        self.engine.recover()
        row = self.rows()[code]
        self.assertEqual((row["status"], json.loads(row["result"] or "null")), ("uncertain", None))
        self.assertEqual(self.writes(), [])

    def _neighbour_as_new(self, draft, req, reads):
        """A GET of the new id answered with a pre-existing item that drifted to the drafted values (synthetic till only)."""
        reads.append(req)
        other = self.till.items["FAKEITEM00001"]
        other.update(name=draft.after["name"], sku=draft.after["sku"], price=draft.after["price"], hidden=False,
                     itemStock={"quantity": 5, "modifiedTime": 1})
        return Response(200, {}, json.dumps(other).encode())

    def test_final_read_naming_another_id_after_a_verified_receipt_is_never_applied(self):
        """C-FIX-S item 1 (#691 RETURN 3, the checker's fixture): receipt verified, count sent to NEWITEM, then the final read
        answers with a pre-existing id carrying matching values. Uncertain, no result, no undo; the existing item stays visible."""
        self.open()
        draft = self.counted()
        reads = []

        def transport(req):
            out = self.till(req)
            if req.method == "GET" and "/items/NEWITEM" in req.url and not reads and self.writes()[1:]:
                return self._neighbour_as_new(draft, req, reads)
            return out
        engine = self.make(transport=transport)
        code = self.offer(draft, engine)
        self.assertEqual(self.yes(code, engine), "uncertain")
        self.assertEqual(len(reads), 1, "the final read was the one answered with the other id")
        self.assertEqual(self.writes(), [("POST", "/items"), ("PUT", "/item_stocks/NEWITEM")])
        row = self.rows()[code]
        self.assertEqual((row["status"], json.loads(row["result"] or "null")), ("uncertain", None))
        observed = json.loads(self.rows("meta")["observed:" + code]["v"])
        self.assertEqual((observed["item_id"], observed["preexisting"]), ("FAKEITEM00001", True))
        with self.assertRaisesRegex(d.DraftRefused, "No applied till change"):
            engine.undo(code, sender="mike", chat="private")
        self.assertFalse(self.till.items["FAKEITEM00001"]["hidden"])
        self.assertEqual(len(self.writes()), 2)

    def test_uncertain_read_back_of_the_verified_id_answered_by_another_item_is_not_adopted(self):
        """The same check on the item_id-present uncertain path: the count's reply is lost, the one read-back of NEWITEM
        answers with a pre-existing id. Uncertain, no result, nothing resent, no undo target."""
        self.open()
        draft = self.counted()
        reads = []
        real = self.till.__call__

        def transport(req):
            if req.method == "PUT":
                real(req)
                raise OSError("reply lost")
            if req.method == "GET" and "/items/NEWITEM" in req.url and self.writes()[1:]:
                return self._neighbour_as_new(draft, req, reads)
            return real(req)
        engine = self.make(transport=transport)
        code = self.offer(draft, engine)
        self.assertEqual(self.yes(code, engine), "uncertain")
        self.assertEqual(len(reads), 1)
        self.assertEqual(self.writes(), [("POST", "/items"), ("PUT", "/item_stocks/NEWITEM")])
        self.assertIsNone(json.loads(self.rows()[code]["result"] or "null"))
        with self.assertRaisesRegex(d.DraftRefused, "No applied till change"):
            engine.undo(code, sender="mike", chat="private")
        self.assertFalse(self.till.items["FAKEITEM00001"]["hidden"])


class StopVersusClear(Admitted):
    """C-LIVE-1 (CL1-C; #693 RETURN): STOP is a set of create-only markers. clear-stop removes only the ids the operator was
    shown; a marker put down at any moment after that listing - by a running, interrupted or overlapping close - survives."""

    def closed(self):
        self.open()
        out = admission.close_session(self.engine.journal, self.clock())
        self.assertEqual((out["result"], out["stop"]), ("ok", True))
        return out["marker"]

    def assert_held(self):
        journal = self.engine.journal
        self.assertTrue(admission.stopped(journal))
        self.assertEqual(admission.open_session(journal, self.cfg, 10, self.clock()), {"result": "refused", "reason": "stop-present"})
        with self.assertRaises(d.DraftRefused):
            self.offer(self.counted())
        self.assertEqual(self.writes(), [])

    def test_checker_interruption_a_stop_put_down_during_the_unlink_survives(self):
        """scratch/checkers/hass_693_stop_atomicity.py, on markers: while clear unlinks the confirmed id, a close puts a new
        marker down and is interrupted before it can take the journal lock. Its marker stays; the next open is refused."""
        from contextlib import contextmanager
        from unittest.mock import patch
        journal = self.engine.journal
        first = self.closed()
        shown = admission.clear_stop(journal, self.clock())
        self.assertEqual(shown["markers"], [first])

        class Interrupted(Exception):
            pass

        @contextmanager
        def interrupted_lock():
            raise Interrupted
            yield  # pragma: no cover
        real_unlink, late = admission.os.unlink, []

        def unlink_with_a_late_close(path, *args, **kwargs):
            with patch.object(journal, "locked", interrupted_lock), self.assertRaises(Interrupted):
                admission.close_session(journal, self.clock())
            late.extend(m for m in admission.stop_markers(journal) if m != first)
            return real_unlink(path, *args, **kwargs)
        with patch.object(admission.os, "unlink", unlink_with_a_late_close):
            out = admission.clear_stop(journal, self.clock(), shown["markers"])
        self.assertEqual(len(late), 1)
        self.assertEqual(out, {"result": "still-stopped", "stop": True, "markers": late})
        self.assert_held()

    def test_threaded_close_waiting_for_the_lock_clear_holds_keeps_its_marker(self):
        """A real temporary journal: clear (confirming the listed id) holds the journal lock while close puts its marker down
        and waits for that lock. Close then reports stop from its own marker; the next open is refused."""
        from contextlib import contextmanager
        from unittest.mock import patch
        journal = self.engine.journal
        first = self.closed()
        shown = admission.clear_stop(journal, self.clock())
        lock, real_session = journal.locked, admission.session
        waiting, closed = threading.Event(), []
        closer = threading.Thread(target=lambda: closed.append(admission.close_session(journal, self.clock())))

        @contextmanager
        def observed_lock():
            if threading.current_thread() is closer:
                waiting.set()   # close has put its marker down and now waits for the lock clear is holding
            with lock() as db:
                yield db

        def overlapping(db):
            value = real_session(db)
            if threading.current_thread() is not closer and not closer.is_alive() and not closed:
                closer.start()
                self.assertTrue(waiting.wait(5))
            return value
        with patch.object(journal, "locked", observed_lock), patch.object(admission, "session", overlapping):
            try:
                cleared = admission.clear_stop(journal, self.clock(), shown["markers"])
            finally:
                closer.join(5)
        self.assertFalse(closer.is_alive())
        self.assertEqual(shown["markers"], [first])
        self.assertEqual(cleared["result"], "still-stopped")
        self.assertEqual(closed[0]["result"], "ok")
        self.assertEqual(cleared["markers"], [closed[0]["marker"]])
        self.assert_held()

    def test_a_stop_put_down_between_the_listing_and_the_confirm_is_never_removed(self):
        journal = self.engine.journal
        self.closed()
        shown = admission.clear_stop(journal, self.clock())
        self.assertEqual(shown["result"], "confirm")
        later = self.stop()   # someone at the shop, after the operator read the list
        out = admission.clear_stop(journal, self.clock(), shown["markers"])
        self.assertEqual(out, {"result": "still-stopped", "stop": True, "markers": [later]})
        self.assert_held()
        self.assertEqual(self.clear(), {"result": "ok", "stop": False, "markers": []})   # a fresh, deliberate clear

    def test_listing_removes_nothing_and_bad_confirmations_are_refused(self):
        journal = self.engine.journal
        first = self.closed()
        for _ in range(2):
            self.assertEqual(admission.clear_stop(journal, self.clock())["markers"], [first])
        for bad in ([], ["../STOP"], ["STOP"], [first + "/x"], ["1-short"]):
            out = admission.clear_stop(journal, self.clock(), bad)
            self.assertEqual((out["result"], out["reason"], out["stop"]), ("refused", "confirm", True), bad)
        self.assertEqual(admission.stop_markers(journal), [first])
        self.assert_held()

    def test_an_older_stop_file_is_honoured_and_never_removed_by_clear(self):
        journal = self.engine.journal
        self.closed()
        admission.stop_file(journal).touch(0o600)
        out = self.clear()
        self.assertEqual((out["result"], out["stop"], out["markers"]), ("still-stopped", True, []))
        self.assertTrue(admission.stop_file(journal).exists())
        self.assert_held()

    def test_an_unknown_entry_in_the_stop_folder_fails_closed(self):
        journal = self.engine.journal
        self.closed()
        self.assertEqual(self.clear()["result"], "ok")
        (admission.stop_dir(journal) / "not-a-marker").touch(0o600)
        self.assertIsNone(admission.stop_markers(journal))
        self.assertEqual(admission.clear_stop(journal, self.clock()), {"result": "refused", "reason": "stop-unreadable", "stop": True})
        self.assert_held()

    def test_put_stop_never_touches_an_existing_marker(self):
        journal = self.engine.journal
        names = [self.stop() for _ in range(5)]
        self.assertEqual(len(set(names)), 5)
        self.assertEqual(admission.stop_markers(journal), sorted(names))

    def test_close_reports_stop_only_after_checking_its_own_marker(self):
        from unittest.mock import patch
        self.open()
        journal = self.engine.journal
        real_put = admission.put_stop

        def put_then_lost(j):
            name = real_put(j)
            os.unlink(admission.stop_dir(j) / name)   # its own marker gone before the check under the lock
            real_put(j)                                 # another marker is present, but it is not close's own
            return name
        with patch.object(admission, "put_stop", put_then_lost):
            out = admission.close_session(journal, self.clock())
        self.assertEqual((out["result"], out["stop"]), ("failed", False))
        self.assertTrue(admission.stopped(journal))


class StopStorage(Admitted):
    """#695 RETURN 1: reading, putting down and clearing STOP all go through ONE private, no-follow check of `STOP.d`.
    Storage that fails it (wrong mode, a link, dangling or not, a read error, a folder swapped mid-listing) is STOPPED for
    every write and UNVERIFIED for close; open and clear-stop refuse. Scenarios from scratch/checkers/hass_695_stop_readback.py."""

    def session_closed(self):
        with self.engine.journal.locked() as db:
            return admission.session(db)["closed"]

    def refused_yes(self, code):
        with self.assertRaises(d.DraftRefused):
            self.yes(code)

    def assert_fenced(self, journal):
        self.assertTrue(admission.stopped(journal))
        self.assertIsNone(admission.stop_markers(journal))
        self.assertEqual(admission.open_session(journal, self.cfg, 10, self.clock())["result"], "refused")
        self.assertEqual(admission.clear_stop(journal, self.clock())["reason"], "stop-unreadable")
        self.assertEqual(admission.clear_stop(journal, self.clock(), ["1-00112233aabbccdd"])["reason"], "stop-unreadable")
        with self.assertRaises(d.DraftRefused):
            self.offer(self.counted())
        self.assertEqual(self.writes(), [])

    def bad_storage_close(self, spoil):
        """A session is open with a code shown; then STOP.d is spoiled. Close cannot put a marker down: it still closes the
        session row, then raises; the shown code sends nothing."""
        self.open()
        code = self.offer(self.counted())
        journal = self.engine.journal
        spoil(admission.stop_dir(journal))
        with self.assertRaises(admission.CacheUnsafe):
            admission.close_session(journal, self.clock())
        self.assertTrue(self.session_closed())
        self.refused_yes(code)
        self.assert_fenced(journal)

    def test_group_readable_stop_folder_is_stopped_and_close_unverified(self):
        self.bad_storage_close(lambda folder: folder.chmod(0o750))

    def test_dangling_link_in_place_of_the_stop_folder_is_not_absence(self):
        def dangling(folder):
            os.rmdir(folder)
            folder.symlink_to(self.state / "missing", target_is_directory=True)
        self.bad_storage_close(dangling)

    def test_link_to_a_private_folder_is_never_followed(self):
        elsewhere = self.state / "elsewhere"
        elsewhere.mkdir(0o700)
        kept = elsewhere / "1-00112233aabbccdd"
        kept.touch(0o600)

        def linked(folder):
            os.rmdir(folder)
            folder.symlink_to(elsewhere, target_is_directory=True)
        self.bad_storage_close(linked)
        self.assertEqual(sorted(os.listdir(elsewhere)), [kept.name])   # nothing put down or removed through the link

    def test_spoiled_before_any_session_open_refuses(self):
        journal = self.engine.journal
        folder = admission.stop_dir(journal)
        folder.parent.mkdir(mode=0o700, exist_ok=True)
        folder.mkdir(0o750)
        folder.chmod(0o750)
        self.assertEqual(admission.open_session(journal, self.cfg, 10, self.clock()),
                         {"result": "refused", "reason": "stop-present"})
        with self.assertRaises(admission.CacheUnsafe):
            admission.put_stop(journal)
        self.assert_fenced(journal)

    def test_open_makes_the_private_stop_folder(self):
        self.open()
        st = os.lstat(admission.stop_dir(self.engine.journal))
        self.assertEqual((oct(st.st_mode & 0o777), admission.stop_markers(self.engine.journal)), ("0o700", []))

    def test_read_error_leaves_close_unverified_and_dispatch_stopped(self):
        from unittest.mock import patch
        self.open()
        code = self.offer(self.counted())
        journal, real_listdir = self.engine.journal, admission.os.listdir

        def unreadable(path):
            if path == admission.stop_dir(journal):
                raise PermissionError("fixture: STOP folder unreadable")
            return real_listdir(path)
        with patch.object(admission.os, "listdir", unreadable):
            self.assertTrue(admission.stopped(journal))
            out = admission.close_session(journal, self.clock())
            self.assertEqual((out["result"], out["stop"], out["stopped"]), ("failed", False, True))
            self.refused_yes(code)
        self.assertEqual(self.writes(), [])
        self.assertTrue(self.session_closed())
        self.assertIn(out["marker"], admission.stop_markers(journal))   # it was put down; only the proof was missing

    def test_folder_swapped_during_the_listing_cannot_tell(self):
        from unittest.mock import patch
        self.open()
        journal, real_listdir = self.engine.journal, admission.os.listdir
        folder = admission.stop_dir(journal)

        def swapped(path):
            names = real_listdir(path)
            if path == folder:
                os.rename(folder, self.state / "old-stop")
                folder.mkdir(0o700)   # a fresh, empty private folder by the time the listing is compared
            return names
        with patch.object(admission.os, "listdir", swapped):
            self.assertIsNone(admission.stop_markers(journal))
        self.assertEqual(admission.stop_markers(journal), [])

    def test_spoiled_mid_session_sends_nothing_even_before_close(self):
        self.open()
        code = self.offer(self.counted())
        admission.stop_dir(self.engine.journal).chmod(0o750)
        self.refused_yes(code)
        self.assertFalse(self.session_closed())
        self.assertEqual(self.writes(), [])


class FakeConnection:
    """http.client.HTTPSConnection's shape: connect() (DNS/TCP/TLS), request(), getresponse(), close(); request goes to the till."""

    def __init__(self, test, on_connect):
        self.test, self.on_connect, self.sent = test, on_connect, []

    def __call__(self, host, port, timeout, context):
        self.test.assertEqual((host, port), ("apisandbox.dev.clover.com", 443))
        return self

    def connect(self):
        self.on_connect()

    def request(self, method, path, body=None, headers=None):
        self.sent.append((method, path))
        self.reply = self.test.till(Request(method, "https://apisandbox.dev.clover.com" + path, headers, body))

    def getresponse(self):
        reply = self.reply
        return type("R", (), {"status": reply.status, "headers": reply.headers, "read": lambda self, n: reply.body})()

    def close(self):
        pass


class TransportBoundary(Admitted):
    """#689's RETURN: the end/STOP must be checked AFTER connection setup, right before any write byte is handed over."""

    def transport(self, on_connect, before_connect=False):
        conn = FakeConnection(self, on_connect)
        transport = UrllibTransport(connection=conn)
        if before_connect:   # the old order (check, then connect): proves this test can tell the two apart
            real = transport.send_checked

            def early(request, before):
                before()
                return real(request, lambda: None)
            transport.send_checked = early

        class Split:   # GETs from the synthetic till; writes through the real send_checked
            def __call__(_, req):
                return self.till(req)
            send_checked = staticmethod(transport.send_checked)
        return Split(), conn

    def setUp(self):
        super().setUp()
        self.till.items["FAKEITEM00001"]["itemStock"] = {"quantity": 12, "modifiedTime": 1}
        from hass.clover.mapper import parse_item
        self.open()
        self.code = self.offer(d.build_set_stock(parse_item(self.till.items["FAKEITEM00001"]), 3, self.cfg))

    def crossing(self):
        self.clock.now += admission.ADMISSION_SECONDS   # DNS/TCP/TLS took past the approval's end

    def test_connection_setup_crossing_the_end_sends_no_byte(self):
        split, conn = self.transport(self.crossing)
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.yes(self.code, self.make(transport=split))
        self.assertEqual(conn.sent, [])
        self.assertEqual(self.till.items["FAKEITEM00001"]["itemStock"]["quantity"], 12)
        self.assertEqual(self.rows()[self.code]["status"], "failed")

    def test_stop_during_connection_setup_sends_no_byte(self):
        split, conn = self.transport(self.stop)
        with self.assertRaises(d.DraftRefused):
            self.yes(self.code, self.make(transport=split))
        self.assertEqual(conn.sent, [])

    def test_in_time_sends_once(self):
        split, conn = self.transport(lambda: None)
        self.assertEqual(self.yes(self.code, self.make(transport=split)), "applied")
        self.assertEqual(conn.sent, [("PUT", "/v3/merchants/FAKEMERCH0001/item_stocks/FAKEITEM00001")])

    def test_control_checking_before_connect_would_leak(self):
        split, conn = self.transport(self.crossing, before_connect=True)
        self.yes(self.code, self.make(transport=split))
        self.assertEqual(len(conn.sent), 1)   # the old order hands the PUT over after the end: what the real order prevents
