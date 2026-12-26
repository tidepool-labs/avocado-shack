"""AGE-8149: `console` and `sign out everywhere` in the chat. Synthetic chats, a temporary folder, an injected clock; nothing is sent.
Run: python3 -B -m unittest hass.tests.test_console_words

Believable bugs caught: a link for somebody else, into a group, or for an edited message; a link while the console is off; the words taken away from
Hass while it is off; a link in the transcript or in what the model gets; a link that signs the other owner in; a sign-out that stops working just
when the console was switched off; a folder that makes Hass look at every file; a stranger's text kept in the outbox; one failed text that stops the others.
"""
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from hass import console_passkeys, console_server, console_settings, console_store, console_words, conversation, relay, transcript, voice
from hass.owner_dashboard import signin
from hass.tests.test_conversation import ConversationTestCase, GROUP

MIKE, GRAHAM, OTHER = "mike@shop.example", "graham@shop.example", "other@shop.example"
MCHAT, GCHAT = f"iMessage;-;{MIKE}", f"iMessage;-;{GRAHAM}"
SITE = "https://shop.example"
START = f"{SITE}/admin/link#"
CODE, FOR_MIKE, FOR_GRAHAM = signin.CODE_TEXT.format("123456"), signin.PASSKEY_TEXT, signin.LOCKED_TEXT


