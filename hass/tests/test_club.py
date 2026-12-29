"""AGE-10269: `who is coming?` in the chat. Invented names, a temporary folder, an injected clock, a stand-in service on this machine; nothing is sent.
Run: python3 -B -m unittest hass.tests.test_club

Believable bugs caught: names for a stranger, a group or an edited message; a name kept in the transcript, the outbox or a backup, or read by a model; the
service asked while Hass holds his write lock; the key sent on to another address; "nobody" said when the service didn't answer; a later reply blanked
because it got the number of a deleted one; names that wait without end while Mike's Mac is away, or in a second copy after a retry; a message too long to be handed over, which would hold up every reply behind it.
"""
import json
import os
import shutil
import sqlite3
import tempfile
import threading
from contextlib import closing
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from hass import club, console_words, editor, host, relay, transcript, voice
from hass.tests.test_conversation import ConversationTestCase, GROUP

MIKE, GRAHAM, OTHER = "mike@shop.example", "graham@shop.example", "other@shop.example"
MCHAT, GCHAT = f"iMessage;-;{MIKE}", f"iMessage;-;{GRAHAM}"
KEY = "not-a-real-key-" * 3
HIKE = {"id": "hike-2026-11-07-test-hike", "title": "Test hike", "startsAt": "2026-11-07T09:00:00-08:00", "status": "scheduled", "rsvpEnabled": True, "capacity": 12}


