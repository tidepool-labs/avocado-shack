"""AGE-10269: `mail the newsletter` in the chat. Invented words, a temporary folder, an injected clock, a stand-in service on this machine; nothing is mailed.
Run: python3 -B -m unittest hass.tests.test_club_letter

Believable bugs caught: a letter mailed on the yes for the website, on an old code, for a stranger, or twice; other words mailed than those he approved; the
rest still going out after an undo, a stop or a pause; "everybody has it" when readers still wait; a service that is down asked every second, or forgotten.
"""
import contextlib
import json
import re
import sqlite3
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock
import threading
import unittest

from hass import club, club_letter, editor, relay
from hass.skills import testkit
from hass.tests import test_simple_brain as owner
from hass.tests.test_conversation import ConversationTestCase, GROUP
from hass.tests.test_writer_newsletter import add_archive

MIKE, OTHER = "mike@shop.example", "other@shop.example"
MCHAT = f"iMessage;-;{MIKE}"
KEY = "not-a-real-key-" * 3


class Service(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append((self.path, self.headers["Authorization"], body))
        status, said = self.server.says.pop(0) if self.server.says else (200, {"sent": 3, "waiting": 0, "unsure": 0, "stopped": None})
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(said).encode())

    def log_message(self, *args): pass


class MailTheLetter(ConversationTestCase):
    def setUp(self):
        super().setUp()
        self.interp.interpret = lambda text, *a, **kw: {"unsupported": "Sorry, I can't do that yet."}
        self.http = HTTPServer(("127.0.0.1", 0), Service)
        self.http.seen, self.http.says = [], []
        thread = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        for undo in (thread.join, self.http.server_close, self.http.shutdown): self.addCleanup(undo)
        patch = mock.patch.object(club, "SERVICE", f"http://127.0.0.1:{self.http.server_port}")
        patch.start()
        self.addCleanup(patch.stop)
        self.key = self.repo.state / "club-key"
        self.key.write_text(KEY + "\n", "ascii")
        self.key.chmod(0o600)
        self.today = self.now.date().isoformat()
        self.letter("Good evening from Cambria.", "Michael")
        self.turn({"keyFile": str(self.key), "letters": True})

    def turn(self, block):
        self.set_settings({"ownerSenders": [MIKE], "ownerChats": [MCHAT], "approvalTtlSeconds": 600, **({"club": block} if block else {})})
        self.conv = self.open()

    def letter(self, *paragraphs, day=None):
        path = editor._load(str(self.repo.state))[2] / "hass" / "content" / "store.json"
        path.write_text(json.dumps({**json.loads(path.read_text("utf-8")), "newsletters": [{"date": day or self.today, "paragraphs": list(paragraphs)}] if paragraphs else []}), "utf-8")

    def text(self, words, who=MIKE, chat=None, **kw):
        kind = self.say(words, sender=who, chat=chat or f"iMessage;-;{who}", **kw)
        return kind, " ".join(self.replies())

    def round(self, **later):
        self.now += timedelta(**later)
        club_letter.tick(self.conv)
        return self.replies()

    def approved(self):
        code = re.search(r"mail (\d{6})", self.text("Mail the newsletter")[1])[1]
        kind, said = self.text(f"mail {code}")
        self.assertIn("going out now", said)
        return code

    def test_his_two_words_and_then_everybody_once(self):
        for words in ("mail the newsletter", "Email the letter to the readers.", "mail out my newsletter to everyone"):
            kind, said = self.text(words)
            self.assertEqual(kind, "club-letter", words)
        for part in ("Good evening from Cambria.\n\nMichael", "A letter from Michael, ", "everyone on the newsletter list", "confirms after the mailing began gets the next one", "can't be taken back"): self.assertIn(part, said)
        self.assertEqual((self.round(), self.http.seen), ([], []))   # asked, not approved
        code = self.approved()
        self.assertEqual(self.http.seen, [])   # not inside his message's transaction
        self.http.says = [(200, {"sent": 75, "waiting": 30, "unsure": 0, "stopped": None}), (200, {"sent": 75, "waiting": 30, "unsure": 0, "stopped": None}),
                          (200, {"sent": 75, "waiting": 0, "unsure": 30, "stopped": "no clear answer"}), (200, {"sent": 105, "waiting": 0, "unsure": 0, "stopped": None})]
        self.assertEqual([self.round(), self.round(seconds=59), len(self.http.seen)], [[], [], 1])
        self.assertEqual([self.round(seconds=1), self.round(minutes=59), len(self.http.seen)], [[], [], 2])   # no step forward: an hour
        self.assertEqual([self.round(minutes=1), len(self.http.seen)], [[], 3])
        [said] = self.round(hours=1)
        self.assertIn("I'm done mailing the letter of", said)
        self.assertEqual([self.round(hours=9), len(self.http.seen)], [[], 4])
        body = {"list": "newsletter", "id": self.today, "text": "Good evening from Cambria.\n\nMichael", "subject": self.http.seen[0][2]["subject"]}
        self.assertRegex(body["subject"], r"^A letter from Michael, [A-Z][a-z]+ \d+, \d{4}$")
        self.assertEqual(self.http.seen, [("/hass/issue", f"Bearer {KEY}", body)] * 4)
        self.assertIn("I'm done mailing the letter of", self.text("mail the newsletter")[1])
        self.assertIn("I'm done mailing the letter of", self.text(f"mail {code}")[1])   # the used code tells the same
        self.assertEqual([self.round(hours=1), len(self.http.seen)], [[], 4])

    def test_nobody_else_no_old_code_and_not_the_yes_for_the_website(self):
        code = re.search(r"mail (\d{6})", self.text("mail the newsletter")[1])[1]
        wrong = "100000" if code != "100000" else "100001"
        self.assertNotEqual(self.text("mail the newsletter", who=OTHER)[0], "club-letter")
        self.assertNotEqual(self.text("mail the newsletter", who=OTHER, chat=MCHAT)[0], "club-letter")
        for words, how in ((f"mail {code}", {"who": OTHER}), (f"mail {code}", {"who": OTHER, "chat": MCHAT}), (f"mail {code}", {"chat": GROUP}), (f"mail {code}", {"kind": "edited"}), (f"mail {code}", {"from_me": True}),
                           (f"yes {code}", {}), ("yes", {}), (code, {}), (f"mail {wrong}", {}), (f"mail {code} please don't", {})):
            with self.subTest(words=words, how=how):
                self.text(words, **how)
                self.assertEqual((self.round(), self.http.seen), ([], []))
        self.now += timedelta(seconds=601)
        self.assertIn("isn't open any more", self.text(f"mail {code}")[1])
        self.assertEqual((self.round(), self.http.seen), ([], []))
        for block in (None, {"keyFile": str(self.key)}, {"keyFile": str(self.key), "letters": "yes"}):   # off
            self.turn(block)
            self.assertNotEqual(self.text("mail the newsletter")[0], "club-letter")

    def test_only_the_words_he_approved(self):
        code = re.search(r"mail (\d{6})", self.text("mail the newsletter")[1])[1]
        self.letter("Other words.")
        self.assertIn("has changed", self.text(f"mail {code}")[1])
        self.assertEqual((self.round(), self.http.seen), ([], []))
        self.approved()
        self.http.says = [(200, {"sent": 75, "waiting": 5, "unsure": 0, "stopped": None})]
        self.round()
        self.letter()   # he undid it on the website
        [said] = self.round(minutes=1)
        self.assertIn("75 readers", said)
        self.assertEqual([self.round(hours=2), len(self.http.seen)], [[], 1])
        self.assertIn("no newsletter from you", self.text("mail the newsletter")[1])
        self.letter("Old.", day="2026-01-01")
        self.assertIn("within 14 days", self.text("mail the newsletter")[1])

    def test_stop_pause_and_switched_off(self):
        self.approved()
        self.http.says = [(200, {"sent": 75, "waiting": 5, "unsure": 0, "stopped": None})] * 2
        self.round()
        self.assertIn("isn't finished yet", self.text("mail the newsletter")[1])
        self.text("pause changes")
        self.assertEqual([self.round(hours=2), len(self.http.seen)], [[], 1])
        self.text("resume changes")
        self.turn(None)
        self.assertEqual([self.round(hours=2), len(self.http.seen)], [[], 1])
        self.turn({"keyFile": str(self.key), "letters": True})
        self.assertIn("75 readers", self.text("stop mailing")[1])
        self.assertEqual([self.round(hours=2), len(self.http.seen)], [[], 1])
        self.assertIn("No letter is going out", self.text("stop mailing")[1])
        self.approved()   # he may go on: the service knows who has it
        self.http.says = [(200, {"sent": 80, "waiting": 9, "unsure": 0}), (200, {"sent": 89, "waiting": 0, "unsure": 0})]
        call = club_letter._call

        def meanwhile(*args):   # he stops it while a call is on its way
            self.assertFalse(self.conv.db.in_transaction)
            self.text("stop mailing")
            return call(*args)
        with mock.patch.object(club_letter, "_call", meanwhile): self.assertIn("80 readers", self.round()[0])   # what was on its way is told too
        self.assertEqual([self.round(hours=2), len(self.http.seen)], [[], 2])
        self.assertIn("80 readers", self.stopped_again())
        self.approved()
        self.http.says = [(200, {"sent": 89, "waiting": 0, "unsure": 0})]
        self.assertIn("89 readers", self.round()[0])

    def stopped_again(self):
        self.approved()
        return self.text("stop mailing")[1]

    def test_a_used_code_and_an_empty_list(self):
        code = self.approved()
        self.assertIn("isn't finished yet", self.text(f"mail {code}")[1])
        self.http.says = [(200, {"sent": 0, "waiting": 0, "unsure": 0})]
        self.assertIn("nobody to send the letter", self.round()[0])
        code = self.approved()   # somebody may have signed up since
        self.assertIn("3 readers", self.round()[0])
        self.letter("Another.", day=(self.now.date() + timedelta(days=1)).isoformat())
        self.now += timedelta(days=1)
        code = self.approved()
        self.http.says = [(200, {"sent": 75, "waiting": 5, "unsure": 0})]
        self.round()
        self.text("stop mailing")
        said = self.text(f"mail {code}")[1]
        self.assertIn("isn't open any more", said)
        self.assertNotIn("othing was mailed", said)   # 75 have it
        self.assertEqual([self.round(hours=2), len(self.http.seen)], [[], 3])

    def test_a_stop_counts_also_while_it_is_switched_off(self):
        self.approved()
        self.turn(None)
        self.assertIn("Stopped", self.text("stop mailing")[1])
        self.assertNotEqual(self.text("stop mailing")[0], "club-letter")   # nothing to stop: words like any others
        self.turn({"keyFile": str(self.key), "letters": True})
        self.assertEqual([self.round(hours=2), self.http.seen], [[], []])

    def test_only_one_version_of_a_days_letter(self):
        """The service keeps the first words it gets for a day, also when nobody is on the list. So other words are never offered."""
        for said, had in (({"sent": 75, "waiting": 5, "unsure": 5}, "marked it as sent to 75 readers on the list, but I didn't always get a clear answer, so fewer or more readers may have it"),
                          ({"sent": 0, "waiting": 0, "unsure": 0}, "marked it as sent to 0 readers on the list.")):
            with self.subTest(said=said):
                self.now += timedelta(days=1)
                day = self.now.date().isoformat()
                self.letter("The first words.", day=day)
                self.approved()
                self.http.says = [(200, said)]
                self.round()
                self.text("stop mailing")
                self.assertIn(had, self.stopped_again())   # the same words: he may go on
                self.letter("Other words.", day=day)
                told = self.text("mail the newsletter")[1]
                for part in ("with other words", "only one version", had): self.assertIn(part, told)
                self.assertNotIn("To send it", told)

    def test_words_that_were_never_sent_may_change(self):
        self.approved()
        self.text("stop mailing")
        self.letter("Other words.")
        self.approved()
        self.round()
        self.assertEqual([seen[2]["text"] for seen in self.http.seen], ["Other words."])

    def test_a_crash_during_a_call_leaves_the_doubt(self):
        """The service took the batch, Hass died before it knew. A day later the service counts it as sent, whoever got it."""
        for hours, sure in ((1, True), (25, False)):
            with self.subTest(hours=hours):
                self.now += timedelta(days=1)
                self.letter(f"Letter {hours}.", day=self.now.date().isoformat())
                self.approved()
                with mock.patch.object(club_letter, "_call", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt): self.round()
                self.conv = self.open()
                self.assertIn("some readers may have it", self.text("mail the newsletter")[1])
                said = self.round(hours=hours)[0]
                self.assertEqual(("I'm done mailing" in said, "fewer or more" in said), (True, not sure), said)

    def test_a_change_ends_the_mailing_also_when_it_is_undone_at_once(self):
        self.approved()
        self.letter("Other words.")
        club_letter.changed(self.conv)
        self.letter("Good evening from Cambria.", "Michael")
        club_letter.changed(self.conv)
        [said] = self.replies()
        self.assertIn("so I stopped mailing", said)
        self.assertEqual([self.round(hours=2), self.http.seen], [[], []])
        self.approved()
        club_letter.changed(self.conv)   # something else was changed
        self.assertIn("3 readers", self.round()[0])

    def test_a_letter_that_cannot_be_checked_after_a_change_is_stopped(self):
        self.approved()
        with mock.patch.object(club_letter, "_letter", side_effect=OSError): club_letter.changed(self.conv)   # never in the way of his change
        [said] = self.replies()
        self.assertIn("couldn't check the letter", said)
        self.assertEqual([self.round(hours=2), self.http.seen], [[], []])

    def test_an_open_code_ends_with_a_change_and_with_a_stop(self):
        def change():
            self.letter("Other words.")
            club_letter.changed(self.conv)
            self.letter("Good evening from Cambria.", "Michael")
            club_letter.changed(self.conv)

        def unreadable():
            with mock.patch.object(club_letter, "_letter", side_effect=OSError): club_letter.changed(self.conv)

        def off():
            self.turn(None)
            self.assertIn("doesn't work any more", self.text("stop mailing")[1])
            self.turn({"keyFile": str(self.key), "letters": True})
        for end in (change, unreadable, off, lambda: self.assertIn("doesn't work any more", self.text("stop mailing")[1])):
            code = re.search(r"mail (\d{6})", self.text("mail the newsletter")[1])[1]
            end()
            self.replies()
            self.assertIn("isn't open any more", self.text(f"mail {code}")[1])
            self.assertEqual((self.round(), self.http.seen), ([], []))
        self.assertIn("No letter is going out", self.text("stop mailing")[1])

    def test_a_pause_holds_an_open_code_until_its_time_is_over(self):
        for wait, said in ((60, "going out now"), (601, "isn't open any more")):
            code = re.search(r"mail (\d{6})", self.text("mail the newsletter")[1])[1]
            self.text("pause changes")
            self.assertIn("Changes are paused", self.text(f"mail {code}")[1])
            self.assertEqual((self.round(), self.http.seen), ([], []))
            self.now += timedelta(seconds=wait)
            self.text("resume changes")
            self.assertEqual((self.round(), self.http.seen), ([], []))   # resuming alone starts nothing
            self.assertIn(said, self.text(f"mail {code}")[1])
            self.text("stop mailing")

    def test_a_letter_that_reaches_nobody_is_told_once(self):
        self.approved()
        self.http.says = [(200, {"sent": 0, "waiting": 9, "unsure": 0, "stopped": "invalid_api_key"})] * 2
        self.assertIn("marks the letter as sent to nobody so far", self.round()[0])
        self.assertEqual(self.round(hours=1), [])
        self.assertIn("3 readers", self.round(hours=1)[0])

    def test_a_key_that_cannot_be_read_is_not_a_missing_answer(self):
        self.approved()
        self.key.chmod(0o644)
        with self.assertLogs("hass.club", "ERROR"): [said] = self.round()
        self.assertIn("on my side", said)
        self.assertEqual(self.http.seen, [])
        self.assertIn("Nothing has gone out yet", self.text("mail the newsletter")[1])
        self.key.chmod(0o600)
        with mock.patch.object(club_letter, "_block", side_effect=ValueError), self.assertLogs("hass.club", "ERROR"): self.assertEqual(self.round(hours=2), [])   # his answers go on
        self.assertIn("I'm done mailing", self.round(hours=25)[0])

    def test_an_unanswered_call_after_a_clear_count(self):
        """The lost call can have mailed more readers than the last count says."""
        for n in (0, 75):
            with self.subTest(n=n), self.assertLogs("hass.club", "ERROR"):
                self.now += timedelta(days=1)
                self.letter(f"Letter {n}.", day=self.now.date().isoformat())
                self.approved()
                self.http.says = [(200, {"sent": n, "waiting": 9, "unsure": 0}), (503, {})]
                self.round()
                self.round(hours=1)
                self.assertIn(f"sent to {n} readers on the list, but I didn't always get a clear answer, so fewer or more readers may have it.", self.text("stop mailing")[1])

    def test_a_stop_just_before_the_call(self):
        self.approved()
        load = club_letter.load_token

        def meanwhile(path):
            self.assertIn("Stopped", self.text("stop mailing")[1])
            return load(path)
        with mock.patch.object(club_letter, "load_token", meanwhile): self.assertEqual(self.round(), [])
        self.assertEqual([self.round(hours=2), self.http.seen], [[], []])
        self.assertIn("Nothing has gone out yet", self.stopped_again())

    def test_a_call_that_fails_after_his_stop_is_told(self):
        self.approved()

        def lost(*args):
            self.assertIn("some readers may have it", self.text("stop mailing")[1])
            raise TimeoutError
        with mock.patch.object(club_letter, "_call", lost), self.assertLogs("hass.club", "ERROR"): [said] = self.round()
        self.assertIn("already on its way", said)
        for text in (said, self.stopped_again()): self.assertIn("never got a clear answer, so some readers may have it", text)

    def test_other_words_have_to_wait_for_the_call_on_its_way(self):
        """While a call is on its way he stops, changes the letter of the same day, and asks to mail the new words."""
        self.approved()
        call = club_letter._call

        def meanwhile(*args):
            self.text("stop mailing")
            self.letter("Other words.")
            self.assertIn("only one version", self.text("mail the newsletter")[1])
            return call(*args)
        with mock.patch.object(club_letter, "_call", meanwhile): [said] = self.round()
        self.assertIn("already on its way when you stopped the letter. I'm done mailing the letter of", said)
        self.assertEqual([self.round(hours=2), len(self.http.seen)], [[], 1])

    def test_he_sees_the_whole_letter_and_it_can_be_handed_over(self):
        self.letter(*["word " * 199 + "end."] * 4)   # 4,000 characters, the longest that Hass takes
        said = self.text("mail the newsletter")[1]
        self.assertEqual(said.count("end."), 4)
        self.assertLess(len(said), relay.MAX_TEXT)

    def test_no_clear_answer_is_not_reported_as_delivered(self):
        """The service counts a batch without an answer as sent after 24 hours. Only an answer before that shows that it went."""
        unsure, fine = (200, {"sent": 75, "waiting": 0, "unsure": 5}), (200, {"sent": 80, "waiting": 0, "unsure": 0})
        for first, hours, doubt in ((unsure, 1, False), (unsure, 25, True), ((503, {}), 25, True)):
            with self.subTest(first=first[0], hours=hours):
                self.now += timedelta(days=1)
                self.letter(f"Letter {hours} {first[0]}.", day=self.now.date().isoformat())
                self.approved()
                self.http.says = [first, fine]
                with self.assertLogs("hass.club", "ERROR") if first[0] == 503 else contextlib.nullcontext(): self.round()
                said = self.round(hours=hours)[0]
                self.assertIn("80 readers", said)
                self.assertEqual("didn't always get a clear answer" in said, doubt)
                self.assertEqual("didn't always get a clear answer" in self.text("mail the newsletter")[1], doubt)

    def test_a_number_is_of_those_on_the_list(self):
        """Readers leave and others come: how many got it in all is not known, so no text may say it."""
        self.approved()
        self.http.says = [(200, {"sent": 75, "waiting": 5, "unsure": 0}), (200, {"sent": 40, "waiting": 0, "unsure": 0})]
        self.round()
        [said] = self.round(minutes=1)
        self.assertRegex(said, r"^I'm done mailing the letter of .*, our newsletter sign-up had marked it as sent to 40 readers on the list\.$")

    def test_no_free_code_no_offer(self):
        self.enterContext(mock.patch.object(club_letter.secrets, "randbelow", return_value=234))
        self.assertIn("mail 100234", self.text("mail the newsletter")[1])
        self.assertIn("can't make a new code", self.text("mail the newsletter")[1])
        self.assertIn("going out now", self.text("mail 100234")[1])   # the letter he was shown last

    def test_a_refusal_after_his_stop_is_told(self):
        self.approved()
        call = club_letter._call

        def meanwhile(*args):
            self.text("stop mailing")
            return call(*args)
        self.http.says = [(400, {"error": "no"})]
        with mock.patch.object(club_letter, "_call", meanwhile), self.assertLogs("hass.club", "ERROR"): self.assertIn("refused the letter", self.round()[0])

    def test_a_code_is_never_used_again(self):
        """Three versions of one day; chance gives the first code once more for the third."""
        self.enterContext(mock.patch.object(club_letter.secrets, "randbelow", side_effect=[234, 567, 234, 890]))
        for words in ("A.", "B.", "C."):
            self.letter(words)
            said = self.text("mail the newsletter")[1]
        self.assertIn("mail 100890", said)
        self.assertIn("isn't open any more", self.text("mail 100234")[1])
        self.assertEqual((self.round(), self.http.seen), ([], []))

    def test_one_letter_at_a_time(self):
        """Two are asked for before either is approved: only the last code counts, whatever the first one was, and a stop leaves nothing that starts again."""
        self.enterContext(mock.patch.object(club_letter.secrets, "randbelow", side_effect=[234, 234, 234, 567]))   # chance gives the same code again
        def code(): return re.search(r"mail (\d{6})", self.text("mail the newsletter")[1])[1]
        yesterday = (self.now.date() - timedelta(days=1)).isoformat()
        self.letter("The old one.", day=yesterday)
        old = code()
        self.letter("The new one.")
        new = code()
        self.assertNotEqual(old, new)
        for site, day in (("The new one.", self.today), ("The old one.", yesterday)):
            self.letter(site, day=day)
            self.assertIn("isn't open any more", self.text(f"mail {old}")[1])
        self.assertEqual((self.round(), self.http.seen), ([], []))
        self.letter("The new one.")
        self.assertIn("going out now", self.text(f"mail {new}")[1])
        self.assertIn("isn't finished yet", self.text(f"mail {old}")[1])
        self.assertEqual([r[0] for r in self.conv.db.execute("SELECT date FROM club_letter WHERE state='going'")], [self.today])
        with self.assertRaises(sqlite3.IntegrityError): self.conv.db.execute("UPDATE club_letter SET state='going'")
        self.assertIn("Stopped", self.text("stop mailing")[1])
        self.letter("The old one.", day=yesterday)
        self.assertEqual([self.round(hours=2), self.http.seen], [[], []])

    def test_a_service_that_is_down_refuses_or_talks_nonsense(self):
        self.approved()
        self.http.says = [(503, {"error": "no"}), (404, {}), (200, {"sent": "all"}), (200, {}), (200, {"sent": -1, "waiting": 0, "unsure": 0})]
        with self.assertLogs("hass.club", "ERROR") as log:
            [said] = self.round()
            self.assertIn("can't tell whether the letter is going out", said)
            self.assertEqual([self.round(minutes=59), len(self.http.seen)], [[], 1])
            for n in range(2, 6): self.assertEqual([self.round(hours=1), len(self.http.seen)], [[], n])   # said once
        self.assertFalse([line for line in log.output if KEY in line])
        self.assertIn("3 readers", self.round(hours=1)[0])
        self.letter("The next one.", day=(self.now.date() + timedelta(days=1)).isoformat())
        self.now += timedelta(days=1)
        self.approved()
        self.http.says = [(409, {"error": "other words"})]
        with self.assertLogs("hass.club", "ERROR"): self.assertIn("refused the letter", self.round()[0])
        self.assertEqual([self.round(hours=2), len(self.http.seen)], [[], 7])
        self.approved()
        self.http.says = [(200, {"sent": 0, "waiting": 0, "unsure": 0})]
        self.assertIn("nobody to send the letter", self.round()[0])

    def test_it_ends_after_fourteen_days_and_says_so(self):
        self.approved()
        self.http.says = [(200, {"sent": 75, "waiting": 5, "unsure": 0, "stopped": None})]
        self.round()
        [said] = self.round(days=15)
        self.assertIn("Others may not have it", said)
        self.assertEqual([self.round(days=1), len(self.http.seen)], [[], 1])


