"""AGE-8149: the console's own small server, over a real socket on 127.0.0.1, with a synthetic till, invented owners and a temporary folder. Nothing is sent.
Run: python3 -B -m unittest hass.tests.test_console_server

Believable bugs caught: a console that opens without its switch; a text to a chat Hass does not know; a switch or a removed person that only counts after
a restart; another host name let in; a form read without a limit, or for a page that takes none; one slow visitor or a crowd that shuts the owners out;
a form that waited and still counts after its time, or after the console was switched off;
a page that waits for the text of a right password; a code in the transcript or a secret in the log; a changed schema that keeps a session alive;
an emergency switch-off that waits for the console or says it is gone while the port is still taken; a connection from another user that gets a visitor's place.
A door that listens, gives up the port when the server stops, or is counted by off --fresh; a server that mistakes its own bind for a holder.
Password forms that still make a visitor wait when turned off, or an old password code that still signs in.
"""
import errno
import http.client
import json
import logging
import os
import re
import socket
import sqlite3
import struct
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlencode

from hass import console_credentials, console_passkeys, console_server as server, console_store, console_words, conversation, editor, voice
from hass.clover import console_copy
from hass.owner_dashboard import signin, views
from hass.tests.owner_dashboard_fixtures import IDENTITY, NOW, every_status_rows, till_state
from hass.tests.test_console_passkeys import Phone

MIKE, GRAHAM = "iMessage;-;mike@shop.example", "iMessage;-;graham@shop.example"
HOST, PASSWORD = "shop.example", "plum jam on rye bread"
BLOCK = {"on": True, "site": f"https://{HOST}", "port": 8471, "people": {"mike": MIKE, "graham": GRAHAM}, "passwords": True}
NO_PASSWORDS = {k: v for k, v in BLOCK.items() if k != "passwords"}
FORM = {"Content-Type": server.FORM, "Origin": BLOCK["site"]}


class Case(unittest.TestCase):
    def setUp(self):
        context = till_state((NOW, every_status_rows()))
        self.state = Path(context.__enter__())
        self.addCleanup(context.__exit__, None, None, None)
        with closing(sqlite3.connect(self.state / "conversation.sqlite3")) as db:
            db.executescript(conversation.SCHEMA)
        self.set(BLOCK)
        console_copy.refresh(self.state, wrote=True)

    def set(self, block, **more):
        settings = {"ownerSenders": ["mike@shop.example"], "ownerChats": [MIKE], "approvalTtlSeconds": 900,
                    "gSenders": ["graham@shop.example"], "gChat": GRAHAM, **({} if block is None else {"console": block}), **more}
        (self.state / "config.json").write_text(json.dumps({"settings": settings}))


class Settings(Case):
    def test_it_is_off_unless_everything_is_right(self):
        for block, passwords in ((NO_PASSWORDS, False), ({**BLOCK, "passwords": False}, False), (BLOCK, True)):
            self.set(block)
            self.assertEqual(server.settings(self.state), (BLOCK["site"], 8471, BLOCK["people"], passwords))
        for why, block in (("off", None), ("off", {**BLOCK, "on": "true"}), ("off", {**BLOCK, "on": 1}), ("off", [BLOCK]), ("console", {**BLOCK, "owners": []}),
                           ("console", {k: v for k, v in BLOCK.items() if k != "people"}), ("site", {**BLOCK, "site": "http://shop.example"}), ("site", {**BLOCK, "site": 7}),
                           ("port", {**BLOCK, "port": "8471"}), ("port", {**BLOCK, "port": True}), ("port", {**BLOCK, "port": 80}), ("people", {**BLOCK, "people": {}}),
                           ("people", {**BLOCK, "people": {"mike": "iMessage;-;stranger@shop.example"}}), ("people", {**BLOCK, "people": {"Mike": MIKE}}),
                           ("people", {**BLOCK, "people": {"mike": MIKE, "graham": MIKE}}), ("people", {**BLOCK, "people": {"mike": [MIKE]}})):
            with self.subTest(why=why, block=block):
                self.set(block)
                with self.assertRaises(server.Off) as caught:
                    server.settings(self.state)
                self.assertEqual(str(caught.exception), why)
        self.set(BLOCK, ownerChats=["not a chat"])
        self.assertRaises(server.Off, server.settings, self.state)
        (self.state / "config.json").unlink()
        self.assertRaises(server.Off, server.settings, self.state)

    def test_only_json_booleans_are_accepted_for_passwords(self):
        for value in (None, 0, 1, "true", "false", [], {}):
            with self.subTest(value=value):
                self.set({**BLOCK, "passwords": value})
                with self.assertRaisesRegex(server.Off, "^passwords$"):
                    server.settings(self.state)


class PeerTable(unittest.TestCase):
    def test_both_addresses_and_ports_and_one_live_owner(self):
        head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        peer, local = ("127.0.0.2", 0xABCD), ("127.0.0.1", 0x2117)

        def row(client="0200007F:ABCD", server_end="0100007F:2117", uid: int | str = 1234, inode=8765):
            return f"   9: {client} {server_end} 01 00000000:00000000 00:00000000 00000000  {uid} 0 {inode} 1 0000000000000000   \n"

        good = row()
        for why, text, allowed in (("ours", good, True), ("other user", row(uid=4321), False), ("no live owner", row(uid=1234, inode=0), False),
                                   ("other client address", row(client="0300007F:ABCD"), False), ("other local address", row(server_end="0300007F:2117"), False),
                                   ("other client port", row(client="0200007F:ABCE"), False), ("other local port", row(server_end="0100007F:2118"), False),
                                   ("network byte order", row(client="7F000002:ABCD"), False), ("server end first", row("0100007F:2117", "0200007F:ABCD"), False),
                                   ("no row", "", False), ("two rows", good + row(uid=4321), False), ("other owner first", row(uid=4321) + good, False),
                                   ("broken uid", row(uid="?"), False), ("broken line after match", good + "broken\n", False), ("cut off", good.rstrip(), False),
                                   ("long table", row(client="0300007F:ABCD") * 1500 + good, True)):
            with self.subTest(why):
                self.assertIs(server._own_peer(StringIO(head + text), peer, local, 1234), allowed)
        self.assertFalse(server._own_peer(StringIO(good), peer, local, 1234))

    def test_closing_the_server_closes_its_table(self):
        with server._bound(0) as door, server.Server(door.getsockname()[1], None) as one:
            fd = one._peer_table
            assert fd is not None
            os.fstat(fd)
        with self.assertRaises(OSError):
            os.fstat(fd)
        one.server_close()