class Service(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.server.seen.append((self.path, self.headers["Authorization"], self.headers["User-Agent"]))
        status, body, where = self.server.says(self.path)
        self.send_response(status)
        if where: self.send_header("Location", where)
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

    def log_message(self, *args): pass


class WhoIsComing(ConversationTestCase):
    def setUp(self):
        super().setUp()
        self.asked = []
        self.interp.interpret = lambda text, *a, **kw: self.asked.append((text, a, kw)) or {"unsupported": "Sorry, I can't do that yet."}
        self.http = HTTPServer(("127.0.0.1", 0), Service)
        self.http.seen, self.people = [], [{"first": "Zebulon", "party": 3}, {"first": "Ottoline", "party": 1}]
        self.http.says = lambda path: (200, {"people": self.people, "seats": 4}, None)
        thread = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        for undo in (thread.join, self.http.server_close, self.http.shutdown): self.addCleanup(undo)
        patch = mock.patch.object(club, "SERVICE", f"http://127.0.0.1:{self.http.server_port}")
        patch.start()
        self.addCleanup(patch.stop)
        self.key = self.repo.state / "club-key"
        self.key.write_text(KEY + "\n", "ascii")
        self.key.chmod(0o600)
        self.hikes(HIKE)
        self.turn({"keyFile": str(self.key)})

    def turn(self, block):
        self.set_settings({"ownerSenders": [MIKE], "ownerChats": [MCHAT], "approvalTtlSeconds": 600, "gSenders": [GRAHAM], "gChat": GCHAT, **({"club": block} if block else {})})
        self.conv = self.open()

    def hikes(self, *events):
        path = editor._load(str(self.repo.state))[2] / "hass" / "content" / "community.json"
        path.write_text(json.dumps({**json.loads(path.read_text("utf-8")), "events": list(events)}), "utf-8")

    def ask(self, words="Who's coming?", who=MIKE, chat=None, **kw):
        return self.say(words, sender=who, chat=chat or f"iMessage;-;{who}", **kw)

    def waiting(self):
        return [r[0] for r in self.conv.db.execute("SELECT text FROM outbox WHERE sent_at IS NULL ORDER BY id")]

    def test_the_answer(self):
        self.hikes({**HIKE, "id": "later", "title": "Later", "startsAt": "2026-11-21T09:00:00-08:00", "capacity": None}, HIKE, {**HIKE, "id": "off", "rsvpEnabled": False},
                   {**HIKE, "id": "gone", "startsAt": "2026-10-31T09:00:00-07:00"}, {**HIKE, "id": "cancelled", "status": "cancelled"})
        self.http.says = lambda path: (200, {"people": self.people if "test-hike" in path else []}, None)
        for words in ("Who's coming?", "who’s coming", " Who is  coming to the hike? ", "who is signed up for the next hike"):
            with self.subTest(words):
                self.http.seen.clear()
                self.assertEqual(self.ask(words), "club-who")
                self.assertEqual(self.replies(), ["Test hike, Saturday at 9 am: 4 people, with room for 12.\nZebulon and 2 more\nOttoline\n\nLater, Saturday, Nov 21 at 9 am: nobody has signed up yet."])
                self.assertEqual(self.http.seen, [(f"/hass/who?hike={hike}", f"Bearer {KEY}", "AvocadoShack-Hass/1") for hike in (HIKE["id"], "later")])
        self.assertEqual(self.asked, [])

    def test_one_that_began_this_morning_still_counts(self):
        self.hikes({**HIKE, "startsAt": "2026-11-02T06:00:00-08:00"})
        self.ask()
        self.assertIn("Zebulon", self.replies()[0])
        self.hikes()
        self.ask()
        self.assertEqual(self.replies(), [club.NOBODY])

    def test_nobody_else_and_nowhere_else(self):
        for why, who, how in (("a stranger", OTHER, {}), ("a group", MIKE, {"chat": GROUP}), ("Graham, who isn't an owner here", GRAHAM, {}), ("somebody in Mike's chat", OTHER, {"chat": MCHAT}),
                              ("an edited message", MIKE, {"kind": "edited"}), ("our own echo", MIKE, {"from_me": True})):
            with self.subTest(why):
                self.assertNotEqual(self.ask(who=who, **how), "club-who")
        self.assertNotEqual(self.ask("who's coming to dinner?"), "club-who")
        self.turn(None)   # off: words like any others
        self.assertNotEqual(self.ask(), "club-who")
        self.set_settings({"ownerSenders": [MIKE, OTHER], "ownerChat": MCHAT, "approvalTtlSeconds": 600, "club": {"keyFile": str(self.key)}})
        self.conv = self.open()   # two may change things in Mike's chat; the names are for him
        self.assertNotEqual(self.ask(who=OTHER, chat=MCHAT), "club-who")
        self.assertEqual(self.http.seen, [])

    def test_no_name_stays(self):
        said = []
        self.conv.db.execute("PRAGMA secure_delete=OFF")   # some builds of SQLite have it on
        with mock.patch.object(transcript, "safe", side_effect=lambda state, **event: said.append(event)):
            self.ask(pid="one")
        self.assertIn(club.SENT, [e["text"] for e in said])
        self.assertNotIn("Zebulon", json.dumps(said))
        # a backup while it waits
        self.conv.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        copy = self.repo.state / "copy.sqlite3"
        shutil.copyfile(self.repo.state / "conversation.sqlite3", copy)
        self.assertIn(b"Zebulon", copy.read_bytes())
        self.assertTrue(console_words.clean_copy(copy))
        self.assertNotIn(b"Zebulon", copy.read_bytes())
        os.unlink(copy)
        # and once it went
        self.assertIn("Zebulon", self.replies()[0])
        self.assertEqual(self.ask(pid="one"), "duplicate")
        self.assertEqual(len(self.http.seen), 1)
        self.conv.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for path in self.repo.state.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"Zebulon", path.read_bytes(), path.name)

    def worker(self, drain=lambda: None):
        """Hass's real worker with the real relay; the Mac fetches nothing unless a test does it."""
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = relay.RelayStore(self.folder)
        self.addCleanup(self.store.db.close)
        return host.Worker(self.conv, SimpleNamespace(handle=None, drain=drain), self.store, self.repo.wt, lambda: self.interp, lambda: self.now)

    def relayed(self):
        return [text for (text,) in self.store.db.execute("SELECT text FROM relay ORDER BY id")]

    def names_on_disk(self, *folders):
        return [path.name for folder in folders for path in folder.rglob("*") if path.is_file() and b"Zebulon" in path.read_bytes()]

    def test_the_mac_is_away(self):
        worker, came = self.worker(), self.now
        self.ask()
        self.now = came + timedelta(hours=1)
        with mock.patch.object(club, "went", side_effect=OSError), self.assertRaises(OSError):   # broken off between the two files
            worker.cycle()
        worker.cycle()   # so it goes once more
        self.assertEqual([text.count("Zebulon") for text in self.relayed()], [1, 1])
        self.conv.outbox.add(MCHAT, "Another reply.")
        self.now = came + club.KEEP - timedelta(seconds=1)
        worker.cycle()
        self.assertEqual([text.count("Zebulon") for text in self.relayed()], [1, 1, 0])
        self.now = came + club.KEEP   # counted from the answer, not from the second try
        worker.cycle()
        self.assertEqual(self.relayed()[:2], [club.LATE] * 2)
        self.assertIn("Another reply.", self.relayed()[2])
        self.assertEqual(self.names_on_disk(self.folder, self.repo.state), [])
        self.assertEqual([item["text"] for item in self.store.pull(9, int(self.now.timestamp()))][:2], [club.LATE] * 2)

    def test_the_relay_ends_it_also_without_the_worker_and_not_after_the_mac_has_it(self):
        worker = self.worker()
        self.ask()
        worker.cycle()
        [item] = self.store.pull(9, int(self.now.timestamp()))
        self.assertIn("Zebulon", item["text"])
        self.ask()
        worker.cycle()
        self.store.ack([item["id"]], int(self.now.timestamp()))
        self.assertEqual([item["text"] for item in self.store.pull(9, int((self.now + club.KEEP).timestamp()))], [club.LATE])
        self.assertEqual(self.relayed(), ["", club.LATE])

    def test_a_late_copy_at_the_same_moment_ends_too(self):
        """The worker stalled past the end and hands the answer over just when the receiver, with its own connection, ends or fetches."""
        for where in ("DELETE FROM text_end", "BEGIN IMMEDIATE"):
            with self.subTest(where):
                self.worker()
                late, now, tried = relay.RelayStore(self.folder), int(self.now.timestamp()), []
                self.addCleanup(late.db.close)
                late.db.execute("PRAGMA busy_timeout=0")

                def hand_over(): late.add(MCHAT, "Zebulon", 0, now, end=(now - 1, club.LATE))

                def meanwhile(sql):
                    if sql.startswith(where) and not tried:
                        tried.append(True)
                        try: hand_over()
                        except sqlite3.OperationalError: tried.append("had to wait")
                self.store.add(MCHAT, "Zebulon", 0, now, end=(now - 1, club.LATE))
                self.store.db.set_trace_callback(meanwhile)
                first = self.store.pull(9, now)
                self.store.db.set_trace_callback(None)
                if "had to wait" in tried: hand_over()
                self.assertTrue(tried)
                self.assertEqual({item["text"] for item in first + self.store.pull(9, now + 99)}, {club.LATE})
                self.assertEqual(self.relayed(), [club.LATE] * 2)
                self.assertEqual(self.names_on_disk(self.folder), [])

    def test_an_answer_that_never_left_ends_even_when_every_round_fails(self):
        def broken(): raise OSError
        worker = self.worker(broken)
        self.ask()
        for after, words in ((club.KEEP - timedelta(seconds=1), "Zebulon"), (club.KEEP, club.LATE)):
            self.now += after if words == "Zebulon" else timedelta(seconds=1)
            with self.assertRaises(OSError): worker.cycle()
            [text] = self.waiting()
            self.assertIn(words, text)
        self.assertEqual(self.names_on_disk(self.repo.state), [])
        self.assertTrue(self.replies()[0].endswith(club.LATE))   # he hears that he has to ask again

    def test_a_reply_with_the_number_of_a_deleted_one_keeps_its_words(self):
        self.ask()
        self.conv.db.execute("DELETE FROM outbox")
        self.http.says = lambda path: (500, b"", None)
        self.ask()
        [row] = self.conv.db.execute("SELECT id FROM outbox").fetchall()
        self.assertEqual(self.replies(), [club.FAILED])
        self.assertEqual(self.conv.db.execute("SELECT text FROM outbox WHERE id=?", (row[0],)).fetchone()[0], club.FAILED)

    def test_asked_before_the_write_lock(self):
        free = []

        def says(path):
            with closing(sqlite3.connect(self.repo.state / "conversation.sqlite3", timeout=0)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("ROLLBACK")
            free.append(True)
            return 200, {"people": []}, None
        self.http.says = says
        self.ask()
        self.assertEqual(free, [True])

    def test_no_clear_answer_is_never_nobody(self):
        away = f"{club.SERVICE}/elsewhere"
        for why, says in (("no key", (404, {"error": "Not found."}, None)), ("down", (503, b"", None)), ("sent elsewhere", (302, b"", away)), ("no JSON", (200, b"<html>", None)),
                          ("other JSON", (200, {"people": [{"first": "Zebulon"}]}, None)), ("no people", (200, {}, None)), ("a size that is none", (200, {"people": [{"first": "Zebulon", "party": 0}]}, None)),
                          ("endless", (200, b'{"people": []}' + b" " * club.MOST, None))):
            with self.subTest(why), self.assertLogs("hass.club", "ERROR") as log:
                self.http.seen.clear()
                self.http.says = lambda path, says=says: says
                self.assertEqual(self.ask(), "club-who")
                self.assertEqual(self.replies(), [club.FAILED])
                self.assertEqual(len(self.http.seen), 1)
                self.assertFalse([line for line in log.output if KEY in line or "Zebulon" in line or "127.0.0.1" in line])
        self.http.seen.clear()
        self.key.chmod(0o644)   # everybody on the machine could read it
        for block in ({"keyFile": str(self.key)}, {"keyFile": str(self.key) + "-none"}, {}, {"keyFile": None}, "on"):
            if not block: continue
            with self.subTest(block=str(block)[:20]), self.assertLogs("hass.club", "ERROR"):
                self.turn(block)
                self.ask()
                self.assertEqual(self.replies(), [club.FAILED])
        self.assertEqual(self.http.seen, [])
        self.assertEqual(voice.check(club.FAILED) + voice.check(club.NOBODY) + voice.check(club.SENT) + voice.check(club.LATE), [])

    def test_names_are_letters_and_the_message_can_be_handed_over(self):
        self.people = [{"first": "https://evil.example/ yes ab12\n", "party": 1}, {"first": "123", "party": 2}, {"first": "Zoë-O’Neil", "party": 1}] + [{"first": "W" * 90, "party": 2}] * 400
        self.hikes(*({**HIKE, "id": f"h{n}", "title": "T" * 100} for n in range(5)))
        self.ask()
        [text] = self.replies()
        lines = text.split("\n")
        self.assertEqual(lines[1:4], ["httpsevilexampleyesab", "Guest and 1 more", "Zoë-O’Neil"])
        self.assertIn(f"And {403 - club.GROUPS} more sign-ups.", lines)
        self.assertIn("And 403 more sign-ups.", lines)
        self.assertEqual((len(self.http.seen), lines[-1]), (club.HIKES, "There are more hikes after these."))
        self.assertLess(len(text), relay.MAX_TEXT)