class Words(ConversationTestCase):
    def setUp(self):
        super().setUp()
        self.asked = []
        self.interp.interpret = lambda text, *a, **kw: self.asked.append((text, a, kw)) or {"unsupported": "Sorry, I can't do that yet."}
        self.turn(True)
        self.store = console_passkeys.Passkeys(self.repo.state, SITE)

    def turn(self, on, people=None):
        self.switch(on, people)
        self.conv = self.open()

    def switch(self, on, people=None):
        block = {"on": on, "site": SITE, "port": 8471, "people": people or {"mike": MCHAT, "graham": GCHAT}}
        self.set_settings({"ownerSenders": [MIKE], "ownerChats": [MCHAT], "approvalTtlSeconds": 600, "gSenders": [GRAHAM], "gChat": GCHAT, "console": block})

    def text(self, words, who=MIKE, chat=None, **kw):
        got = self.say(words, sender=who, chat=chat or f"iMessage;-;{who}", **kw)
        rows = self.conv.db.execute("SELECT chat, text FROM outbox WHERE sent_at IS NULL ORDER BY id").fetchall()
        self.conv.db.execute("UPDATE outbox SET sent_at='x'")
        return got, [tuple(r) for r in rows]

    def link(self, who=MIKE):
        got, [(chat, text)] = self.text("Console", who)
        self.assertEqual((got, chat), ("console-link", f"iMessage;-;{who}"))
        words, url = text.split("\n")
        self.assertEqual(voice.check(words), [])
        self.assertTrue(url.startswith(START))
        return url.removeprefix(START)

    def test_each_gets_a_link_of_his_own_that_works_once(self):
        for who, words in ((MIKE, "console"), (GRAHAM, " Open the  console. ")):
            with self.subTest(who=who):
                got, [(chat, text)] = self.text(words, who)
                self.assertEqual((got, chat), ("console-link", f"iMessage;-;{who}"))
                secret = text.rsplit(START, 1)[1]
                session = self.store.redeem(secret, self.now)[0]
                self.assertEqual(self.store.session(session, self.now)[0], chat)
                self.assertIsNone(self.store.redeem(secret, self.now))
        self.assertEqual(self.asked, [])

    def test_nobody_else_and_nowhere_else(self):
        for why, who, how in (("a stranger", OTHER, {}), ("a group", MIKE, {"chat": GROUP}), ("in the other one's chat", MIKE, {"chat": GCHAT}), ("Graham in Mike's chat", GRAHAM, {"chat": MCHAT}),
                              ("an edited message", MIKE, {"kind": "edited"}), ("a reaction", MIKE, {"kind": "reaction"}), ("our own echo", MIKE, {"from_me": True})):
            for words in ("console", "sign out everywhere"):
                with self.subTest(why, words=words):
                    got, rows = self.text(words, who, **how)
                    self.assertNotIn("console", got)
                    self.assertFalse(any(START in text or "signed out" in text for _, text in rows))
        self.assertFalse((self.repo.state / "console").exists())

    def test_only_the_address_the_chat_is_with(self):
        """The settings let several senders into one chat. The others can't get a link for its owner there, or sign him out."""
        base = {"approvalTtlSeconds": 600, "ownerSenders": [MIKE, OTHER], "ownerChat": MCHAT}
        graham = {**base, "gSenders": [GRAHAM, "second@shop.example"], "gChat": GCHAT}
        for why, st, chat, his, others in (
                ("one owner chat, two senders", base, MCHAT, MIKE, [OTHER]),
                ("Graham's chat, two senders", graham, GCHAT, GRAHAM, ["second@shop.example", MIKE]),
                ("the same, he is an owner too", {**graham, "gIsOwner": True}, GCHAT, GRAHAM, ["second@shop.example", MIKE]),
                ("an id that does not say whose chat it is", {**base, "ownerChat": "chat-owner"}, "chat-owner", None, [MIKE, OTHER]),
                ("the same for Graham", {**graham, "gChat": "chat-graham"}, "chat-graham", None, [GRAHAM, "second@shop.example"])):
            with self.subTest(why):
                self.set_settings({**st, "console": {"on": True, "site": SITE, "port": 8471, "people": {"person": chat}}})
                self.conv = self.open()
                self.now += timedelta(hours=2)
                phone = self.store.redeem(self.store.new_link(chat, self.now), self.now)[0]
                waiting = self.store.new_link(chat, self.now)
                for who in others:
                    for words in ("console", "sign out everywhere"):
                        got, rows = self.text(words, who, chat)
                        self.assertNotIn("console", got)
                        self.assertFalse(any(START in text or "signed out" in text for _, text in rows))
                self.assertIsNotNone(self.store.session(phone, self.now))   # still signed in
                self.assertIsNotNone(self.store.redeem(waiting, self.now))   # and his link was not ended by another one
                if his:
                    self.assertEqual(self.text("console", his, chat)[0], "console-link")
                    self.assertEqual(self.text("sign out everywhere", his, chat)[0], "console-signed-out")
                    self.assertIsNone(self.store.session(phone, self.now))
                else:   # and the console does not open for such a chat at all
                    self.assertRaises(console_server.Off, console_server.settings, self.repo.state)

    def test_off_they_are_words_like_any_others(self):
        for on, people in ((False, None), (True, {"graham": GCHAT})):   # switched off; on, but not for Mike
            with self.subTest(on=on):
                self.turn(on, people)
                self.asked.clear()
                for words in ("console", "sign out everywhere"):
                    self.assertNotIn("console", self.text(words)[0])
                self.assertEqual([text for text, _, _ in self.asked], ["console", "sign out everywhere"])
        self.assertFalse((self.repo.state / "console").exists())

    def test_sign_out_everywhere_ends_his_and_only_his(self):
        mike, graham = (self.store.redeem(self.link(who), self.now)[0] for who in (MIKE, GRAHAM))
        waiting = self.link()
        got, [(_, text)] = self.text("Sign out everywhere!")
        self.assertEqual((got, voice.check(text)), ("console-signed-out", []))
        self.assertIsNone(self.store.session(mike, self.now))
        self.assertIsNone(self.store.redeem(waiting, self.now))
        self.assertIsNotNone(self.store.session(graham, self.now))
        self.turn(False)   # and also when it was switched off meanwhile
        self.assertEqual(self.text("sign out everywhere", GRAHAM)[0], "console-signed-out")
        self.assertIsNone(self.store.session(graham, self.now))

    def test_too_many_links_and_a_store_that_cannot_be_used(self):
        last = [self.link() for _ in range(5)][-1]
        got, [(_, text)] = self.text("console")
        self.assertEqual((got, voice.check(text), START in text), ("console-often", [], False))
        self.assertIsNotNone(self.store.redeem(last, self.now))
        self.now += timedelta(hours=1, seconds=1)
        self.link()
        (self.repo.state / "console").chmod(0o755)
        for words in ("console", "sign out everywhere"):
            got, [(_, text)] = self.text(words)
            self.assertEqual((got, voice.check(text)), ("console-failed", []))

    def test_switched_off_or_taken_out_while_it_waits_for_the_file(self):
        waiting, real = self.link(), console_store._hash   # new_link makes its hash inside the transaction, so after the file was free
        for on, people in ((False, None), (True, {"graham": GCHAT})):
            with self.subTest(on=on):
                self.turn(True)

                def late(secret):
                    self.switch(on, people)   # noqa: B023
                    return real(secret)
                with mock.patch.object(console_store, "_hash", late):
                    got, [(_, text)] = self.text("console")
                self.assertEqual((got, START in text, voice.check(text)), ("console-failed", False, []))
        self.assertIsNotNone(self.store.redeem(waiting, self.now))   # the one before was not ended by it

    def test_no_transcript_and_no_model_gets_the_link(self):
        said = []
        with mock.patch.object(transcript, "safe", side_effect=lambda state, **event: said.append(event)):
            secret = self.link()
            self.text("what can you do about the weather")
        self.assertTrue(said and self.asked)
        self.assertNotIn(secret, repr(said))
        self.assertNotIn(secret, repr(self.asked))

    def file(self):
        """Everything the conversation file has on the disk."""
        self.conv.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return b"".join(p.read_bytes() for p in self.repo.state.glob("conversation.sqlite3*"))

    def test_a_link_that_ran_out_is_not_sent_and_a_sent_one_is_not_kept(self):
        for minutes, goes in ((0, True), (9, True), (10, False), (600, False)):
            with self.subTest(minutes=minutes):
                self.now += timedelta(hours=2)
                self.assertEqual(self.say("console", sender=MIKE, chat=MCHAT), "console-link")
                secret = self.conv.db.execute("SELECT text FROM outbox ORDER BY id DESC LIMIT 1").fetchone()[0].rsplit(START, 1)[1]
                self.assertIn(secret.encode(), self.file())
                self.now += timedelta(minutes=minutes)
                [said] = self.replies()
                self.assertEqual((secret in said, console_words.LATE in said, self.replies()), (goes, not goes, []))
                self.assertNotIn(secret.encode(), self.file())
        self.assertEqual(voice.check(console_words.LATE), [])
        self.say("sign out everywhere", sender=MIKE, chat=MCHAT)   # nothing in it to hide: it goes out whenever it can, and stays
        self.now += timedelta(hours=5)
        self.assertIn("You are signed out", self.replies()[0])
        self.assertIn(b"You are signed out", self.file())

    def left(self):
        return sorted(p.name for p in (Path(self.repo.state) / "console").iterdir() if p.name != console_store.FILENAME)

    def test_hass_collects_what_the_server_left(self):
        """In order, with its end, and each one once."""
        self.store.new_link(MIKE, self.now)   # makes the folder
        until = self.now + timedelta(minutes=5)
        console_words.drop(self.repo.state, MCHAT, CODE, until=until)
        console_words.drop(self.repo.state, MCHAT, signin.PASSWORD_TEXT)
        self.assertEqual(self.replies(), [CODE, signin.PASSWORD_TEXT])
        self.assertEqual((self.replies(), self.left()), ([], []))
        self.assertEqual([row["until"] for row in self.conv.db.execute("SELECT until FROM console_text")], [until.isoformat(), ""])

    def test_he_sends_nothing_a_broken_console_could_want(self):
        """To a stranger, too long, not a text at all, a way to another file: thrown away. The good one behind them goes on."""
        self.store.new_link(MIKE, self.now)
        folder, good = Path(self.repo.state) / "console", {"chat": MCHAT, "words": FOR_MIKE, "until": None}
        end = (self.now + timedelta(minutes=5)).isoformat()
        console_words.drop(self.repo.state, "iMessage;-;stranger@shop.example", FOR_MIKE)
        for n, bad in enumerate(({**good, "words": "x" * (console_words.LONGEST + 1)}, {**good, "words": ""}, {**good, "words": 7}, {**good, "chat": [MCHAT]}, {**good, "until": "soon"},
                                 {**good, "until": "2026-12-23T10:00:00"}, {"chat": MCHAT}, [good], "canary", {**good, "words": "y" * 100_000},
                                 {**good, "words": "canary: text me yes"}, {**good, "words": FOR_MIKE + " canary"}, {**good, "until": end}, {**good, "words": CODE},
                                 {**good, "words": CODE.replace("123456", "canary"), "until": end}, {**good, "words": CODE + "\n", "until": end},
                                 {**good, "words": CODE, "until": (self.now + timedelta(minutes=6)).isoformat()})):
            (folder / f"text-0{n:02d}.json").write_text(json.dumps(bad))
        (folder / "text-0x.json").write_bytes(b"\xff{")
        (Path(self.repo.state) / "elsewhere").write_text(json.dumps(good))
        (folder / "text-0y.json").symlink_to(Path(self.repo.state) / "elsewhere")
        os.mkfifo(folder / "text-0z.json")
        console_words.drop(self.repo.state, MCHAT, signin.LOCKED_TEXT)
        with self.assertLogs("hass.console", "WARNING") as log:
            self.assertEqual(self.replies(), [signin.LOCKED_TEXT])
        self.assertEqual((self.left(), len(log.output), "canary" in str(log.output)), ([], 21, False))

    def test_switched_off_they_are_thrown_away(self):
        self.store.new_link(MIKE, self.now)
        console_words.drop(self.repo.state, MCHAT, FOR_MIKE)
        self.switch(False)
        with self.assertLogs("hass.console", "WARNING"):
            console_words.collect(self.conv)
        self.assertEqual(self.conv.outbox.unsent(), [])
        self.assertEqual((self.replies(), self.left()), ([], []))

    def test_only_current_console_chats_can_reach_the_outbox(self):
        self.store.new_link(GRAHAM, self.now)
        self.switch(True, {"graham": GCHAT})   # Mike is still an owner in Hass's settings, but not of the console
        for chat in (MCHAT, f"iMessage;-;{OTHER}", GCHAT):
            console_words.drop(self.repo.state, chat, FOR_MIKE)
        with mock.patch.object(console_words.LOG, "warning"):
            console_words.collect(self.conv)   # do not flush: that could hide a wrongly queued text
        self.assertEqual([row["chat"] for row in self.conv.outbox.unsent()], [GCHAT])
        self.assertEqual(self.left(), [])
        self.assertEqual(self.replies(), [FOR_MIKE])

    def test_collect_only_looks_at_so_many_entries_even_if_none_is_a_text(self):
        folder = console_store.path_for(self.repo.state).parent
        folder.mkdir(mode=0o700)
        for n in range(10_000):
            (folder / f"other-{n}").touch()
        scan, looked = os.scandir, []

        @contextmanager
        def count(path):
            def counted(entries):
                for entry in entries:
                    looked.append(entry.name)
                    yield entry
            with scan(path) as entries:
                yield counted(entries)

        with mock.patch.object(os, "scandir", side_effect=count):
            console_words.collect(self.conv)
        self.assertEqual(len(looked), console_words.MOST)
        self.assertEqual(self.conv.outbox.unsent(), [])

    def test_when_collect_cannot_start_ordinary_replies_go_on(self):
        self.conv.outbox.add(MCHAT, "An ordinary reply.")
        with mock.patch.object(os, "scandir", side_effect=PermissionError("canary")), self.assertLogs("hass.console", "ERROR") as log:
            self.assertEqual(self.replies(), ["An ordinary reply."])
        self.assertEqual(log.output, ["ERROR:hass.console:texts were not collected: PermissionError"])

    def two(self):
        """The console on, and a text for each of the two."""
        self.turn(True)
        self.store.new_link(OTHER, self.now)
        console_words.drop(self.repo.state, MCHAT, FOR_MIKE)
        console_words.drop(self.repo.state, GCHAT, FOR_GRAHAM)

    def test_off_and_out_hold_wherever_a_text_is(self):
        """Switched off, or Mike taken out, while Hass collects, and while the text waits in the outbox because sending didn't work."""
        for name, rest in ((None, []), ("mike", [FOR_GRAHAM])):
            with self.subTest("while he collects", name=name):
                self.two()
                done, real = [], console_words.put

                def put(*args, **kw):
                    done or done.append(console_server.shut(self.repo.state, name))   # noqa: B023
                    return real(*args, **kw)   # noqa: B023
                with mock.patch.object(console_words, "put", put):
                    self.assertEqual((self.replies(), len(done)), (rest, 1))
            with self.subTest("in the outbox", name=name):
                self.two()
                with mock.patch.object(self.out, "send", side_effect=OSError("canary")), self.assertLogs("hass.console", "ERROR"):
                    self.assertEqual(self.replies(), [])
                self.assertEqual([row["text"] for row in self.conv.outbox.unsent()], [FOR_MIKE, FOR_GRAHAM])
                self.assertEqual(self.left(), [])
                console_server.shut(self.repo.state, name)
                self.assertEqual((self.replies(), self.replies()), (rest, []))
            self.assertNotIn(FOR_MIKE, [row["text"] for row in self.conv.db.execute("SELECT text FROM outbox")])

    def test_the_next_text_has_nothing_of_the_one_that_was_deleted(self):
        """It gets the same number. With what was noted for the old one it would run out, or be thrown away."""
        self.say("console", sender=MIKE, chat=MCHAT)
        [old] = [row["id"] for row in self.conv.db.execute("SELECT id FROM outbox")]
        self.conv.db.execute("DELETE FROM outbox WHERE id=?", (old,))   # as Hass does with a reply that can't be sent
        self.assertEqual(self.conv.outbox.add(MCHAT, "Hello."), old)
        self.switch(False)
        self.now += timedelta(hours=1)
        [said] = self.replies()
        self.assertTrue(said.endswith("Hello."), said)

    def before(self, *rows):
        """The outbox and the table as #900 left them, without the trigger: (text or None when it was deleted, when its marker ends)."""
        self.conv.db.execute("DROP TABLE IF EXISTS console_text")
        self.conv.db.execute("DROP TRIGGER IF EXISTS console_text_gone")
        self.conv.db.execute("DELETE FROM outbox WHERE id>0")
        self.conv.db.execute("CREATE TABLE console_text(outbox_id INTEGER PRIMARY KEY, until TEXT NOT NULL)")
        for number, (text, until) in enumerate(rows, 1):
            if text is not None:
                self.conv.db.execute("INSERT INTO outbox(id, chat, text, attachments, created_at) VALUES(?,?,?,'[]',?)", (number, MCHAT, text, self.now.isoformat()))
            self.conv.db.execute("INSERT INTO console_text VALUES(?,?)", (number, until.isoformat()))

    def real_ones(self):
        """The two texts with a secret as Hass and the sign-in page write them, not copied here: when their words change, WHOLE has to know."""
        self.say("console", sender=MIKE, chat=MCHAT)
        [link] = [row["text"] for row in self.conv.db.execute("SELECT text FROM outbox")]
        said = []
        signin._send_code(SimpleNamespace(text=lambda who, words, until: said.append(words), store=self.store, now=self.now))(MCHAT, "012345")
        return link, *said

    def test_a_file_from_before(self):
        """What waits and has a secret goes out and is wiped, or runs out; a marker whose text is gone does nothing."""
        link, code = self.real_ones()
        soon, over = self.now + timedelta(minutes=5), self.now
        self.before((link, soon), (code, soon), (code, over), (None, soon))
        self.conv = self.open()   # the new version
        console_words.drop(self.repo.state, MCHAT, signin.PASSWORD_TEXT)
        self.assertEqual(self.replies(), [link, code, console_words.LATE, signin.PASSWORD_TEXT])
        self.assertEqual((self.replies(), self.left()), ([], []))
        self.assertEqual([row["text"] for row in self.conv.db.execute("SELECT text FROM outbox ORDER BY id")], 3 * [console_words.SENT] + [signin.PASSWORD_TEXT])

    def test_an_old_link_does_not_go_out_once_it_is_off(self):
        link, code = self.real_ones()
        self.before((link, self.now + timedelta(minutes=5)), (code, self.now + timedelta(minutes=5)))
        self.turn(False)   # opens it, as the new version
        self.assertEqual(self.replies(), [])

    def test_an_ordinary_reply_gets_nothing_of_an_old_marker(self):
        """The console off. These took the numbers of deleted links before the new version started, also some that talk about the console. The last number is taken after it."""
        link, code = self.real_ones()
        ordinary = ["One.", "The help page says your Avocado Shack console is off.", "Open https://shop.example/admin/link# in your browser.", "Is this it? " + link, code + " Is that right?",
                    link.rsplit("#", 1)[0] + "#...", code.replace("012345", "off")]
        self.before(*((text, self.now) for text in ordinary), (None, self.now))
        self.turn(False)
        self.assertEqual(self.conv.outbox.add(MCHAT, "Two."), len(ordinary) + 1)
        self.assertEqual(self.replies(), ordinary + ["Two."])

    def test_off_and_out_wait_for_a_text_that_is_just_going_out(self):
        """Hass has seen that Mike may get it. Whoever switches him off now is done only when the text is gone, never before."""
        for name in (None, "mike"):
            with self.subTest(name=name):
                self.turn(True)
                self.store.new_link(OTHER, self.now)
                console_words.drop(self.repo.state, MCHAT, FOR_MIKE)
                console_words.collect(self.conv)   # the next settings check is inside hand_over
                order, real, send, here = [], console_settings.settings, self.out.send, threading.current_thread()

                def off():
                    console_server.shut(self.repo.state, name)   # noqa: B023
                    order.append("off")   # noqa: B023
                other = threading.Thread(target=off)

                def settings(state):
                    got = real(state)   # noqa: B023
                    if threading.current_thread() is here and other.ident is None:   # noqa: B023
                        other.start()   # noqa: B023
                        other.join(1)   # noqa: B023 - time enough to finish, if anything lets it
                    return got

                def sends(*args):
                    order.append("sent")   # noqa: B023
                    return send(*args)   # noqa: B023
                with mock.patch.object(console_settings, "settings", settings), mock.patch.object(self.out, "send", sends):
                    self.assertEqual(self.replies(), [FOR_MIKE])
                    other.join()
                self.assertEqual(order, ["sent", "off"])

    def test_a_busy_sign_in_file_holds_up_only_its_own_texts(self):
        self.two()
        self.say("sign out everywhere", sender=MIKE, chat=MCHAT)
        with closing(sqlite3.connect(console_store.path_for(self.repo.state), isolation_level=None)) as busy:
            busy.execute("BEGIN EXCLUSIVE")
            [other] = self.replies()
            self.assertIn("You are signed out", other)
        self.assertEqual((self.replies(), self.replies()), ([FOR_MIKE, FOR_GRAHAM], []))

    def test_a_text_is_never_repeated_and_never_stops_the_others(self):
        self.store.new_link(MIKE, self.now)
        console_words.drop(self.repo.state, MCHAT, FOR_MIKE)
        self.say("console", sender=MIKE, chat=MCHAT)
        with mock.patch.object(console_words.os, "unlink", side_effect=PermissionError), self.assertLogs("hass.console", "ERROR"):
            first = self.replies()
        self.assertEqual((len(first), FOR_MIKE in first, len(self.left())), (1, False, 1))   # it can't be taken away, so it isn't sent
        self.assertEqual((self.replies(), self.replies()), ([FOR_MIKE], []))

    def test_a_console_send_failure_leaves_it_pending_and_does_not_stop_a_reply(self):
        self.store.new_link(MIKE, self.now)
        console_words.drop(self.repo.state, MCHAT, CODE, until=self.now + timedelta(minutes=5))
        console_words.collect(self.conv)
        self.conv.outbox.add(MCHAT, "An ordinary reply.")
        send = self.out.send

        def cannot_send_code(chat, words, attachments):
            if words == CODE:
                raise OSError(words)
            return send(chat, words, attachments)

        with mock.patch.object(self.out, "send", side_effect=cannot_send_code), self.assertLogs("hass.console", "ERROR") as log:
            self.assertEqual(self.replies(), ["An ordinary reply."])
        self.assertEqual(log.output, ["ERROR:hass.console:a console text was not sent: OSError"])
        self.assertEqual([row["text"] for row in self.conv.outbox.unsent()], [CODE])
        self.assertEqual((self.replies(), self.replies()), ([CODE], []))

    def test_console_texts_never_take_the_place_of_a_reply_to_graham(self):
        """The real relay, while the Mac is away: of his replies it takes two and no more, and Hass drops one that it refuses. That stays as it is without a console."""
        self.turn(True)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = relay.RelayStore(folder)
        self.addCleanup(store.db.close)
        sender = relay.RelaySender(store, MCHAT, lambda: int(self.now.timestamp()), g_chat=GCHAT)

        def waiting(chat=GCHAT):
            return [text for (text,) in store.db.execute("SELECT text FROM relay WHERE chat=? AND acked_at IS NULL ORDER BY id", (chat,))]
        self.say("console", sender=GRAHAM, chat=GCHAT)
        self.conv.flush(sender)
        [first] = waiting()
        for _ in range(2):   # he asks again, and once more
            self.say("console", sender=GRAHAM, chat=GCHAT)
            self.conv.flush(sender)
        self.assertEqual(waiting(), [first])
        [last] = self.conv.outbox.unsent()   # the second one is gone: it was ended by the third
        replies = ["One reply.", "Another reply."]
        for words in replies:
            self.conv.outbox.add(GCHAT, words)
        self.assertEqual((self.conv.flush(sender), waiting()), (2, [first, *replies]))
        self.assertEqual([row["id"] for row in self.conv.outbox.unsent()], [last["id"]])
        self.conv.outbox.add(GCHAT, "A third one.")
        self.assertEqual((self.conv.flush(sender), waiting()), (0, [first, *replies]))   # refused, as ever
        self.assertEqual([row["id"] for row in self.conv.outbox.unsent()], [last["id"]])
        store.db.execute("UPDATE relay SET acked_at=1")   # the Mac is back
        self.assertEqual((self.conv.flush(sender), waiting()), (1, [last["text"]]))
        self.assertIsNotNone(self.store.redeem(last["text"].rsplit("#", 1)[1], self.now))
        for _ in range(3):   # in an owner's chat there is no such limit
            console_words.drop(self.repo.state, MCHAT, FOR_MIKE)
        self.assertEqual((self.conv.flush(sender), waiting(MCHAT)), (3, [FOR_MIKE] * 3))

    def test_after_off_a_console_text_costs_graham_no_reply_and_does_not_stay(self):
        """He asks for a link and signs out, the Mac is away, then the console is switched off: his next reply goes, and what the console still had for him is gone at once."""
        self.turn(True)
        store = relay.RelayStore(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.addCleanup(store.db.close)
        sender = relay.RelaySender(store, MCHAT, lambda: int(self.now.timestamp()), g_chat=GCHAT)
        self.say("console", sender=GRAHAM, chat=GCHAT)
        self.assertEqual(self.conv.flush(sender), 1)
        console_words.drop(self.repo.state, GCHAT, FOR_GRAHAM)
        for _ in range(3):
            self.say("sign out everywhere", sender=GRAHAM, chat=GCHAT)
        self.assertEqual(self.conv.flush(sender), 0)
        self.assertEqual(len(self.conv.outbox.unsent()), 2)   # the notice and one answer wait for the link's place
        self.switch(False)
        self.say("sign out everywhere", sender=GRAHAM, chat=GCHAT)
        replies = ["One reply.", "Another reply."]
        for words in replies:
            self.conv.outbox.add(GCHAT, words)
        with self.assertLogs("hass.console", "WARNING"):
            self.assertEqual(self.conv.flush(sender), 2)
        self.assertEqual((store.unacked(GCHAT), store.unacked(GCHAT, aside=True)), (2, 1))
        self.assertEqual([text for (text,) in store.db.execute("SELECT text FROM relay ORDER BY id")][1:], replies)
        [answer] = self.conv.outbox.unsent()   # only this: it takes nothing away from anybody, and he should hear it
        store.db.execute("UPDATE relay SET acked_at=1")   # the Mac is back
        self.assertEqual(self.conv.flush(sender), 1)
        self.assertIn("You are signed out of the console", store.db.execute("SELECT text FROM relay ORDER BY id DESC").fetchone()[0])
        self.assertEqual((answer["text"], self.conv.outbox.unsent()), (store.db.execute("SELECT text FROM relay ORDER BY id DESC").fetchone()[0], []))

    def test_an_answer_that_cannot_go_holds_up_nobody(self):
        """It goes behind the ordinary replies, and when it can't be sent it waits like the console's other texts."""
        self.turn(True)
        sent = []

        def send(chat, words, attachments):
            if "signed out" in words:
                raise OSError("canary")
            sent.append((chat, words))
        for who, chat in ((MIKE, MCHAT), (GRAHAM, GCHAT)):
            self.say("sign out everywhere", sender=who, chat=chat)
        self.conv.outbox.add(MCHAT, "One reply.")
        self.conv.outbox.add(GCHAT, "Another reply.")
        with mock.patch.object(self.out, "send", side_effect=send), self.assertLogs("hass.console", "ERROR") as log:
            self.assertEqual(self.conv.flush(self.out), 2)
        self.assertNotIn("canary", str(log.output))
        self.assertEqual(sent, [(MCHAT, "One reply."), (GCHAT, "Another reply.")])
        self.assertEqual([row["chat"] for row in self.conv.outbox.unsent()], [MCHAT, GCHAT])
        self.conv.outbox.add(MCHAT, "One more.")
        with mock.patch.object(self.out, "send", side_effect=lambda chat, words, attachments: sent.append((chat, words))):
            self.assertEqual(self.conv.flush(self.out), 3)
        self.assertEqual(sent[2], (MCHAT, "One more."))   # before the two older answers

    def test_a_fault_in_the_look_for_an_answer_drops_no_reply(self):
        self.turn(True)
        self.conv.outbox.add(GCHAT, "An ordinary reply.")
        for name in ("is_answer", "is_checked"):
            with self.subTest(name), mock.patch.object(console_words, name, side_effect=sqlite3.OperationalError("canary")), self.assertRaises(sqlite3.OperationalError):
                self.conv.flush(self.out)
            self.assertEqual(len(self.conv.outbox.unsent()), 1)
        self.assertEqual(self.conv.flush(self.out), 1)

    def test_every_answer_to_a_console_word_is_counted_apart(self):
        """Too many links, and a sign-in file that can't be used. And a number that is free again gives the next reply nothing of it."""
        self.turn(True)
        store = relay.RelayStore(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.addCleanup(store.db.close)
        sender = relay.RelaySender(store, MCHAT, lambda: int(self.now.timestamp()), g_chat=GCHAT)
        for error, words in ((console_store.TooMany(), console_words.OFTEN), (OSError(), console_words.BROKEN)):
            with self.subTest(words), mock.patch.object(console_store.Store, "new_link", side_effect=error):
                self.say("console", sender=GRAHAM, chat=GCHAT)
                self.assertEqual(self.conv.flush(sender), 1)
                self.assertEqual((store.unacked(GCHAT), store.unacked(GCHAT, aside=True)), (0, 1))
                self.assertEqual(store.db.execute("SELECT text FROM relay ORDER BY id DESC").fetchone(), (words,))
                store.db.execute("UPDATE relay SET acked_at=1")
        self.say("sign out everywhere", sender=GRAHAM, chat=GCHAT)
        [row] = self.conv.outbox.unsent()
        self.conv.db.execute("DELETE FROM outbox WHERE id=?", (row["id"],))
        self.assertEqual(self.conv.outbox.add(GCHAT, "An ordinary reply."), row["id"])
        self.assertEqual(self.conv.flush(sender), 1)
        self.assertEqual((store.unacked(GCHAT), store.unacked(GCHAT, aside=True)), (1, 0))

    def test_what_cannot_go_to_one_person_does_not_keep_the_other_waiting(self):
        self.two()
        send = self.out.send

        def not_to_mike(chat, words, attachments):
            if chat == MCHAT:
                raise OSError("canary")
            return send(chat, words, attachments)
        with mock.patch.object(self.out, "send", side_effect=not_to_mike), self.assertLogs("hass.console", "ERROR"):
            self.assertEqual(self.replies(), [FOR_GRAHAM])
        self.assertEqual(self.replies(), [FOR_MIKE])

    def test_a_busy_sign_in_file_is_waited_for_once_a_round(self):
        self.two()
        console_words.drop(self.repo.state, MCHAT, FOR_MIKE)
        self.conv.outbox.add(MCHAT, "An ordinary reply.")
        with mock.patch.object(console_store.Store, "unchanged", return_value=nullcontext(None)) as asked:   # as when its time is up
            self.assertEqual(self.replies(), ["An ordinary reply."])
        asked.assert_called_once()
        self.assertEqual(self.replies(), [FOR_MIKE, FOR_GRAHAM, FOR_MIKE])

    def test_an_ordinary_send_failure_still_stops_the_replies_behind_it(self):
        for words in ("First reply.", "Second reply."):
            self.conv.outbox.add(MCHAT, words)
        with mock.patch.object(self.out, "send", side_effect=OSError("canary")) as send, self.assertRaises(OSError):
            self.replies()
        send.assert_called_once()
        self.assertEqual(self.replies(), ["First reply.", "Second reply."])

    def test_a_damaged_sign_in_file_stops_neither_the_others_nor_off(self):
        """The console can do what it likes to its own folder. A text of its own that waits is thrown away then; Hass's go on, and it can be switched off."""
        path = console_store.path_for(self.repo.state)
        for why, spoil in (("not a database", lambda: path.write_bytes(b"canary" * 999)), ("open to others", lambda: path.parent.chmod(0o755)),
                           ("a link", lambda: (path.unlink(), path.symlink_to("elsewhere"))), ("not to be read", lambda: path.chmod(0)),
                           ("a folder nobody may enter", lambda: path.parent.chmod(0)), ("a folder that takes no new file", lambda: (path.unlink(), path.parent.chmod(0o500)))):
            for name in (None, "mike"):
                with self.subTest(why, name=name):
                    self.two()
                    console_words.collect(self.conv)   # so they wait in the outbox
                    self.conv.outbox.add(MCHAT, "An ordinary reply.")
                    spoil()
                    with self.assertLogs("hass.console", "WARNING"):
                        self.assertEqual(self.replies(), ["An ordinary reply."])
                    console_server.shut(self.repo.state, name)
                    if name is None:
                        self.assertRaises(console_server.Off, console_server.settings, self.repo.state)
                    else:
                        self.assertEqual(set(console_server.settings(self.repo.state)[2]), {"graham"})
                    self.assertEqual(self.left(), [])
                    for aside in path.parent.parent.glob("console-damaged-*"):
                        aside.chmod(0o700)   # so the test can clear up
                    self.now += timedelta(hours=2)

    def aside(self):
        return len(list(Path(self.repo.state).glob("console-damaged-*")))

    def test_off_with_a_file_that_can_be_read_but_has_other_tables(self):
        path = console_store.path_for(self.repo.state)
        for n, name in enumerate((None, "mike"), 1):
            with self.subTest(name=name):
                self.two()
                path.unlink()
                with closing(sqlite3.connect(path)) as db:
                    db.execute("CREATE TABLE sessions(other)")
                path.chmod(0o600)
                console_server.shut(self.repo.state, name)
                self.assertEqual(self.aside(), n)
                if name is None:
                    self.assertRaises(console_server.Off, console_server.settings, self.repo.state)
                else:
                    self.assertEqual(set(console_server.settings(self.repo.state)[2]), {"graham"})

    def test_a_file_that_is_only_busy_is_not_set_aside(self):
        """Else everybody's passkey would be gone because of one slow visitor, or a full disk."""
        self.two()
        with closing(sqlite3.connect(console_store.path_for(self.repo.state), isolation_level=None)) as busy, mock.patch.object(console_store.Store, "__init__", autospec=True) as init:
            real = console_store.path_for(self.repo.state)
            init.side_effect = lambda it, *_: it.__dict__.update(_path=real, _wait=lambda: 0, _people=None)
            busy.execute("BEGIN IMMEDIATE")
            self.assertRaisesRegex(sqlite3.OperationalError, "locked", console_server.shut, self.repo.state)
        full = sqlite3.OperationalError("full")
        full.sqlite_errorcode = sqlite3.SQLITE_FULL
        with mock.patch.object(console_store.Store, "shut", side_effect=full):
            self.assertRaises(sqlite3.OperationalError, console_server.shut, self.repo.state)
        self.assertEqual((self.aside(), len(console_server.settings(self.repo.state)[2])), (0, 2))

    def test_settings_that_cannot_be_written_leave_the_sign_in_file_alone(self):
        """It is healthy: else everybody's passwords and passkeys would be gone, and the console still on."""
        path = console_store.path_for(self.repo.state)
        for name in (None, "mike"):
            with self.subTest(name=name):
                self.two()
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("INSERT OR REPLACE INTO passkeys(id, who, key, count, made) VALUES(x'01', ?, x'02', 0, 0)", (GCHAT,))
                with mock.patch.object(console_server.editor, "_write_json", side_effect=PermissionError) as wrote:
                    self.assertRaises(PermissionError, console_server.shut, self.repo.state, name)
                self.assertEqual((wrote.call_count, self.aside()), (1, 0))
                self.assertEqual(set(console_server.settings(self.repo.state)[2]), {"mike", "graham"})
                console_server.shut(self.repo.state, name)   # and once they can be written, it works
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual((db.execute("SELECT count(*) FROM passkeys").fetchone()[0], self.aside()), (1, 0))

    def test_the_hour_counts_what_was_handed_over(self):
        """While sending doesn't work no more than an hour's worth waits, and when it works again they don't go out together with as many new ones."""
        self.store.new_link(MIKE, self.now)
        most = console_words.AN_HOUR
        for _ in range(3):   # three hours in which nothing goes
            self.now += timedelta(minutes=61)
            for _ in range(most):
                console_words.drop(self.repo.state, MCHAT, FOR_MIKE)
            with mock.patch.object(self.out, "send", side_effect=OSError("canary")) as send, self.assertLogs("hass.console", "WARNING"):
                self.assertEqual(self.replies(), [])   # what didn't go doesn't count
            self.assertEqual((send.call_count, len(self.conv.outbox.unsent())), (1, most))   # one try a round for him, however many wait
        console_words.drop(self.repo.state, GCHAT, FOR_GRAHAM)
        self.conv.outbox.add(MCHAT, "An ordinary reply.")
        said = self.replies()
        self.assertEqual((said[0], sum(FOR_MIKE in one for one in said), said[-1]), ("An ordinary reply.", most, FOR_GRAHAM))
        for minutes, goes in ((59, 0), (2, 1)):
            self.now += timedelta(minutes=minutes)
            console_words.drop(self.repo.state, MCHAT, FOR_MIKE)
            self.assertEqual(len(self.replies()), goes, minutes)

    def test_two_that_send_at_once_and_one_that_breaks_off_share_the_hour(self):
        self.store.new_link(MIKE, self.now)
        console_words.drop(self.repo.state, MCHAT, FOR_MIKE)
        with mock.patch.object(self.out, "send", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.replies()   # it may have gone: this one counts
        with closing(sqlite3.connect(self.repo.state / "conversation.sqlite3", isolation_level=None)) as other:
            got = [console_words._note(db, MCHAT, self.now) is not None for _ in range(console_words.AN_HOUR) for db in (self.conv.db, other)]
            self.assertEqual(sum(got), console_words.AN_HOUR - 1)
            self.assertIsNotNone(console_words._note(other, GCHAT, self.now))
        with self.assertLogs("hass.console", "WARNING"):
            self.assertEqual(self.replies(), [])

    def test_a_flood_ends(self):
        self.store.new_link(MIKE, self.now)
        for _ in range(console_words.AN_HOUR + 5):
            console_words.drop(self.repo.state, MCHAT, FOR_MIKE)
        console_words.drop(self.repo.state, GCHAT, FOR_GRAHAM)
        with self.assertLogs("hass.console", "WARNING") as log:
            self.assertEqual(self.replies(), [FOR_MIKE] * console_words.AN_HOUR + [FOR_GRAHAM])
        self.assertEqual((len(log.output), self.left()), (5, []))
        self.now += timedelta(minutes=61)
        console_words.drop(self.repo.state, MCHAT, FOR_MIKE)
        self.assertEqual(self.replies(), [FOR_MIKE])

    def test_no_more_than_a_hundred_wait(self):
        self.store.new_link(MIKE, self.now)
        with mock.patch.object(console_words, "MOST", 2):
            console_words.drop(self.repo.state, MCHAT, FOR_MIKE)
            console_words.drop(self.repo.state, MCHAT, FOR_MIKE)
            self.assertRaises(OSError, console_words.drop, self.repo.state, MCHAT, FOR_MIKE)

    def test_the_text_ends_when_the_link_does(self):
        """Not a second later: also when making the link took a while, and between two whole seconds."""
        self.now = self.now.replace(microsecond=900_000)
        began, real = self.now, console_store._hash

        def slow(secret):   # inside new_link
            self.now = began + timedelta(seconds=40)
            return real(secret)
        with mock.patch.object(console_store, "_hash", slow):
            self.say("console", sender=MIKE, chat=MCHAT)
        [secret] = [r[0].rsplit(START, 1)[1] for r in self.conv.db.execute("SELECT text FROM outbox")]
        end = datetime.fromisoformat(self.conv.db.execute("SELECT until FROM console_text").fetchone()[0])
        self.assertEqual(end, began.replace(microsecond=0) + timedelta(minutes=10))
        self.now = end
        self.assertIsNone(self.store.redeem(secret, self.now))
        self.assertIn(console_words.LATE, self.replies()[0])
        self.now = end - timedelta(seconds=1)
        self.assertIsNotNone(self.store.redeem(secret, self.now))

    def test_sent_and_wiped_is_one_write(self):
        """When it fails, the text is not marked as sent, so it is looked at again: never sent and kept."""
        self.say("console", sender=MIKE, chat=MCHAT)
        self.conv.db.execute(f"CREATE TRIGGER broken BEFORE UPDATE ON outbox WHEN NEW.text = '{console_words.SENT}' BEGIN SELECT RAISE(ABORT, 'disk'); END")
        self.assertRaises(sqlite3.DatabaseError, self.replies)
        [(text, sent)] = self.conv.db.execute("SELECT text, sent_at FROM outbox").fetchall()
        self.assertEqual((START in text, sent), (True, None))
        self.conv.db.execute("DROP TRIGGER broken")
        self.conv = self.open()   # started again, later
        self.now += timedelta(hours=1)
        self.assertIn(console_words.LATE, self.replies()[-1])
        [(text, sent)] = self.conv.db.execute("SELECT text, sent_at FROM outbox").fetchall()
        self.assertEqual((text, sent is None), (console_words.SENT, False))

    def test_a_pasted_link_loses_its_secret_first(self):
        secret, said = self.link(), []
        with mock.patch.object(transcript, "safe", side_effect=lambda state, **event: said.append(event)):
            self.text(f"is this right? {START}{secret} thanks")
        self.assertTrue(said and self.asked)
        for kept in (repr(said), repr(self.asked)):
            self.assertNotIn(secret, kept)
            self.assertIn("/admin/link#... thanks", kept)

    def test_it_works_while_changes_are_paused_and_a_message_twice_is_one_link(self):
        self.text("stop changes")
        self.assertEqual(self.text("console", pid="same")[0], "console-link")
        self.assertEqual(self.text("console", pid="same"), ("duplicate", []))
        self.assertEqual(self.conv.db.execute("SELECT disposition FROM messages WHERE provider_id='same'").fetchone()[0], "console-link")