class OverTheSocket(Case):
    def setUp(self):
        super().setUp()
        cheap = mock.patch.dict(console_credentials.COST, n=2)
        cheap.start()
        self.addCleanup(cheap.stop)
        quick = mock.patch.object(server, "ANSWER", 0)   # no waiting in the tests that are not about it
        quick.start()
        self.addCleanup(quick.stop)
        door = self.enterContext(server._bound(0))
        self.server = server.Server(door.getsockname()[1], server.Console(self.state, IDENTITY, self.tell, lambda: NOW))
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.store = console_passkeys.Passkeys(self.state, BLOCK["site"])

    def ask(self, method, path, body=None, headers=(), host=HOST):
        """(status, headers, body) of one request."""
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=20)) as conn:
            conn.putrequest(method, path, skip_host=True)
            for name, value in ((("Host", host),) if host else ()) + tuple(dict(headers).items()):
                conn.putheader(name, value)
            if isinstance(body, bytes) and "Content-Length" not in dict(headers) and "Transfer-Encoding" not in dict(headers):
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            got = conn.getresponse()
            return got.status, got.msg, got.read()

    def post(self, path, headers=(), **form):
        return self.ask("POST", path, urlencode(form).encode(), {**FORM, **dict(headers)})

    @staticmethod
    def cookies(got):
        return {"Cookie": "; ".join(c.split(";")[0] for c in got[1].get_all("Set-Cookie") or [] if "Max-Age=0" not in c)}

    def phone(self, who=MIKE):
        got = self.post("/admin/sign-in", t=self.store.new_link(who, NOW))
        self.assertEqual((got[0], got[1]["Location"]), (303, "account"))
        return self.cookies(got)

    def tell(self, *text, **more):
        console_words.drop(self.state, *text, **more)

    def collect(self):
        """As Hass does before he sends."""
        with closing(sqlite3.connect(self.state / "conversation.sqlite3", isolation_level=None)) as db:
            console_words.collect(SimpleNamespace(db=db, sdir=self.state, _now=lambda: NOW))

    def outbox(self):
        self.collect()
        with closing(sqlite3.connect(self.state / "conversation.sqlite3")) as db:
            return db.execute("SELECT chat, text, attachments, sent_at FROM outbox ORDER BY id").fetchall()

    def test_another_user_gets_no_place_or_byte_and_the_log_is_quiet(self):
        address = "127.0.0.1", self.server.server_address[1]
        with self.assertLogs(server.LOG, "WARNING") as log, mock.patch.object(self.server, "_uid", self.server._uid + 1), \
                mock.patch.object(self.server._places, "acquire", wraps=self.server._places.acquire) as place:
            for _ in range(4):
                with socket.create_connection(address, timeout=5) as stranger:
                    self.assertEqual(stranger.recv(1), b"")   # not even a request was needed to close it
            place.assert_not_called()
        self.assertEqual(log.output, ["WARNING:hass.console:local connection refused"])
        self.assertEqual(self.ask("GET", "/admin/sign-in")[0], 200)
        self.server._peer_warning -= 60
        with self.assertLogs(server.LOG, "WARNING") as later, mock.patch.object(self.server, "_uid", self.server._uid + 1):
            with socket.create_connection(address, timeout=5) as stranger:
                self.assertEqual(stranger.recv(1), b"")
        self.assertEqual(later.output, log.output)

    def test_a_bad_table_gets_one_fresh_read(self):
        real, first = server._own_peer, True
        address = "127.0.0.1", self.server.server_address[1]

        def changed(table, *args):
            nonlocal first
            if first:
                first = False
                table.read()   # a scan missed the socket; leave the fd at EOF
                return False
            return real(table, *args)

        with mock.patch.object(server, "_own_peer", side_effect=changed) as scan:
            self.assertEqual(self.ask("GET", "/admin/sign-in")[0], 200)
            self.assertEqual(scan.call_count, 2)
        with self.assertLogs(server.LOG, "WARNING"), mock.patch.object(server, "_own_peer", side_effect=OSError("read failed")) as scan:
            with socket.create_connection(address, timeout=5) as stranger:
                self.assertEqual(stranger.recv(1), b"")
            self.assertEqual(scan.call_count, 2)

    def test_from_the_link_to_the_numbers_and_with_a_password_on_another_device(self):
        phone = self.phone()
        status, headers, page = self.ask("GET", "/admin/", headers=phone)
        self.assertEqual((status, headers["Content-Length"]), (200, str(len(page))))
        self.assertIn(b"Fixture Zero", page)
        self.assertIn(b'<a href="account">', page)
        self.assertIn(b"How you sign in, Mike", self.ask("GET", "/admin/account", headers=phone)[2])
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertEqual(self.ask("GET", "/admin/inventory?q=Fixture+Six&period=today", headers=phone)[0], 200)
        self.assertEqual(self.ask("HEAD", "/admin/", headers=phone)[::2], (200, b""))
        self.assertEqual(self.post("/admin/new-password", phone, password=PASSWORD)[0], 303)
        asked = self.post("/admin/password", name="Mike", password=PASSWORD)
        self.assertEqual((asked[0], asked[1]["Location"]), (303, "code"))
        (_, changed, _, _), (chat, words, attachments, sent) = self.outbox()
        self.assertIn("password", changed)
        self.assertEqual((chat, attachments, sent), (MIKE, "[]", None))
        code = re.search(r"is ([0-9]{6})\.", words)[1]
        inside = self.post("/admin/code", self.cookies(asked), code=code)
        self.assertEqual((inside[0], inside[1]["Location"]), (303, "./"))
        self.assertEqual(self.ask("GET", "/admin/", headers=self.cookies(inside))[0], 200)
        for _, text, _, _ in self.outbox():
            self.assertEqual((voice.check(text, ids_ok=True), voice.plain(text)), ([], text))   # it goes out as written
        self.assertEqual([p.name for p in self.state.iterdir() if "transcript" in p.name], [])

    def test_every_number_page_has_what_it_reads(self):
        """Also a page that is new: one that needs the history of the counts must be named in console_server.py, else it fails here and not on the owner's phone."""
        phone = self.phone()
        key = re.search(rb'item\?[^"]*key=([^"&]+)', self.ask("GET", "/admin/inventory", headers=phone)[2])
        assert key is not None
        for path in views.ROUTES:
            with self.subTest(path):
                self.assertEqual(self.ask("GET", f"/admin{path}" + (f"?key={key[1].decode()}" if path == "/item" else ""), headers=phone)[0], 200)
        source = views.ConsoleTillSource(self.state, IDENTITY, history=False)
        self.assertRaises(LookupError, source.moves, source.snapshot(NOW), NOW, "today")

    def test_a_wrong_password_texts_nobody_and_looks_the_same(self):
        self.post("/admin/new-password", self.phone(), password=PASSWORD)
        before = len(self.outbox())
        answers = [self.post("/admin/password", name=name, password=word) for name, word in (("mike", PASSWORD), ("mike", "wrong guess here"), ("nobody", PASSWORD))]
        seen = {(a[0], a[1]["Location"], a[2], re.sub(r"=[^;]+", "=", a[1]["Set-Cookie"], count=1)) for a in answers}
        self.assertEqual(len(seen), 1, seen)
        self.assertEqual(len(self.outbox()), before + 1)

    def test_password_pages_are_absent_before_reading_or_waiting_when_disabled(self):
        phone = self.phone()
        pages = (("/admin/sign-in", {}, b'action="password"', b'action="passkey"'),
                 ("/admin/account", phone, b'action="new-password"', b'action="new-passkey"'))
        for path, headers, hidden, _ in pages:
            self.assertIn(hidden, self.ask("GET", path, headers=headers)[2])
        for block in (NO_PASSWORDS, {**BLOCK, "passwords": False}):
            self.set(block)
            for path, headers, hidden, kept in pages:
                status, _, page = self.ask("GET", path, headers=headers)
                self.assertEqual(status, 200)
                self.assertNotIn(hidden, page)
                self.assertIn(kept, page)
            with mock.patch.object(server.Handler, "_form") as read, mock.patch.object(server, "_turn") as turn, \
                    mock.patch.object(self.server.console._at_once, "acquire") as place, mock.patch.object(self.server.console, "_may_try") as counted, \
                    mock.patch.object(console_credentials, "_slow") as slow:
                for path in ("/admin/password", "/admin/new-password"):
                    for method, body in (("GET", None), ("HEAD", None), ("POST", b"\xff")):
                        status, headers, page = self.ask(method, path + "?bad=%ff", body, phone)
                        self.assertEqual((status, page, headers["Set-Cookie"]), (404, b"" if method == "HEAD" else views.NOT_FOUND.body, None))
                for action in (read, turn, place, counted, slow):
                    action.assert_not_called()

    def test_an_old_password_code_cannot_sign_in_while_disabled_and_the_password_stays(self):
        phone = self.phone()
        self.assertEqual(self.post("/admin/new-password", phone, password=PASSWORD)[0], 303)
        asked = self.post("/admin/password", name="Mike", password=PASSWORD)
        self.assertEqual(asked[1]["Location"], "code")
        waiting = self.cookies(asked)
        code = re.search(r"is ([0-9]{6})\.", self.outbox()[-1][1])
        assert code is not None
        with closing(sqlite3.connect(self.store._path)) as db:
            password = db.execute("SELECT * FROM passwords").fetchall()
            pending = db.execute("SELECT * FROM codes").fetchall()
            self.set(NO_PASSWORDS)
            for cookie in (waiting, {"Cookie": waiting["Cookie"].replace(signin.WAITING + "=", signin.WAITING + "=passkey.")}):
                got = self.post("/admin/code", cookie, code=code[1])
                self.assertEqual((got[0], got[1]["Set-Cookie"]), (403, None))
            self.assertEqual(db.execute("SELECT * FROM codes").fetchall(), pending)
            self.assertEqual(db.execute("SELECT * FROM passwords").fetchall(), password)
            self.assertTrue(password and pending)
        self.assertEqual(self.post("/admin/password", name="Mike", password=PASSWORD)[0], 404)
        self.assertEqual(self.post("/admin/new-password", phone, password="buttered crumpets")[0], 404)
        self.set(BLOCK)
        self.assertEqual(self.post("/admin/password", name="Mike", password=PASSWORD)[0], 303)
        self.assertEqual(len(self.outbox()), 3)   # the changed password and the two enabled requests for a code

    def test_switching_off_or_taking_a_person_out_works_at_once(self):
        mike, graham = self.phone(), self.phone(GRAHAM)
        self.set({**BLOCK, "people": {"graham": GRAHAM}})
        self.assertEqual([self.ask("GET", "/admin/", headers=h)[0] for h in (mike, graham)], [303, 200])
        self.set({**BLOCK, "on": False})
        for path in ("/admin", "/admin/", "/admin/sign-in", "/"):
            status, headers, page = self.ask("GET", path, headers=graham)
            self.assertEqual((status, page, headers["Location"]), (403, views.DENIED.body, None))

    def test_the_store_hears_who_is_allowed_now(self):
        """Taken out by hand, so nothing of his was ended: his link makes no session for the day he is back."""
        link = self.store.new_link(MIKE, NOW)
        self.set({**BLOCK, "people": {"graham": GRAHAM}})
        self.assertEqual(self.post("/admin/sign-in", t=link)[0], 403)
        self.set(BLOCK)
        self.assertEqual(self.post("/admin/sign-in", t=link)[0], 303)

    def test_only_the_sites_own_name_and_only_under_admin(self):
        phone = self.phone()
        for host in ("evil.example", "127.0.0.1", f"{HOST}.evil.example", f"{HOST}:8471", None):
            with self.subTest(host=host):
                self.assertEqual(self.ask("GET", "/admin/", headers=phone, host=host)[::2], (403, views.DENIED.body))
        self.assertEqual(self.ask("GET", "/admin/", headers=phone, host="Shop.Example")[0], 200)
        for path, status, where in (("/admin", 308, "/admin/"), ("/admin?t=x", 308, "/admin/"), ("/", 404, None), ("/administrator", 404, None), ("/inventory", 404, None),
                                    ("//evil.example/admin/", 404, None), ("/admin/../admin/", 404, None), ("/admin/sign%2Din", 404, None), (f"http://{HOST}/admin/", 404, None)):
            with self.subTest(path=path):
                got = self.ask("GET", path, headers=phone)
                self.assertEqual((got[0], got[1]["Location"]), (status, where))

    def test_what_is_no_form_of_ours(self):
        link = self.store.new_link(MIKE, NOW)
        good = urlencode({"t": link}).encode()
        for why, body, headers in (("too long", b"t=" + b"x" * server.MAX_FORM, FORM), ("says it is long", b"", {**FORM, "Content-Length": "999999"}),
                                   ("no length", None, FORM), ("odd length", good, {**FORM, "Content-Length": "+5"}), ("another type", good, {**FORM, "Content-Type": "application/json"}), ("packed", good, {**FORM, "Content-Encoding": "gzip"}),
                                   ("in no pieces", good, {**FORM, "Transfer-Encoding": "", "Content-Length": str(len(good))}), ("two types", good, {**FORM, "content-type": server.FORM}),
                                   ("in pieces", b"0\r\n\r\n", {**FORM, "Transfer-Encoding": "chunked"}), ("too many fields", b"&".join([good] * 20), FORM),
                                   ("no text", b"t=%ff%fe", FORM), ("no ascii", b"t=\xff", FORM), ("from another page", good, {**FORM, "Sec-Fetch-Site": "cross-site"}),
                                   ("an old browser on another page", good, {**FORM, "Origin": "https://evil.example"}), ("from nowhere", good, {"Content-Type": server.FORM})):
            with self.subTest(why):
                self.assertEqual(self.ask("POST", "/admin/sign-in", body, headers)[::2], (400, views.BAD_REQUEST.body))
        self.assertEqual(self.ask("GET", "/admin/sign-in?" + "&".join(["t=x"] * 20))[0], 400)
        self.assertEqual(self.ask("BREW", "/admin/<b>canary")[::2], (400, views.BAD_REQUEST.body))
        self.assertEqual(self.ask("POST", "/admin/account", None, {**FORM, "Content-Length": "30000"})[0], 404)   # answered, not waited for
        self.assertEqual(self.post("/admin/sign-in", t=link)[0], 303)   # none of them used the link up

    def test_a_crowd_is_hung_up_on_and_a_place_comes_back(self):
        port = self.server.server_address[1]
        idle = [socket.create_connection(("127.0.0.1", port), timeout=20) for _ in range(server.VISITORS)]
        try:
            deadline = time.monotonic() + 20
            while self.server._places._value and time.monotonic() < deadline:
                time.sleep(0.01)
            with self.assertRaises((ConnectionError, http.client.HTTPException)):
                self.ask("GET", "/admin/sign-in")
        finally:
            for one in idle:
                one.close()
        while self.server._places._value < server.VISITORS and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.ask("GET", "/admin/sign-in")[0], 200)
        with mock.patch.object(server.Handler, "timeout", 0.05):   # a visitor who says nothing
            with socket.create_connection(("127.0.0.1", port), timeout=20) as slow:
                self.assertEqual(slow.recv(10), b"")

    def test_a_visitor_who_only_trickles_is_hung_up_on(self):
        link = self.store.new_link(MIKE, NOW)
        form = urlencode({"t": link}).encode()
        head = f"POST /admin/sign-in HTTP/1.1\r\nHost: {HOST}\r\nContent-Type: {server.FORM}\r\nContent-Length: {len(form) + 5000}\r\n".encode()
        for why, start in (("headers", head), ("form", head + b"\r\n" + form)):
            with self.subTest(why), mock.patch.object(server, "SECONDS", 0.4), socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=20) as slow:
                slow.sendall(start)
                began = time.monotonic()
                with self.assertRaises(OSError):
                    while time.monotonic() - began < 15:   # always something new, long before a read runs out of time
                        slow.sendall(b"x")
                        time.sleep(0.02)
        deadline = time.monotonic() + 20
        while self.server._places._value < server.VISITORS and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.server._places._value, server.VISITORS)
        self.assertEqual(self.post("/admin/sign-in", t=link)[0], 303)   # the half form did not use it up

    def places_back(self):
        """Seconds until every place is free again."""
        began = time.monotonic()
        while self.server._places._value < server.VISITORS and time.monotonic() - began < 30:
            time.sleep(0.01)
        self.assertEqual(self.server._places._value, server.VISITORS)
        return time.monotonic() - began

    def lines(self):
        """Where a form waits for its turn: the passwords in one of their own."""
        return self.server.console._forms, self.server.console._passwords

    def test_forms_that_wait_too_long_do_nothing_and_give_their_places_back(self):
        """Another process keeps the sign-in file, or the form before keeps its turn: every visitor's time ends there too, and later nothing of his happens."""
        self.post("/admin/new-password", self.phone(), password=PASSWORD)
        link, texts = self.store.new_link(MIKE, NOW), len(self.outbox())
        with closing(sqlite3.connect(self.store._path, isolation_level=None)) as busy:
            for why in ("file", "turn"):
                with self.subTest(why):
                    busy.execute("BEGIN EXCLUSIVE") if why == "file" else [line.acquire() for line in self.lines()]
                    ended = []

                    def visit(path, form):
                        try:
                            ended.append(self.post(path, **form)[0])
                        except (OSError, http.client.HTTPException):
                            ended.append("hung up")
                    with mock.patch.object(server, "SECONDS", 1):
                        visits = [threading.Thread(target=visit, args=a) for a in [("/admin/sign-in", {"t": link}), ("/admin/password", {"name": "mike", "password": PASSWORD})] * 3]
                        for one in visits:
                            one.start()
                        for one in visits:
                            one.join()
                    self.places_back()   # while it is still kept
                    busy.execute("COMMIT") if why == "file" else [line.release() for line in self.lines()]
                    self.assertEqual(len(ended), 6)
                    self.assertNotIn(303, ended)
                    self.assertEqual(len(self.outbox()), texts)
        self.assertEqual(self.post("/admin/sign-in", t=link)[0], 303)   # nobody used it up

    def test_what_is_too_late_or_no_longer_allowed_is_not_kept(self):
        """The time ends, or the settings change, inside the very step that spends a link or makes a code."""
        self.post("/admin/new-password", self.phone(), password=PASSWORD)
        for end in (TimeoutError, server.Off):
            answers = iter([5, end()])   # before the wait for the file; right before it is kept

            def left():
                got = next(answers)   # noqa: B023
                if isinstance(got, Exception):
                    raise got
                return got
            link = self.store.new_link(MIKE, NOW)
            with self.subTest(end.__name__), self.assertRaises(end):
                console_passkeys.Passkeys(self.state, BLOCK["site"], left).redeem(link, NOW)
            self.assertIsNotNone(self.store.redeem(link, NOW))

    def test_switched_off_or_taken_out_while_a_form_waits(self):
        phone = self.phone()
        self.post("/admin/new-password", phone, password=PASSWORD)
        texts, real, front, link = len(self.outbox()), server.settings, server.signin.front, self.store.new_link(MIKE, NOW)
        for change in ({"on": False}, {"people": {"graham": GRAHAM}}, {"passwords": False}):
            for path, form in (("/admin/sign-in", None), ("/admin/password", {"name": "mike", "password": PASSWORD})):
                if "passwords" in change and path != "/admin/password":
                    continue
                for when in ("in the queue", "after his turn came"):
                    with self.subTest(change=change, path=path, when=when):
                        self.set(BLOCK)
                        read, answers = threading.Event(), []

                        def seen(state):
                            got = real(state)
                            read.set()   # noqa: B023
                            return got

                        def late(*args, **more):
                            self.set({**BLOCK, **change})   # noqa: B023
                            return front(*args, **more)
                        one = threading.Thread(target=lambda: answers.append(self.post(path, **(form or {"t": link}))))   # noqa: B023
                        if when == "in the queue":
                            with self.lines()[0], self.lines()[1], mock.patch.object(server, "settings", seen):
                                one.start()
                                self.assertTrue(read.wait(20))
                                self.set({**BLOCK, **change})
                            one.join()
                        else:
                            with mock.patch.object(server.signin, "front", late):
                                one.start()
                                one.join()
                        self.assertEqual((answers[0][0], answers[0][2]), (server.views.DENIED.status, server.views.DENIED.body))
                        self.assertIsNone(answers[0][1]["Set-Cookie"])
                        self.assertEqual(len(self.outbox()), texts)
        self.assertIsNotNone(self.store.redeem(link, NOW))   # none of them used it up

    def test_somebody_reads_the_file_while_it_is_switched_off(self):
        """A reader keeps the sign-in file, the form waits for him, the settings change, he lets go: nothing is kept."""
        self.post("/admin/new-password", self.phone(), password=PASSWORD)
        texts, link = len(self.outbox()), self.store.new_link(MIKE, NOW)
        forms = (("/admin/sign-in", {"t": link}), ("/admin/password", {"name": "mike", "password": PASSWORD}))
        for change in ({"on": False}, {"people": {"graham": GRAHAM}}):
            for path, form in forms:
                with self.subTest(change=change, path=path):
                    self.set(BLOCK)
                    answers = []
                    one = threading.Thread(target=lambda: answers.append(self.post(path, **form)))   # noqa: B023
                    with closing(sqlite3.connect(self.store._path, isolation_level=None)) as reader, closing(sqlite3.connect(self.store._path, isolation_level=None, timeout=0)) as probe:
                        reader.execute("BEGIN")
                        before = reader.execute("SELECT (SELECT count(*) FROM sessions), (SELECT count(*) FROM codes), (SELECT count(*) FROM links WHERE used=0)").fetchone()
                        one.start()
                        began = time.monotonic()
                        while time.monotonic() - began < 10:   # until the form has its hand on the file
                            try:
                                probe.execute("BEGIN IMMEDIATE")
                                probe.execute("ROLLBACK")
                            except sqlite3.OperationalError:
                                break
                            time.sleep(0.01)
                        else:
                            self.fail("the form never came to the file")
                        time.sleep(0.3)   # as far as it gets while somebody reads
                        self.set({**BLOCK, **change})
                        reader.execute("COMMIT")
                        one.join()
                        after = reader.execute("SELECT (SELECT count(*) FROM sessions), (SELECT count(*) FROM codes), (SELECT count(*) FROM links WHERE used=0)").fetchone()
                    self.assertEqual((answers[0][0], answers[0][2], after), (server.views.DENIED.status, server.views.DENIED.body, before))
                    self.assertEqual(len(self.outbox()), texts)
        self.assertIsNotNone(self.store.redeem(link, NOW))

    def test_switched_off_between_the_last_look_and_the_write(self):
        """A form is stopped right after its last look at the settings, before it is kept. `off` and `out` wait for it, and then nothing of it is left."""
        self.post("/admin/new-password", self.phone(), password=PASSWORD)
        real = server.settings
        for name in (None, "mike"):
            for path in ("/admin/sign-in", "/admin/password"):
                with self.subTest(name=name, path=path):
                    self.set(BLOCK)
                    form = {"t": self.store.new_link(MIKE, NOW)} if path == "/admin/sign-in" else {"name": "mike", "password": PASSWORD}
                    looked, go, answers, ended = threading.Event(), threading.Event(), [], []

                    def last_look(state):
                        got = real(state)
                        with closing(sqlite3.connect(self.store._path, isolation_level=None, timeout=0)) as probe:
                            try:
                                probe.execute("BEGIN IMMEDIATE")
                                probe.execute("ROLLBACK")
                            except sqlite3.OperationalError:   # the form is alone with the file, so this look is the one before COMMIT
                                looked.set()   # noqa: B023
                                go.wait(20)   # noqa: B023
                        return got
                    one = threading.Thread(target=lambda: answers.append(self.post(path, **form)))   # noqa: B023
                    off = threading.Thread(target=lambda: ended.append(server.shut(self.state, name)))   # noqa: B023
                    with mock.patch.object(server, "settings", last_look):
                        one.start()
                        self.assertTrue(looked.wait(20))
                        with mock.patch.object(server, "settings", real):
                            off.start()
                            off.join(0.4)
                            self.assertEqual((ended, real(self.state)[2]), ([], BLOCK["people"]))   # it waits: nothing is changed yet
                        go.set()
                        one.join()
                    off.join()
                    self.assertEqual(len(ended), 1)
                    with closing(sqlite3.connect(self.store._path)) as db:
                        left = [db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("sessions", "devices", "links WHERE used=0", "codes WHERE used=0")]
                    self.assertEqual(left, [0, 0, 0, 0])
                    if name is None:
                        self.assertRaises(server.Off, server.settings, self.state)
                    else:
                        self.assertEqual(server.settings(self.state)[2], {"graham": GRAHAM})
                    self.set(BLOCK)   # on again: what the form got opens nothing
                    self.assertEqual(self.ask("GET", "/admin/", headers=self.cookies(answers[0]))[0], 303)

    def test_two_sign_ins_at_once_the_last_text_has_the_code_that_works(self):
        self.post("/admin/new-password", self.phone(), password=PASSWORD)
        real, calls, told = console_passkeys.Passkeys.password, [], threading.Event()

        def password(store, *args):
            got = real(store, *args)
            calls.append(got)
            if len(calls) == 1:   # the first code is made; now the second visitor may overtake, if anything lets him
                second.start()
                told.wait(1)
            return got

        def tell(*text, **more):
            self.tell(*text, **more)
            if len(calls) == 2:
                told.set()

        answers = []
        second = threading.Thread(target=lambda: answers.append(self.post("/admin/password", name="mike", password=PASSWORD)))
        with mock.patch.object(console_passkeys.Passkeys, "password", password), mock.patch.object(self.server.console, "tell", tell):
            self.post("/admin/password", name="mike", password=PASSWORD)
            second.join()
        code = re.search(r"is ([0-9]{6})\.", self.outbox()[-1][1])[1]
        self.assertEqual(code, calls[1].code)
        self.assertEqual(self.post("/admin/code", self.cookies(answers[0]), code=code)[0], 303)

    def test_the_last_text_has_the_code_that_works_whichever_way_it_was_asked_for(self):
        """A password and a passkey on a new device at the same moment. They wait in different lines, so only the store can keep code and text together."""
        phone, session = Phone(origin=BLOCK["site"]), self.store.redeem(self.store.new_link(MIKE, NOW), NOW)[0]
        self.assertTrue(self.store.add(session, *phone.make(self.store.new_passkey(session, NOW)[0]), NOW))
        self.store.set_password(session, PASSWORD, NOW)
        passkey = {k: console_passkeys._b64(v) for k, v in zip(("id", "client", "data", "signature"), phone.answer(self.store.challenge(NOW)))}
        ways = {"password": ("/admin/password", {"name": "mike", "password": PASSWORD}), "passkey": ("/admin/passkey", passkey)}
        real = self.tell
        for first, second in (("password", "passkey"), ("passkey", "password")):
            with self.subTest(first=first):
                answers, overtaken, told = [], threading.Event(), []

                def ask(way):
                    path, form = ways[way]
                    answers.append((way, self.post(path, **form)))   # noqa: B023
                other = threading.Thread(target=ask, args=(second,))

                def tell(*text, **more):
                    told.append(text)   # noqa: B023
                    if len(told) == 1:   # noqa: B023 - the first code is kept and its text not yet on its way: now the other one may overtake, if anything lets him
                        other.start()   # noqa: B023
                        overtaken.wait(1)   # noqa: B023
                        real(*text, **more)
                    else:
                        real(*text, **more)
                        overtaken.set()   # noqa: B023
                with mock.patch.object(self.server.console, "tell", tell):
                    ask(first)
                    other.join()
                code = re.search(r"is ([0-9]{6})\.", self.outbox()[-1][1])[1]
                got = dict(answers)
                self.assertEqual((len(told), got[first][0], got[second][0]), (2, 303, 303))
                self.assertEqual(self.post("/admin/code", self.cookies(got[second]), code=code)[1]["Location"], "./")
            passkey.update({k: console_passkeys._b64(v) for k, v in zip(("id", "client", "data", "signature"), phone.answer(self.store.challenge(NOW)))})   # each works once

    def test_the_time_of_an_answer_says_nothing(self):
        """No such name, a wrong password, a right one, a locked one: each answer comes at a full ANSWER after its turn began."""
        self.post("/admin/new-password", self.phone(), password=PASSWORD)
        real, waits, work = time.sleep, [], iter((0.0, 0.05, 0.31, 0.02))
        checked = console_passkeys.Passkeys.password

        def slow(store, *args):   # as if the work behind each took a different time
            real(next(work))
            return checked(store, *args)
        with mock.patch.object(server, "ANSWER", 0.3), mock.patch.object(console_passkeys.Passkeys, "password", slow), \
                mock.patch.object(server.time, "sleep", side_effect=lambda s: (waits.append(s), real(s))):
            took = []
            for name, password in (("nobody", "x"), ("mike", "x"), ("mike", PASSWORD), ("graham", "x")):
                began = time.monotonic()
                self.assertEqual(self.post("/admin/password", name=name, password=password)[0], 303)
                took.append(time.monotonic() - began)
        self.assertEqual(len(waits), 4)
        self.assertTrue(all(t >= 0.3 for t in took) and took[2] >= 0.6, took)   # the third took longer than one: then it is two

    def test_a_crowd_at_the_password_keeps_nobody_else_out(self):
        self.post("/admin/new-password", self.phone(), password=PASSWORD)
        link, checked, hold, answers = self.store.new_link(MIKE, NOW), [], threading.Event(), []

        def slow(store, *args):
            checked.append(args[0])
            hold.wait(20)
            return console_credentials.Try()
        with mock.patch.object(console_passkeys.Passkeys, "password", slow):
            crowd = [threading.Thread(target=lambda: answers.append(self.post("/admin/password", name="mike", password="x"))) for _ in range(server.TRIES_AT_ONCE)]
            for one in crowd:
                one.start()
            deadline = time.monotonic() + 20
            while self.server.console._at_once._value and time.monotonic() < deadline:
                time.sleep(0.01)
            more = self.post("/admin/password", name="mike", password=PASSWORD)   # one on top: answered at once, looked at by nobody
            got = self.post("/admin/sign-in", t=link)   # and the link works while they all wait
            self.assertEqual((more[0], more[1]["Location"], got[0], len(checked)), (303, "code", 303, 1))
            hold.set()
            for one in crowd:
                one.join()
        self.assertEqual({(a[0], a[1]["Location"], a[2], re.sub("=[^;]{43};", "=;", a[1]["Set-Cookie"])) for a in [*answers, more]},
                         {(303, "code", b"", "__Host-code=; Path=/; Max-Age=300; Secure; HttpOnly; SameSite=Lax")})
        self.assertEqual(self.server.console._at_once._value, server.TRIES_AT_ONCE)

    def test_only_so_many_passwords_are_looked_at(self):
        self.post("/admin/new-password", self.phone(), password=PASSWORD)
        texts = len(self.outbox())
        with mock.patch.object(server, "TRIES", 3), mock.patch.object(console_passkeys.Passkeys, "password", autospec=True, side_effect=console_passkeys.Passkeys.password) as looked:
            for name in ("a", "b", "c"):
                self.post("/admin/password", name=name, password="x")
            self.assertEqual(self.post("/admin/password", name="mike", password=PASSWORD)[0], 303)
            self.assertEqual((looked.call_count, len(self.outbox())), (3, texts))   # also a right one: nobody looked
            self.assertEqual(self.post("/admin/sign-in", t=self.store.new_link(MIKE, NOW))[0], 303)
            self.server.console._tries = type(self.server.console._tries)(t - server.TRIES_IN for t in self.server.console._tries)   # five minutes later
            self.post("/admin/password", name="mike", password=PASSWORD)
            self.assertEqual((looked.call_count, len(self.outbox())), (4, texts + 1))

    def test_no_page_waits_for_the_outbox(self):
        self.post("/admin/new-password", self.phone(), password=PASSWORD)
        self.collect()
        with closing(sqlite3.connect(self.state / "conversation.sqlite3", isolation_level=None)) as busy:
            busy.execute("BEGIN IMMEDIATE")   # as the worker does
            got = self.post("/admin/password", name="mike", password=PASSWORD)
            self.assertEqual(got[0], 303)
            self.assertEqual(len(list((self.state / "console").glob("text-*.json"))), 1)
            busy.execute("COMMIT")
        self.assertIn("Your code", self.outbox()[-1][1])
        with closing(sqlite3.connect(self.state / "conversation.sqlite3")) as db:   # the code has its end, the text about the new password has none
            [(until, text)] = db.execute("SELECT until, text FROM console_text JOIN outbox ON id=outbox_id WHERE until<>''").fetchall()
        # from the moment the code was made, which is before the slow check, not from when the text was written
        self.assertEqual(datetime.fromisoformat(until), NOW + timedelta(minutes=5))
        pending = self.cookies(got)["Cookie"].partition("=")[2]
        code = re.search(r"is ([0-9]{6})\.", text)[1]
        self.assertIsNone(self.store.confirm(pending, code, datetime.fromisoformat(until))[0])
        self.assertIsNotNone(self.store.confirm(pending, code, datetime.fromisoformat(until) - timedelta(seconds=1))[0])

    def test_the_log_has_no_secret(self):
        with self.assertLogs("hass.console", logging.INFO) as log:
            link = self.store.new_link(MIKE, NOW)
            self.ask("GET", f"/admin/sign-in?t={link}")
            self.ask("GET", "/admin/link")
            phone = self.cookies(self.post("/admin/sign-in", t=link))
            self.ask("GET", "/admin/canary-path?canary=1", headers=phone)
            with mock.patch.object(server.Console, "answer", side_effect=RuntimeError("canary-error")):
                self.assertEqual(self.ask("GET", "/admin/", headers=phone)[::2], (500, views.FAILED.body))
        self.assertEqual([line.split(":", 2)[2] for line in log.output],
                         ["GET /sign-in 400 bad-request", "GET /link 200 shown", "POST /sign-in 303 signed-in", "GET - 404 not-found", "request failed: RuntimeError", "GET / 500 error"])