class WithHisOwnLetter(unittest.TestCase):
    """The letter comes from the newsletter playbook, as in real use: what that writes is what this reads."""
    say, waiting = owner.Simple.say, owner.Simple.waiting

    def test_from_his_words_to_the_mail_and_back(self):
        mine = "iMessage;-;" + testkit.OWNER
        self.enterContext(mock.patch.object(testkit, "CHAT", mine))
        self.enterContext(mock.patch.dict(testkit.SETTINGS, {"ownerChat": mine}))
        chat, brain = owner.Simple.chat(self)
        add_archive(chat.kit.wt)
        chat.conv.settings["liveSite"] = "fixture.example.invalid"
        path, key = chat.conv.sdir / "config.json", chat.conv.sdir / "club-key"
        key.write_text(KEY + "\n", "ascii")
        key.chmod(0o600)
        cfg = json.loads(path.read_text("utf-8"))
        path.write_text(json.dumps({**cfg, "settings": {**cfg["settings"], "club": {"keyFile": str(key), "letters": True}}}), "utf-8")
        call = self.enterContext(mock.patch.object(club_letter, "_call", return_value=(3, 1, 0)))
        words = "Good evening, friends.\n\nThank you for the lemons & limes."
        self.assertEqual(self.say(chat, "Newsletter: " + words)[0], "proposed")
        self.assertIn("no newsletter from you", self.say(chat, "mail the newsletter")[1][-1])   # a preview isn't on the website
        [card] = self.waiting(chat)   # and it still waits for its own yes
        self.say(chat, "yes " + card["code"])
        club_letter.tick(chat.conv)
        call.assert_not_called()   # the yes for the website mails nothing
        code = re.search(r"mail (\d{6})", self.say(chat, "mail the newsletter")[1][-1])[1]
        self.assertIn("going out now", self.say(chat, "mail " + code)[1][-1])
        club_letter.tick(chat.conv)
        self.assertEqual([json.loads(c.args[1])["text"] for c in call.call_args_list], [words])
        self.say(chat, "undo")
        said = " ".join(self.say(chat, "yes " + chat.drafts()[-1]["code"])[1])   # at once, not only in the next round
        self.assertIn("so I stopped mailing the one before. When I last asked, our newsletter sign-up had marked it as sent to 3 readers", said)
        chat.now += timedelta(minutes=2)
        club_letter.tick(chat.conv)
        self.assertEqual(call.call_count, 1)
        self.assertFalse(brain.calls)
