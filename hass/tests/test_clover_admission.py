"""CL2a-1 (part of #679; carries C-FIX #691 and C-FIX-S #693): one owner yes = one admission = one till change, only inside
an attended session that the writer's FENCE opened; the emergency STOP is never cleared by code.

Synthetic till only (hass.tests.test_clover_apply.Till), fake token files in temp folders, sockets patched. The fixture
simulates the released sender identity; real fork/stop proofs live in test_clover_sender.
Run: python3 -B -m unittest hass.tests.test_clover_admission -v
"""
import json
import os
import sqlite3
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hass import voice
from hass.clover import admission, credential, drafts as d
from hass.clover.apply import ApplyEngine
from hass.clover.chat import BundleEngine
from hass.clover.client import CloverWriteClient, Request, Response, SessionEnded
from hass.clover.config import from_settings
from hass.clover.transport import UrllibTransport
from hass.tests.test_clover_client import FAKE_TOKEN, NoNetwork
from hass.tests.test_clover_cli import CliCase
from hass.tests.test_clover_one_item import NewItemTill

IMAGE = "ab" * 32


def voiced(exc):
    """AGE-2596 (RETURN 7578421051): a refusal as the owner gets it. A broken voice rule fails here, not a substring match."""
    delivered, broken = voice.guard(voice.till(str(exc)), long_ok=True)
    if broken:
        raise AssertionError(f"voice rules broken: {broken}: {str(exc)!r}")
    return delivered


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class Admitted(NoNetwork):
    def token_settings(self):
        return {"environment": "sandbox", "tokenFile": str(self.state / "fake-read"), "writeTokenFile": str(self.token)}

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        os.chmod(self.state, 0o700)
        self.token = self.write_token("fake-write")
        self.settings = {**self.token_settings(), "merchantId": "FAKEMERCH0001", "writes": True,
                         "liveApproved": True, "writeMode": "live"}
        self.cfg = from_settings(self.settings)
        self.till, self.clock = NewItemTill(), Clock()
        ready = patch.dict(admission._SENDER, pid=os.getpid(), supervisor=os.getppid())
        ready.start()
        self.addCleanup(ready.stop)
        self.engine = self.make()
        self.assertEqual(admission.close_session(self.engine.journal, self.clock)["result"], "ok")   # installs the FENCE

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
        out = admission.open_session(self.engine.journal, self.cfg, minutes, self.clock)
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
        self.assertEqual(admission.assert_stop(self.engine.journal), {"result": "ok", "stop": "present"})

    def gate(self, name=""):
        return admission.gate_dir(self.engine.journal) / name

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