class CommandLine(Case):
    def run_cli(self, *args):
        with mock.patch.object(server.host, "load_host", return_value={"state": str(self.state)}), mock.patch("builtins.print") as out:
            return server.main([*args, "--host", "host.json"]), json.loads(out.call_args[0][0])

    def test_a_different_uid_is_not_a_holder(self):
        with server._bound(0) as door, server._bound(door.getsockname()[1]) as trying:
            self.assertEqual(server._at_the_port(trying), (True, False))
            with mock.patch.object(server.os, "geteuid", return_value=os.geteuid() + 1):
                self.assertEqual(server._at_the_port(trying), (False, False))

    def test_a_server_does_not_count_its_own_bound_socket(self):
        with self.assertRaisesRegex(server.Door, "holder missing"), server.Server(0, None):
            self.fail("no holder")

    def test_only_kernel_diagnostics_can_vouch_for_a_holder(self):
        with server._bound(0) as trying, mock.patch.object(server.socket, "socket") as socket_type:
            port = trying.getsockname()[1]
            inode = os.fstat(trying.fileno()).st_ino & 0xffffffff
            msg = struct.pack("=BBBB", socket.AF_INET, 7, 0, 0) + struct.pack("!HH", port, 0) + socket.inet_aton("127.0.0.1") + bytes(52)
            row = struct.pack("=IHHII", 88, 20, 2, 1, 0) + msg + struct.pack("=II", os.geteuid(), 1 if inode != 1 else 2)
            done = struct.pack("=IHHIII", 20, 3, 2, 1, 0, 0)
            recv = socket_type.return_value.__enter__.return_value.recvfrom
            recv.side_effect = [(row, (0, 0)), (done, (0, 0))]
            self.assertEqual(server._at_the_port(trying), (True, False))
            recv.side_effect = [(row, (42, 0)), (done, (0, 0))]
            with self.assertRaisesRegex(server.Door, "check holder"):
                server._at_the_port(trying)

    def test_a_running_console_leaves_hass_his_own_lock(self):
        with server._bound(0) as door, server.Server(door.getsockname()[1], None), editor._writer_lock(self.state, create=False) as got:
            self.assertTrue(got)   # a draft, an answer to a yes and the backup all need it

    def test_holder_refuses_visitors_but_keeps_the_port_through_a_server_stop_and_fresh_off(self):
        with server._bound(0) as door:
            addr = door.getsockname()
            self.set({**BLOCK, "port": addr[1]})

            def still_held():
                for ip, reuse in ((addr[0], False), (addr[0], True), ("0.0.0.0", False), ("0.0.0.0", True)):
                    with self.subTest(ip=ip, reuse=reuse), socket.socket() as other:
                        other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, reuse)
                        with self.assertRaises(OSError) as busy:
                            other.bind((ip, addr[1]))
                        self.assertEqual(busy.exception.errno, errno.EADDRINUSE)
                with self.assertRaises(ConnectionRefusedError), socket.create_connection(addr, timeout=1):
                    self.fail("the holder listens")
            still_held()
            with server.Server(addr[1], None), socket.create_connection(addr, timeout=1):
                self.assertEqual(self.run_cli("off", "--fresh")[1], {"result": "failed", "why": "port"})
            still_held()
            self.assertEqual(self.run_cli("off", "--fresh"), (0, {"result": "ok"}))

    def test_off_and_out_break_off(self):
        """At every point where it can break, what it signed out stays signed out once the settings have changed, and doing it again works."""
        write, real = server.editor._write_json, console_store.Store

        def before(path, doc):   # signed out for good by now, and still nobody else can get at the file
            with closing(sqlite3.connect(real(self.state)._path, isolation_level=None, timeout=0)) as other, self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                other.execute("SELECT count(*) FROM sessions").fetchone()
            raise OSError("disk")

        def after(path, doc):
            write(path, doc)
            raise OSError("killed")

        def no_commit(state):
            full = sqlite3.OperationalError("disk")
            full.sqlite_errorcode = sqlite3.SQLITE_FULL
            answers = iter([5, full])   # the wait for the file; right before COMMIT

            def wait():
                got = next(answers)
                if isinstance(got, Exception):
                    raise got
                return got
            return real(state, wait)
        old = BLOCK["people"]
        for name in (None, "mike"):
            for why, patch, ended, changed in (("no commit", mock.patch.object(server.console_store, "Store", no_commit), False, False),
                                               ("settings not written", mock.patch.object(server.editor, "_write_json", before), True, False),
                                               ("killed after they were written", mock.patch.object(server.editor, "_write_json", after), True, True)):
                with self.subTest(name=name, why=why):
                    self.set(BLOCK)
                    store = console_passkeys.Passkeys(self.state, BLOCK["site"], lambda: 10)
                    self.now = getattr(self, "now", NOW) + timedelta(hours=2)
                    phone = store.redeem(store.new_link(MIKE, self.now), self.now)[0]
                    device, link = store.remember(phone, self.now), store.new_link(MIKE, self.now)
                    args = ["off"] if name is None else ["out", "--name", name]
                    with patch, mock.patch.object(server.host, "load_host", return_value={"state": str(self.state)}), mock.patch("builtins.print") as out:
                        self.assertEqual((server.main([*args, "--host", "host.json"]), json.loads(out.call_args[0][0])["result"]), (1, "failed"))
                    if changed:
                        self.assertRaises(server.Off, server.settings, self.state) if name is None else self.assertNotIn(name, server.settings(self.state)[2])
                    else:
                        self.assertEqual(server.settings(self.state)[2], old)
                        self.assertEqual(server.shut(self.state, name), 0 if ended else 1)   # again: now it works
                    self.set(BLOCK)   # on again, he is back
                    self.assertIsNone(store.session(phone, self.now))
                    self.assertIsNone(store.redeem(link, self.now))
                    with closing(sqlite3.connect(store._path)) as db:
                        self.assertEqual(db.execute("SELECT count(*) FROM devices").fetchone()[0], 0)
                    self.assertTrue(device)

    def test_off_and_out(self):
        store = console_passkeys.Passkeys(self.state, BLOCK["site"])
        phones = [store.redeem(store.new_link(who, NOW), NOW)[0] for who in (MIKE, GRAHAM)]
        run = self.run_cli
        for wrong in (("out",), ("out", "--name", "nobody"), ("off", "--name", "mike")):
            self.assertEqual(run(*wrong)[1]["result"], "off")
        self.assertEqual(server.settings(self.state)[2], BLOCK["people"])
        before = json.loads((self.state / "config.json").read_text())["settings"]
        self.assertEqual(run("out", "--name", "mike"), (0, {"result": "ok", "signedOut": 1}))
        self.assertEqual([bool(store.session(p, NOW)) for p in phones], [False, True])   # only his
        self.assertEqual(run("out", "--name", "graham")[1], {"result": "off", "why": "people"})   # the last one: that is `off`
        self.assertIsNotNone(store.session(phones[1], NOW))
        self.assertEqual(run("off"), (0, {"result": "ok", "signedOut": 1}))
        self.assertIsNone(store.session(phones[1], NOW))
        after = json.loads((self.state / "config.json").read_text())["settings"]
        self.assertEqual(after, {**before, "console": {**BLOCK, "on": False, "people": {"graham": GRAHAM}}})   # nothing else in it moved
        self.set({**BLOCK, "people": "broken"})   # settings that can't be used: off still works
        self.assertEqual(run("off")[0], 0)

    def test_off_and_out_set_aside_a_changed_schema(self):
        root = self.state
        for kind, sql in (("trigger", "CREATE TRIGGER keep_phone BEFORE DELETE ON sessions BEGIN SELECT RAISE(ABORT, 'fixture'); END"),
                          ("view", "ALTER TABLE sessions RENAME TO saved_sessions; CREATE VIEW sessions AS SELECT * FROM saved_sessions"),
                          ("table", "CREATE TABLE extra(who TEXT)"), ("index", "CREATE INDEX extra ON sessions(until)")):
            for cmd in (("off",), ("out", "--name", "mike")):
                with self.subTest(kind=kind, cmd=cmd):
                    self.state = root / f"{kind}-{cmd[0]}"
                    self.state.mkdir(mode=0o700)
                    self.set(BLOCK)
                    store = console_store.Store(self.state)
                    phones = [store.redeem(store.new_link(who, NOW), NOW)[0] for who in (MIKE, GRAHAM)]
                    with closing(sqlite3.connect(console_store.path_for(self.state))) as db:
                        db.executescript(sql)
                    self.assertEqual([store.session(p, NOW)[0] for p in phones], [MIKE, GRAHAM])
                    with self.assertRaisesRegex(console_store.StoreUnsafe, "^schema$"):
                        store.sign_out(MIKE)
                    before = set(self.state.glob("console-damaged-*"))
                    self.assertEqual(self.run_cli(*cmd), (0, {"result": "ok", "signedOut": 0}))
                    self.assertEqual(len(set(self.state.glob("console-damaged-*")) - before), 1)
                    if cmd[0] == "off":
                        with self.assertRaisesRegex(server.Off, "^off$"):
                            server.settings(self.state)
                    else:
                        self.assertEqual(server.settings(self.state)[2], {"graham": GRAHAM})
                    self.assertEqual([store.session(p, NOW) for p in phones], [None, None])
                    self.set(BLOCK)
                    self.assertEqual([store.session(p, NOW) for p in phones], [None, None])

    def test_fresh_sets_the_locked_folder_aside_before_it_checks_the_port(self):
        path = console_store.path_for(self.state)
        store = console_store.Store(self.state)
        phone = store.redeem(store.new_link(MIKE, NOW), NOW)[0]
        console_words.drop(self.state, MIKE, server.signin.PASSKEY_TEXT)
        texts = [p.name for p in path.parent.glob("text-*.json")]
        real = server._taken

        def look(port):
            with self.assertRaisesRegex(server.Off, "^off$"):
                server.settings(self.state)
            self.assertFalse(path.parent.exists())
            return real(port)

        with closing(sqlite3.connect(path, isolation_level=None)) as busy, socket.socket() as bound:
            busy.execute("BEGIN EXCLUSIVE")
            bound.bind(("127.0.0.1", 0))
            bound.listen()
            self.set({**BLOCK, "port": bound.getsockname()[1]})
            with mock.patch.object(console_store.sqlite3, "connect", side_effect=AssertionError("fresh opened SQLite")), mock.patch.object(server, "_taken", look):
                self.assertEqual(self.run_cli("off", "--fresh"), (1, {"result": "failed", "why": "port"}))
                [aside] = self.state.glob("console-damaged-*")
                self.assertTrue((aside / path.name).is_file())
                self.assertEqual([p.name for p in aside.glob("text-*.json")], texts)
                with socket.create_connection(bound.getsockname()) as visitor:
                    inside = bound.accept()[0]
                    bound.close()   # nobody listens any more, but he still has a visitor
                    self.assertEqual(self.run_cli("off", "--fresh")[1]["why"], "port")
                    inside.close()   # his end first, as when the server is stopped: this connection stays in the kernel's list for a minute, and nobody has it
                    self.assertEqual(visitor.recv(1), b"")
                    self.assertEqual(self.run_cli("off", "--fresh"), (0, {"result": "ok"}))   # the visitor still holds on to his end
                self.assertEqual(self.run_cli("off", "--fresh"), (0, {"result": "ok"}))
                self.assertEqual(self.run_cli("off", "--fresh"), (0, {"result": "ok"}))
                self.assertEqual(list(self.state.glob("console-damaged-*")), [aside])
                self.assertFalse(path.parent.exists())
        self.set(BLOCK)
        self.assertIsNone(store.session(phone, NOW))

    def test_fresh_with_no_folder(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.set({**BLOCK, "port": probe.getsockname()[1]})
        self.assertFalse(console_store.path_for(self.state).parent.exists())
        self.assertEqual(self.run_cli("off", "--fresh"), (0, {"result": "ok"}))
        with self.assertRaisesRegex(server.Off, "^off$"):
            server.settings(self.state)

    def test_fresh_with_settings_that_cannot_be_written_stops_before_the_folder(self):
        store = console_store.Store(self.state)
        session = store.redeem(store.new_link(MIKE, NOW), NOW)[0]
        with mock.patch.object(server.editor, "_write_json", side_effect=PermissionError("canary")) as write, mock.patch.object(server, "_taken") as probe:
            self.assertEqual(self.run_cli("off", "--fresh"), (1, {"result": "failed", "why": "settings"}))
            write.assert_called_once()
            probe.assert_not_called()
        self.assertEqual(list(self.state.glob("console-damaged-*")), [])
        self.assertEqual(store.session(session, NOW)[0], MIKE)
        self.assertEqual(server.settings(self.state)[2], BLOCK["people"])

    def test_fresh_with_a_folder_that_cannot_be_moved_leaves_settings_off(self):
        def cannot_move(_):
            with self.assertRaisesRegex(server.Off, "^off$"):
                server.settings(self.state)
            raise PermissionError("canary")

        with mock.patch.object(console_store.Store, "set_aside", autospec=True, side_effect=cannot_move), mock.patch.object(server, "_taken") as probe:
            self.assertEqual(self.run_cli("off", "--fresh"), (1, {"result": "failed", "why": "folder"}))
            probe.assert_not_called()

    def test_out_does_not_take_fresh(self):
        with mock.patch("sys.stderr"), mock.patch.object(server.host, "load_host") as load, self.assertRaises(SystemExit) as end:
            server.main(["out", "--name", "mike", "--fresh", "--host", "host.json"])
        self.assertEqual(end.exception.code, 2)
        load.assert_not_called()

    def test_it_does_not_start_while_it_is_off(self):
        self.set(None)
        for cfg, said in (({"state": str(self.state)}, {"result": "off", "why": "clover"}), ({"state": str(self.state), "clover": {}}, {"result": "off", "why": "off"})):
            with self.subTest(said=said), mock.patch.object(server.host, "load_host", return_value=cfg), mock.patch("builtins.print") as out, \
                    mock.patch.object(server, "Server", side_effect=AssertionError("started")):
                self.assertEqual(server.main(["serve", "--host", "host.json"]), 2)
                self.assertEqual(json.loads(out.call_args[0][0]), said)


if __name__ == "__main__":
    unittest.main()
