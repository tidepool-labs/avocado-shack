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
        admission.stop_file(self.engine.journal).touch(0o600)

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
                 (("session", "open", "--clear-stop", "--minutes", "5"), 0, {"result": "ok"})]
        for argv, want_code, want in steps:
            with self.subTest(argv=argv):
                code, out, text = self.run_cli(*argv)
                self.assertEqual(code, want_code, out)
                self.assertEqual({k: out.get(k) for k in want}, want)
                self.assertNotIn(FAKE_TOKEN, text)

    def test_read_only_block_cannot_open(self):
        code, out, _ = self.run_cli("session", "open")
        self.assertEqual((code, out["reason"]), (2, "not-live"))

    def test_refused_clear_stop_open_keeps_stop_and_the_old_session_fenced(self):
        """#691 RETURN item 3: STOP put down by hand while a session is open; `open --clear-stop` is refused and STOP stays."""
        write = self.secret_dir / "production-write.token"
        write.write_text(FAKE_TOKEN + "-WRITE\n")
        write.chmod(0o600)
        self.write_host(clover=self.block(liveApproved=True, writes=True, writeTokenFile=str(write), writeMode="live"))
        self.assertEqual(self.run_cli("session", "open")[0], 0)
        stop = self.state / "clover" / "STOP"
        stop.touch(0o600)
        code, out, _ = self.run_cli("session", "open", "--clear-stop")
        self.assertEqual((code, out["reason"]), (2, "session-open"))
        self.assertTrue(stop.exists())
        self.assertEqual({k: v for k, v in self.run_cli("session", "status")[1].items() if k in ("stop",)}, {"stop": True})
        code, out, _ = self.run_cli("session", "open", "--clear-stop", "--minutes", "0")   # refused for another reason
        self.assertEqual((code, out["reason"], stop.exists()), (2, "minutes", True))
        self.assertEqual(self.run_cli("session", "close")[0], 0)
        code, out, _ = self.run_cli("session", "open", "--clear-stop", "--minutes", "5")   # old one closed: new session, then STOP off
        self.assertEqual((code, out["result"], out["stop"], stop.exists()), (0, "ok", False, False))


class EarlierSession(Admitted):
    """#691 RETURN item 2: a draft and its code belong to the session that showed them."""

    def reopen(self):
        admission.close_session(self.engine.journal, self.clock())
        self.clock.now += 10
        return admission.open_session(self.engine.journal, self.cfg, 60, self.clock(), clear_stop=True)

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