class SingleKeyTestitem(Admitted):
    def token_settings(self):
        return {"environment": "production", "tokenFile": str(self.token), "singleKeyTestitem": True}

    def setUp(self):
        super().setUp()
        self.draft = d.build_create_item("TESTITEM", 123, None, [], self.cfg, hidden=True)

    def test_shared_key_needs_scoped_attended_admission_and_exact_draft(self):
        with self.assertRaises(credential.CredentialError):
            credential.load_write_token(self.cfg)
        with self.assertRaises(SessionEnded):
            self.engine._client().write("POST", "/items", self.draft.requests[0]["json"])
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.offer(self.draft)
        self.open()
        owner = ("mike", "private")
        bundle = BundleEngine(self.state, self.cfg, self.engine.factory, mike=owner, clock=self.clock, attended=True)
        for draft in (self.counted("TESTITEM"), d.build_create_item("TESTITEM", 123, None, [], self.cfg),
                      d.build_create_item("Real item", 123, None, [], self.cfg, hidden=True),
                      replace(self.draft, site_ops=({"op": "product.set_availability"},)),
                      replace(self.draft, requests=({"method": "POST", "path": "/items", "json": {
                          **self.draft.requests[0]["json"], "hidden": False}},))):
            with self.subTest(draft=draft.kind), self.assertRaisesRegex(d.DraftRefused, "only try one hidden TESTITEM"):
                self.offer(draft, bundle)
        with self.assertRaisesRegex(d.DraftRefused, "only try one hidden TESTITEM"):
            self.offer(self.draft, bundle, image_sha256=IMAGE)
        # A waiting row cannot grant permission for a different request, even with the correct session and code.
        code = self.offer(self.draft, bundle)
        with self.engine.journal.locked() as db:
            db.execute("UPDATE changes SET draft=json_replace(draft,'$.requests[0].path','/items/FAKEITEM00001') WHERE code=?",
                       (code,))
        with patch.object(admission, "load_write_token", side_effect=AssertionError("write key loaded")):
            with self.assertRaisesRegex(d.DraftRefused, "only try one hidden TESTITEM"):
                self.yes(code, bundle)
        self.assertEqual(self.writes(), [])

    def test_shared_key_sends_one_hidden_create_and_reads_it_back(self):
        journal = self.engine.journal
        self.open()
        code, other = self.offer(self.draft), self.offer(self.draft)
        self.assertEqual(self.yes(code), "applied")
        self.assertEqual(self.writes(), [("POST", "/items")])
        self.assertTrue(self.till.items["NEWITEM"]["hidden"])
        self.assertEqual(json.loads(self.rows()[code]["result"])["result_item_id"], "NEWITEM")
        self.assertTrue(any(r.method == "GET" and "/items/NEWITEM?" in r.url for r in self.till.seen))
        with self.assertRaisesRegex(d.DraftRefused, "already attempted"):
            self.yes(other)
        admission.close_session(journal, self.clock)
        self.engine = self.make()
        self.open()
        with self.assertRaisesRegex(d.DraftRefused, "already attempted"):
            self.offer(self.draft)
        self.assertEqual(self.writes(), [("POST", "/items")])

    def test_shared_key_rechecks_for_a_hidden_duplicate_before_sending(self):
        self.open()
        code = self.offer(self.draft)
        self.till.items["FAKEITEM00001"].update(name="testitem", hidden=True)
        with self.assertRaisesRegex(d.DraftRefused, "already exists"):
            self.yes(code)
        self.assertEqual(self.writes(), [])

    def test_shared_key_refusal_never_retries(self):
        self.open()
        code = self.offer(self.draft)

        def forbidden(req):
            if req.method == "POST":
                self.till.seen.append(req)
                return Response(403, {}, b"{}")
            return self.till(req)

        with self.assertRaises(d.DraftRefused) as caught:
            self.yes(code, self.make(transport=forbidden))
        self.assertEqual(voiced(caught.exception), "Clover would not let me make the TESTITEM change. Don't send it again; "
                                                   "the key may not be allowed to change the till.")
        self.assertEqual(self.rows()[code]["status"], "failed")
        with self.assertRaises(d.DraftRefused) as caught:
            self.offer(self.draft)
        self.assertEqual(voiced(caught.exception), admission.TESTITEM_USED)
        self.assertEqual(self.writes(), [("POST", "/items")])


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
            db.execute("INSERT INTO admissions(code,session,draft_sha,admitted_at,expires,state) VALUES(?,?,?,?,?,'admitted')",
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
        self.assertEqual(admission.marker(self.engine.journal, "STOP"), "present")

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
        journal = self.engine.journal
        out = self.open(minutes=1)
        again = admission.open_session(journal, self.cfg, 120, self.clock)
        self.assertEqual(again, {"result": "refused", "reason": "session-open"})
        self.assertEqual(admission.close_session(journal, self.clock)["result"], "ok")
        self.stop()
        self.assertEqual(admission.open_session(journal, self.cfg, 5, self.clock)["reason"], "stop-present")
        for minutes in (0, 121, "5"):
            self.assertEqual(admission.open_session(journal, self.cfg, minutes, self.clock)["reason"], "minutes")
        read_only = from_settings({k: v for k, v in self.settings.items() if k != "writeMode"})
        self.assertEqual(admission.open_session(journal, read_only, 5, self.clock)["reason"], "not-live")
        self.assertNotIn(FAKE_TOKEN, json.dumps(self.rows("meta")) + json.dumps(out))

    def test_live_opening_is_refused_until_the_foreground_sender_exists(self):
        with patch.object(admission, "LIVE_SENDER_READY", False):
            self.assertEqual(admission.open_session(self.engine.journal, self.cfg, 5, self.clock),
                             {"result": "refused", "reason": "practice-only"})
        self.assertEqual(admission.marker(self.engine.journal, "FENCE"), "present")
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.offer(self.counted())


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


class EarlierSession(Admitted):
    """#691 RETURN item 2: a draft and its code belong to the session that showed them."""

    def reopen(self):
        self.assertEqual(admission.close_session(self.engine.journal, self.clock)["result"], "ok")
        self.clock.now += 10
        return admission.open_session(self.engine.journal, self.cfg, 60, self.clock)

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
        # 699 RETURN item 4: no verified receipt id -> the SKU read-back is diagnostic only: no result, no undo target.
        self.assertIsNone(json.loads(self.rows()[code]["result"] or "null"))
        with self.engine.journal.locked() as db:
            observed = json.loads(db.execute("SELECT v FROM meta WHERE k=?", ("observed:" + code,)).fetchone()[0])
        self.assertEqual(observed["item_id"], "NEWITEM")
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
        with self.assertRaises(d.DraftRefused) as caught:
            engine.undo(code, sender="mike", chat="private")
        self.assertEqual(voiced(caught.exception), "There is no till change here that I can undo.")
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
        with self.assertRaises(d.DraftRefused) as caught:
            engine.undo(code, sender="mike", chat="private")
        self.assertEqual(voiced(caught.exception), "There is no till change here that I can undo.")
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
        with self.assertRaises(d.DraftRefused) as caught:
            engine.undo(code, sender="mike", chat="private")
        self.assertEqual(voiced(caught.exception), "There is no till change here that I can undo.")
        self.assertFalse(self.till.items["FAKEITEM00001"]["hidden"])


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

    def test_session_end_equality_at_connection_sends_no_byte(self):
        """Design row 4: the session end itself (not only the approval's) refuses at equality, after connection setup."""
        admission.close_session(self.engine.journal, self.clock)
        self.open(minutes=1)
        from hass.clover.mapper import parse_item
        code = self.offer(d.build_set_stock(parse_item(self.till.items["FAKEITEM00001"]), 4, self.cfg))
        end = self.rows("meta")["session"]["v"]

        def at_end():
            self.clock.now = json.loads(end)["until"]
        split, conn = self.transport(at_end)
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.yes(code, self.make(transport=split))
        self.assertEqual(conn.sent, [])

    def test_stop_while_final_guard_checks_fence_sends_no_request(self):
        checks, connected, stop_seen = 0, False, []
        real = admission.marker

        def on_connect():
            nonlocal connected
            connected = True

        def read(journal, name):
            nonlocal checks
            if connected and name == 'FENCE':
                checks += 1
                if checks == 2:  # final check, after the durable leg count
                    self.stop()
                    stop_seen.append(True)
            return real(journal, name)

        split, connection = self.transport(on_connect)
        with patch.object(admission, 'marker', read):
            try:
                self.yes(self.code, self.make(transport=split))
            except d.DraftRefused:
                pass
        self.assertEqual(stop_seen, [True])
        self.assertEqual(real(self.engine.journal, 'STOP'), 'present')
        self.assertEqual((len(connection.sent), self.till.items['FAKEITEM00001']['itemStock']['quantity']), (0, 12))


# ---- CL2a-1: emergency STOP + writer FENCE + validated storage + pre-byte guard (design ASTRA-CLOVER-GATE-1) -------------

class StopAndFence(Admitted):
    def test_stop_is_never_cleared_by_close_or_open(self):
        journal = self.engine.journal
        self.open()
        self.stop()
        self.assertEqual(admission.close_session(journal, self.clock), {"result": "ok", "fence": "present", "stop": "present"})
        self.assertEqual(admission.open_session(journal, self.cfg, 5, self.clock), {"result": "refused", "reason": "stop-present"})
        self.assertEqual(admission.assert_stop(journal), {"result": "ok", "stop": "present"})   # create-or-keep, never replaced
        self.assertEqual(admission.marker(journal, "STOP"), "present")
        self.assertEqual(sorted(os.listdir(self.gate())), ["FENCE", "STOP"])

    def test_open_lifts_only_the_fence_and_close_puts_it_back(self):
        journal = self.engine.journal
        self.assertEqual(admission.status(journal, self.clock)["fence"], "present")
        self.open()
        self.assertEqual(os.listdir(self.gate()), [])
        self.assertEqual({k: admission.status(journal, self.clock)[k] for k in ("open", "stop", "fence")},
                         {"open": True, "stop": "absent", "fence": "absent"})
        self.assertEqual(admission.close_session(journal, self.clock)["result"], "ok")
        self.assertEqual(os.listdir(self.gate()), ["FENCE"])
        self.assertEqual(admission.status(journal, self.clock)["state"], "closed")

    def test_missing_fence_at_entry_is_a_fault_not_an_open_session(self):
        os.unlink(self.gate("FENCE"))
        self.assertEqual(admission.open_session(self.engine.journal, self.cfg, 5, self.clock),
                         {"result": "refused", "reason": "fence-not-present"})
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.offer(self.counted())

    def test_a_session_ended_by_time_needs_close_before_the_next_open(self):
        self.open(minutes=1)
        self.clock.now += 60
        self.assertEqual(admission.open_session(self.engine.journal, self.cfg, 5, self.clock)["reason"], "fence-not-present")
        self.assertEqual(admission.close_session(self.engine.journal, self.clock)["result"], "ok")
        self.open(minutes=5)

    def test_an_interrupted_opening_refences_and_revokes(self):
        """699 RETURN item 2: an interruption inside the opening puts FENCE back and revokes the row before it propagates."""
        journal = self.engine.journal
        with patch.object(admission, "_lift_fence", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                admission.open_session(journal, self.cfg, 5, self.clock)
        state = admission.status(journal, self.clock)
        self.assertEqual((state["state"], state["fence"], state["open"]), ("revoked", "present", False))
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.offer(self.counted())
        self.open()

    def test_a_crash_never_completes_an_opening(self):
        journal = self.engine.journal
        real = admission._write_session

        def dies_after(db, row):   # the process is gone: nothing after the unlink runs, not even the revoke
            if row["state"] == "revoked":
                raise SystemExit
            real(db, row)

        with patch.object(admission, "_lift_fence", side_effect=SystemExit), \
                patch.object(admission, "_write_session", dies_after), patch.object(admission, "_put", return_value=False):
            with self.assertRaises(SystemExit):
                admission.open_session(journal, self.cfg, 5, self.clock)
        self.assertEqual(admission.status(journal, self.clock)["state"], "opening")
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.offer(self.counted())
        self.assertEqual(admission.open_session(journal, self.cfg, 5, self.clock)["reason"], "unfinished-opening")
        self.assertEqual(admission.close_session(journal, self.clock)["result"], "ok")
        self.open()

    def test_close_without_a_fence_does_not_wait_on_the_journal_lock(self):
        """FENCE cannot be put down: close asserts STOP and reports fault at once, even while a change holds the lock."""
        journal = self.engine.journal
        self.open()
        held, release = threading.Event(), threading.Event()

        def holder():
            with journal.locked():
                held.set()
                release.wait(10)
        t = threading.Thread(target=holder)
        t.start()
        self.assertTrue(held.wait(5))
        try:
            real = admission._put
            with patch.object(admission, "_put", side_effect=lambda j, name: False if name == "FENCE" else real(j, name)):
                out = admission.close_session(journal, self.clock)
        finally:
            release.set()
            t.join(5)
        self.assertEqual(out, {"result": "fault", "fence": "absent", "stop": "present"})

    def test_close_reports_ok_only_from_a_read_back(self):
        self.open()
        real = admission.marker
        with patch.object(admission, "marker", side_effect=lambda j, n: None if n == "FENCE" else real(j, n)):
            self.assertEqual(admission.close_session(self.engine.journal, self.clock)["result"], "fault")


class InvalidStorage(Admitted):
    """Design row 2: any doubt about the gate folder or a marker reads as stopped - never as clear."""

    def broken(self):
        g = self.gate()

        def other_mode(mode):
            return lambda: os.chmod(g, mode)

        def swapped():
            os.rename(g, self.state / "clover" / "gate-old")
            os.mkdir(g, 0o700)

        def linked():
            os.rename(g, self.state / "clover" / "gate-real")
            os.symlink(self.state / "clover" / "gate-real", g)

        def removed():
            os.rmdir(g)

        def stray():
            (g / "note").write_text("x")

        def dangling_stop():
            os.symlink(self.state / "nowhere", g / "STOP")

        def hardlinked_stop():
            (self.state / "other").write_text("")
            os.chmod(self.state / "other", 0o600)
            os.link(self.state / "other", g / "STOP")

        def group_stop():
            (g / "STOP").write_text("")
            os.chmod(g / "STOP", 0o640)

        def alias():
            self.engine.journal.control_paths = (str(g / "site-fence"),)
        return {"mode-0750": other_mode(0o750), "mode-0500": other_mode(0o500), "mode-0755": other_mode(0o755),
                "swapped": swapped, "symlinked-folder": linked, "missing-folder": removed, "stray-entry": stray,
                "dangling-stop": dangling_stop, "hardlinked-stop": hardlinked_stop, "group-readable-stop": group_stop,
                "site-alias": alias}

    def test_each_broken_storage_admits_and_sends_nothing(self):
        from hass.clover.mapper import parse_item
        self.till.items["FAKEITEM00001"]["itemStock"] = {"quantity": 12, "modifiedTime": 1}
        for name, breaker in self.broken().items():
            with self.subTest(name):
                self.till.items["FAKEITEM00001"]["itemStock"] = {"quantity": 12, "modifiedTime": 1}
                self.engine.journal.control_paths = ()
                admission.close_session(self.engine.journal, self.clock)
                for leftover in ("gate-old", "gate-real"):
                    if (self.state / "clover" / leftover).exists():
                        os.rename(self.state / "clover" / leftover, self.state / "clover" / f"{leftover}-{name}")
                self.open()
                code = self.offer(d.build_set_stock(parse_item(self.till.items["FAKEITEM00001"]), 3, self.cfg))
                breaker()
                try:
                    with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
                        self.yes(code)
                    self.assertEqual(self.writes(), [])
                    self.assertFalse(admission.status(self.engine.journal, self.clock)["open"])
                finally:
                    self.repair(name)

    def repair(self, name):
        g = self.gate()
        self.engine.journal.control_paths = ()
        self.till.seen.clear()
        if os.path.islink(g) or not os.path.exists(g):
            if os.path.islink(g):
                os.unlink(g)
            os.mkdir(g, 0o700)
        os.chmod(g, 0o700)
        for entry in os.listdir(g):
            os.unlink(g / entry)

    def test_read_only_mount_reads_as_stopped(self):
        self.open()
        code = self.offer(self.counted())
        real = os.fstatvfs

        class RO:
            def __init__(self, st):
                self.f_flag = st.f_flag | os.ST_RDONLY
        with patch("os.fstatvfs", side_effect=lambda fd: RO(real(fd))):
            with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
                self.yes(code)
            self.assertEqual(admission.status(self.engine.journal, self.clock)["stop"], "unknown")
        self.assertEqual(self.writes(), [])

    def test_storage_broken_between_create_and_count_sends_no_count(self):
        self.open()
        code = self.offer(self.counted())
        real = self.till.__call__

        def break_after_create(req):
            out = real(req)
            if req.method == "POST":
                os.chmod(self.gate(), 0o750)
            return out
        self.assertEqual(self.yes(code, self.make(transport=break_after_create)), "uncertain")
        self.assertEqual(self.writes(), [("POST", "/items")])


class OpeningRaces(Admitted):
    """Design rows 1 and 4 at each blocking step of `open`: the opening row, the FENCE unlink and the `open` commit."""

    STEPS = ("after-opening-row", "after-fence-unlink", "after-open-commit")

    def during_open(self, step, action, minutes=10):
        journal, writes, lift = self.engine.journal, admission._write_session, admission._lift_fence
        seen = []

        def write(db, row):
            writes(db, row)
            seen.append(row["state"])
            if (step, row["state"]) in (("after-opening-row", "opening"), ("after-open-commit", "open")):
                action()

        def lifted(j):
            ok = lift(j)
            if step == "after-fence-unlink":
                action()
            return ok
        with patch.object(admission, "_write_session", write), patch.object(admission, "_lift_fence", lifted):
            out = admission.open_session(journal, self.cfg, minutes, self.clock)
        if step != "after-open-commit":   # a refused check before the commit: no `open` row was ever written
            self.assertNotIn("open", seen, step)
        return out

    def assert_refused_and_fenced(self, out, reason):
        self.assertEqual(out, {"result": "refused", "reason": reason, "fence": "present"})
        self.assertEqual(admission.marker(self.engine.journal, "FENCE"), "present")
        self.assertEqual(admission.status(self.engine.journal, self.clock)["state"], "revoked")
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.offer(self.counted())
        self.assertEqual(self.writes(), [])

    def test_stop_at_each_step_survives_and_nothing_opens(self):
        for step in self.STEPS:
            with self.subTest(step):
                out = self.during_open(step, self.stop)
                self.assert_refused_and_fenced(out, "stopped")
                self.assertEqual(admission.marker(self.engine.journal, "STOP"), "present")
                os.unlink(self.gate("STOP"))   # the test's own by-hand attended clear between subtests

    def test_session_end_equality_at_each_step_opens_nothing(self):
        for step in self.STEPS:
            with self.subTest(step):
                start = self.clock.now

                def to_end():
                    self.clock.now = start + 60
                out = self.during_open(step, to_end, minutes=1)
                self.assert_refused_and_fenced(out, "session-end")

    def test_regressing_clock_at_each_step_opens_nothing(self):
        for step in self.STEPS:
            with self.subTest(step):
                def back():
                    self.clock.now -= 1
                self.assert_refused_and_fenced(self.during_open(step, back), "clock")

    def test_fence_put_back_during_opening_wins(self):
        out = self.during_open("after-fence-unlink", lambda: admission._put(self.engine.journal, "FENCE"))
        self.assert_refused_and_fenced(out, "fence")

    def test_folder_swapped_during_opening_opens_nothing(self):
        def swap():
            g = self.gate()
            os.rename(g, self.state / "clover" / "gate-old")
            os.mkdir(g, 0o700)
        out = self.during_open("after-fence-unlink", swap)
        self.assertEqual((out["result"], out["reason"]), ("refused", "gate-storage"))
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.offer(self.counted())

    def test_refused_opening_that_cannot_refence_is_a_fault(self):
        real = admission._put

        def stop_and_break():
            self.stop()
            patcher = patch.object(admission, "_put", side_effect=lambda j, n: False if n == "FENCE" else real(j, n))
            patcher.start()
            self.addCleanup(patcher.stop)
        out = self.during_open("after-fence-unlink", stop_and_break)
        self.assertEqual(out, {"result": "fault", "reason": "stopped", "fence": "unknown"})
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.offer(self.counted())

    def test_stop_while_open_waits_for_the_lock_is_honoured(self):
        journal, held, release, out = self.engine.journal, threading.Event(), threading.Event(), []

        def holder():
            with journal.locked():
                held.set()
                release.wait(10)
        t = threading.Thread(target=holder)
        t.start()
        self.assertTrue(held.wait(5))
        opener = threading.Thread(target=lambda: out.append(admission.open_session(journal, self.cfg, 5, self.clock)))
        opener.start()
        self.stop()   # lock-free, while open waits
        release.set()
        t.join(5)
        opener.join(5)
        self.assertEqual(out, [{"result": "refused", "reason": "stop-present"}])


class PreByteGuard(Admitted):
    """Design rows 4-6 at the write itself."""

    def test_each_call_of_the_admitted_draft_is_authorized_once(self):
        from hass.clover.client import SessionEnded
        self.open()
        code = self.offer(self.counted())   # two calls: the create and its count
        with self.engine.journal.locked() as db:
            stored = db.execute("SELECT draft FROM changes WHERE code=?", (code,)).fetchone()[0]
            adm = self.engine.session.admit(db, code, stored)
            adm.spend()
            adm.check()
            adm.check()
            with self.assertRaisesRegex(SessionEnded, "no further"):
                adm.check()
            self.assertEqual(db.execute("SELECT legs FROM admissions WHERE code=?", (code,)).fetchone()[0], 2)

    def test_regressing_clock_at_the_write_sends_nothing(self):
        self.open()
        from hass.clover.mapper import parse_item
        self.till.items["FAKEITEM00001"]["itemStock"] = {"quantity": 12, "modifiedTime": 1}
        code = self.offer(d.build_set_stock(parse_item(self.till.items["FAKEITEM00001"]), 3, self.cfg))
        real = self.till.__call__

        def back(req):
            if req.method == "GET":
                self.clock.now -= 5
            return real(req)
        with self.assertRaisesRegex(d.DraftRefused, "session is not open"):
            self.yes(code, self.make(transport=back))
        self.assertEqual(self.writes(), [])

    def test_fence_put_down_mid_change_holds_the_next_call(self):
        """`close` puts FENCE down lock-free first: the in-flight change's next write sees it before any byte."""
        self.open()
        code = self.offer(self.counted())
        real = self.till.__call__

        def fence_after_create(req):
            out = real(req)
            if req.method == "POST":
                admission._put(self.engine.journal, "FENCE")
            return out
        self.assertEqual(self.yes(code, self.make(transport=fence_after_create)), "uncertain")
        self.assertEqual(self.writes(), [("POST", "/items")])


class SessionCli(CliCase):
    """The attended commands: one JSON line each, never the token."""

    def setUp(self):
        super().setUp()
        # These command/JSON tests have no supervisor. Real AF_UNIX stop is covered by test_clover_sender.
        self.enterContext(patch("hass.clover.sender.remote", return_value=None))

    def live_host(self):
        write = self.secret_dir / "production-write.token"
        write.write_text(FAKE_TOKEN + "\n")
        write.chmod(0o600)
        self.write_host(clover=self.block(liveApproved=True, writes=True, writeTokenFile=str(write), writeMode="live"))

    def test_open_is_practice_only_until_cl2a_2(self):
        self.live_host()
        self.assertEqual(self.run_cli("session", "close")[0], 0)
        code, out, _ = self.run_cli("session", "open")
        self.assertEqual((code, out), (2, {"result": "refused", "reason": "practice-only"}))
        self.assertEqual(self.run_cli("session", "status")[1]["liveSender"], False)

    def test_close_open_status_stop(self):
        self.live_host()
        steps = [(("session", "open"), 2, {"reason": "gate-storage"}),
                 (("session", "close"), 0, {"result": "ok", "fence": "present", "stop": "absent"}),
                 (("session", "open", "--minutes", "30"), 0, {"result": "ok"}),
                 (("session", "status"), 0, {"open": True, "stop": "absent", "fence": "absent", "unspent": 0}),
                 (("session", "open"), 2, {"reason": "session-open"}),
                 (("session", "stop"), 0, {"result": "ok", "stop": "present"}),
                 (("session", "status"), 0, {"open": False, "stop": "present"}),
                 (("session", "close"), 0, {"fence": "present", "stop": "present"}),
                 (("session", "open"), 2, {"reason": "stop-present"})]
        with patch.dict(admission._SENDER, pid=os.getpid(), supervisor=os.getppid()):
            for argv, want_code, want in steps:
                with self.subTest(argv=argv):
                    code, out, text = self.run_cli(*argv)
                    self.assertEqual(code, want_code, out)
                    self.assertEqual({k: out.get(k) for k in want}, want)
                    self.assertNotIn(FAKE_TOKEN, text)
        with self.assertRaises(SystemExit):   # there is no command that clears STOP
            self.run_cli("session", "clear-stop")

    def test_site_control_file_in_the_gate_folder_closes_it(self):
        self.live_host()
        self.run_cli("session", "close")
        gate = self.state / "clover" / "gate"
        from hass.clover import cli
        real = cli._setup
        with patch.object(admission, "control_paths", return_value=(str(gate / "site-fence"),)):
            code, out, _ = self.run_cli("session", "status")
        self.assertEqual((out["stop"], out["fence"]), ("unknown", "unknown"))
        self.assertIs(cli._setup, real)


# ---- #699 RETURN regressions (the Hass Sol checker's offline scripts, carried verbatim as tests) ----------------------

class OpeningDeadline(Admitted):
    def test_time_equal_to_end_during_final_storage_read_refences(self):
        real_read, real_write = admission.marker, admission._write_session
        final = False
        end = self.clock.now + 60

        def write(db, row):
            nonlocal final
            real_write(db, row)
            final = row['state'] == 'open'

        def read(journal, name):
            if final and name == 'FENCE':
                self.clock.now = end
            return real_read(journal, name)

        with patch.object(admission, 'marker', read), patch.object(admission, '_write_session', write):
            result = admission.open_session(self.engine.journal, self.cfg, 1, self.clock)
        self.assertEqual(self.clock.now, end)
        state = admission.status(self.engine.journal, self.clock)
        self.assertEqual((result['result'], state['state'], state['fence']), ('refused', 'revoked', 'present'))

    def test_interrupted_final_open_is_not_adopted_by_a_new_engine(self):
        real = admission._write_session

        def write(db, row):
            real(db, row)
            if row['state'] == 'open':
                raise KeyboardInterrupt

        with patch.object(admission, '_write_session', write), self.assertRaises(KeyboardInterrupt):
            admission.open_session(self.engine.journal, self.cfg, 1, self.clock)
        with patch.object(admission, 'LIVE_SENDER_READY', False):
            restarted = self.make()
            try:
                self.yes(self.offer(self.counted(), restarted), restarted)
            except d.DraftRefused:
                pass
        self.assertEqual(self.writes(), [])


class ReadbackAndClock(Admitted):
    def test_matching_other_creation_without_receipt_stays_diagnostic_only(self):
        self.open()
        draft = self.counted()
        unrelated = 'OTHERITEM01'

        def transport(req):
            if req.method == 'POST' and req.url.endswith('/items'):
                self.till.seen.append(req)
                # The approved POST did not create an item. An independent actor made this item after the preflight list.
                self.till.items[unrelated] = {**self.till.items['FAKEITEM00001'], 'id': unrelated,
                    'name': draft.after['name'], 'sku': draft.after['sku'], 'price': draft.after['price'],
                    'hidden': False, 'itemStock': {'quantity': 5, 'modifiedTime': 1}}
                return Response(200, {}, b'{}')
            return self.till(req)

        engine = self.make(transport=transport)
        code = self.offer(draft, engine)
        outcome = self.yes(code, engine)
        row = self.rows()[code]
        try:
            engine.undo(code, sender='mike', chat='private')
        except d.DraftRefused:
            undo = False
        else:
            undo = True
        result = json.loads(row['result'] or 'null')
        self.assertEqual(self.writes(), [('POST', '/items')])
        self.assertEqual((outcome, result and result['result_item_id'], undo), ('uncertain', None, False))

    def test_clock_rollback_between_legs_stops_dependent_count(self):
        self.open()
        code = self.offer(self.counted())
        start = self.clock.now
        get_item = False

        def transport(req):
            nonlocal get_item
            if req.method == 'GET' and req.url.endswith('/items?limit=100'):
                response = self.till(req)
                self.clock.now = start + 80
                return response
            if req.method == 'POST':
                self.clock.now = start + 80
            if req.method == 'GET' and '/items/NEWITEM' in req.url and not get_item:
                self.clock.now = start + 10
                get_item = True
            return self.till(req)

        # Advance before create's send guard and rewind only at the subsequent verification GET.
        with patch.object(admission.Admission, 'check', autospec=True, side_effect=self.advance_first_check(start)):
            self.yes(code, self.make(transport=transport))
        self.assertTrue(get_item)
        self.assertEqual(self.writes(), [('POST', '/items')])

    def advance_first_check(self, start):
        real = admission.Admission.check
        first = True

        def check(adm):
            nonlocal first
            if first:
                self.clock.now = start + 80
                first = False
            return real(adm)
        return check


# ---- CL2a-S (699-R2A): single foreground authority; the checker's #699 R1 deadline scripts carried verbatim -----------

class Deadlines(Admitted):
    def test_session_end_during_final_proof_commit_refuses_and_refences(self):
        real = admission._write_session
        seen = []

        def write(db, row):
            if row.get('proved') is True and row['state'] == 'open':
                seen.append(row['until'])
                self.clock.now = row['until']
            real(db, row)

        journal = self.engine.journal
        with patch.object(admission, '_write_session', write):
            result = admission.open_session(journal, self.cfg, 1, self.clock)
        self.assertEqual(seen, [self.clock.now])
        state = admission.status(journal, self.clock)
        self.assertEqual((result['result'], state['state'], state['fence']), ('refused', 'revoked', 'present'))

    def test_elapsed_approval_includes_token_load(self):
        mono = [100.0]
        start = self.clock.now
        real = admission.load_write_token

        def read_token(cfg):
            token = real(cfg)
            mono[0] += admission.ADMISSION_SECONDS + 1
            self.clock.now = start + 1  # wall time stepped back during preparation, never below admitted_at at a guard
            return token

        with patch.object(admission, 'time', SimpleNamespace(monotonic=lambda: mono[0])):
            self.open()
            code = self.offer(self.counted())
            with patch.object(admission, 'load_write_token', read_token):
                try:
                    self.yes(code)
                except d.DraftRefused:
                    pass
        self.assertEqual(mono[0], 221.0)
        self.assertEqual(self.writes(), [])


class SingleAuthority(Admitted):
    """Authority lives only in the memory of the process whose opening finished; the journal row is never adopted."""

    def attempt(self, engine=None):
        engine = engine or self.make()
        try:
            return self.yes(self.offer(self.counted(), engine), engine)
        except d.DraftRefused:
            return "refused"

    def test_proved_row_without_this_process_grant_authorizes_nothing(self):
        self.open()
        admission._drop()   # what a fresh process sees: the same journal, a proved open row, and no grant
        state = admission.status(self.engine.journal, self.clock)
        self.assertEqual((state["state"], state["open"], state["authority"]), ("open", False, "none"))
        self.attempt()
        self.assertEqual(self.writes(), [])

    def test_inherited_grant_in_another_pid_authorizes_nothing(self):
        self.open()
        with patch.object(admission.os, "getpid", return_value=os.getpid() + 1):   # a fork inherits memory, not authority
            self.attempt()
        self.assertEqual(self.writes(), [])

    def test_the_granting_process_still_writes(self):
        self.open()
        self.assertEqual(admission.status(self.engine.journal, self.clock)["authority"], "this-process")
        self.assertNotEqual(self.attempt(), "refused")
        self.assertIn(("POST", "/items"), self.writes())

    def test_close_ends_the_grant(self):
        self.open()
        self.assertEqual(admission.close_session(self.engine.journal, self.clock)["result"], "ok")
        self.assertEqual(admission._AUTHORITY, {})

    def test_session_monotonic_bound_reached_during_token_load_sends_nothing(self):
        mono = [500.0]
        real = admission.load_write_token

        def read_token(cfg):
            token = real(cfg)
            mono[0] += 61   # past the 1-minute session's monotonic bound; the wall clock does not move at all
            return token

        with patch.object(admission, "time", SimpleNamespace(monotonic=lambda: mono[0])):
            self.open(minutes=1)
            code = self.offer(self.counted())
            with patch.object(admission, "load_write_token", read_token):
                try:
                    self.yes(code)
                except d.DraftRefused:
                    pass
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.rows("admissions"), {})   # nothing admitted, so nothing can be spent later

    def test_monotonic_bound_starts_before_the_journal_reads(self):
        mono = [1000.0]
        real = admission.SessionGate.require_open
        calls = []

        def slow_open(gate, db):
            calls.append(1)
            if len(calls) == 1:
                mono[0] += admission.ADMISSION_SECONDS   # the first blocking read at admission entry takes the whole approval
            return real(gate, db)

        with patch.object(admission, "time", SimpleNamespace(monotonic=lambda: mono[0])):
            self.open()
            code = self.offer(self.counted())
            calls.clear()
            with patch.object(admission.SessionGate, "require_open", slow_open):
                try:
                    self.yes(code)
                except d.DraftRefused:
                    pass
        self.assertEqual(self.writes(), [])
