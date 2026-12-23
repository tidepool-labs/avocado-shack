"""AGE-8149: the owners' passwords, device codes and locks (hass/console_credentials.py). Invented people, a temporary folder, no network.
Run: python3 -B -m unittest hass.tests.test_console_credentials

Believable bugs caught: a password that signs in without the code; many guesses at once that count as one; a stranger's guesses that shut the
owner out of a signed-in phone or for good; a lock that ends early, or never after a new invite; a refusal that says why; a code that works twice,
for another browser or after a newer one; a password or a code in the file.
"""
import re
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from hass import console_credentials as cc, console_store

NOW = datetime(2032, 3, 4, 20, 0, tzinfo=timezone.utc)
MIKE, GRAHAM = "owner-canary-one", "owner-canary-two"
MINUTE, SECOND = timedelta(minutes=1), timedelta(seconds=1)
GOOD, OTHER = "plum jam on rye", "forty two goats"


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cheap = mock.patch.dict(cc.COST, n=2)   # the real cost is checked once, in test_the_file_keeps_nothing_readable
        cheap.start()
        self.addCleanup(cheap.stop)
        self.state = Path(folder.name)
        self.store = cc.Credentials(self.state)

    def signed_in(self, who=MIKE, password=GOOD, now=NOW):
        """The session of a phone the invite signed in, with a password set on it."""
        session = self.store.redeem(self.store.new_link(who, now), now)[0]
        self.assertTrue(self.store.set_password(session, password, now))
        return session

    def wrong(self, times, now=NOW, who=MIKE):
        return [self.store.password(who, f"wrong guess {n}", now).locked for n in range(times)]

    def works(self, now=NOW, who=MIKE, password=GOOD):
        return self.store.password(who, password, now).pending is not None


class SigningIn(Case):
    def test_password_and_code_together_sign_a_new_device_in(self):
        first = self.signed_in()
        got = self.store.password(MIKE, GOOD, NOW)
        self.assertRegex(got.code, r"^[0-9]{6}$")
        self.assertIsNone(self.store.session(got.pending, NOW))   # the password alone opens nothing
        (session, lasts), locked = self.store.confirm(got.pending, got.code, NOW + 4 * MINUTE)
        self.assertEqual((self.store.session(session, NOW + 5 * MINUTE)[0], lasts, locked), (MIKE, 30 * 86_400, False))
        self.assertEqual(self.store.session(first, NOW)[0], MIKE)
        self.assertEqual(self.store.confirm(got.pending, got.code, NOW + 4 * MINUTE), (None, False))   # once

    def test_what_a_code_is_good_for(self):
        self.signed_in()
        self.signed_in(GRAHAM, OTHER)
        old, new, his = self.store.password(MIKE, GOOD, NOW), self.store.password(MIKE, GOOD, NOW), self.store.password(GRAHAM, OTHER, NOW)
        for pending, code, now in ((old.pending, old.code, NOW), (new.pending, new.code, NOW + 5 * MINUTE), (his.pending, new.code if new.code != his.code else "x", NOW),
                                   (new.code, new.pending, NOW), (None, None, NOW), (new.pending[:-1], new.code, NOW)):
            with self.subTest(pending=pending is new.pending, now=now):
                self.assertIsNone(self.store.confirm(pending, code, now)[0])
        self.assertIsNotNone(self.store.confirm(new.pending, new.code, NOW)[0])

    def test_three_tries_a_code(self):
        self.signed_in()
        got = self.store.password(MIKE, GOOD, NOW)
        bad = f"{(int(got.code) + 1) % 10**6:06d}"
        for code in (bad, "", got.code + "\n"):
            self.assertIsNone(self.store.confirm(got.pending, code, NOW)[0])
        self.assertIsNone(self.store.confirm(got.pending, got.code, NOW)[0])

    def test_five_codes_an_hour(self):
        self.signed_in()
        self.assertEqual([self.works() for _ in range(6)], [True] * 5 + [False])
        self.assertTrue(self.works(NOW + 60 * MINUTE))

    def test_a_new_password_ends_everything_but_this_phone(self):
        phone, laptop = self.signed_in(), self.store.redeem(self.store.new_link(MIKE, NOW), NOW)[0]
        graham = self.signed_in(GRAHAM, OTHER)
        code, link = self.store.password(MIKE, GOOD, NOW), self.store.new_link(MIKE, NOW)
        self.assertTrue(self.store.set_password(phone, OTHER, NOW))
        self.assertEqual([bool(self.store.session(s, NOW)) for s in (phone, laptop, graham)], [True, False, True])
        self.assertEqual((self.store.confirm(code.pending, code.code, NOW)[0], self.store.redeem(link, NOW)), (None, None))
        self.assertEqual((self.works(), self.works(password=OTHER)), (False, True))

    def test_only_a_signed_in_owner_sets_one(self):
        session = self.signed_in()
        self.store.sign_out(MIKE)
        for who in (session, None, "x", "A" * 43):
            self.assertFalse(self.store.set_password(who, OTHER, NOW))
        self.assertTrue(self.works())

    def test_sign_out_ends_open_codes_too(self):
        self.signed_in()
        got = self.store.password(MIKE, GOOD, NOW)
        self.store.sign_out(MIKE)
        self.assertIsNone(self.store.confirm(got.pending, got.code, NOW)[0])

    def during(self, act, password=GOOD, now=NOW):
        """The Try for a password when `act` happens while the slow check runs."""
        slow = cc._slow

        def meanwhile(given, salt):
            got = slow(given, salt)
            with mock.patch.object(cc, "_slow", slow):
                act()
            return got
        with mock.patch.object(cc, "_slow", meanwhile):
            return self.store.password(MIKE, password, now)

    def test_something_newer_during_the_slow_check_wins(self):
        for what in ("sign out", "sign out, plain store", "new link used", "new password"):
            with self.subTest(what=what):
                self.setUp()
                phone = self.signed_in()
                link = self.store.new_link(MIKE, NOW)
                act = {"sign out": lambda: self.store.sign_out(MIKE), "sign out, plain store": lambda: console_store.Store(self.state).sign_out(MIKE),   # noqa: B023
                       "new link used": lambda: self.store.redeem(link, NOW), "new password": lambda: self.store.set_password(phone, OTHER, NOW)}[what]   # noqa: B023
                self.assertEqual(self.during(act), cc.Try())

    def test_both_kinds_of_store_do_the_same_to_codes_and_locks(self):
        plain = console_store.Store(self.state)
        self.signed_in()
        got = self.store.password(MIKE, GOOD, NOW)
        plain.sign_out(MIKE)
        self.assertIsNone(self.store.confirm(got.pending, got.code, NOW)[0])
        for _ in range(5):
            self.store.password(MIKE, "wrong guess", NOW)
        self.assertFalse(self.works())
        plain.redeem(plain.new_link(MIKE, NOW), NOW)
        self.assertTrue(self.works())


class Locks(Case):
    def test_five_wrong_ones_lock_for_a_quarter_of_an_hour(self):
        phone = self.signed_in()
        self.assertEqual(self.wrong(5), [False] * 4 + [True])   # he is texted once
        self.assertEqual(self.wrong(3), [False] * 3)            # and a locked one counts nothing more
        for now, works in ((NOW, False), (NOW + 15 * MINUTE - SECOND, False), (NOW + 15 * MINUTE, True)):
            self.assertEqual(self.works(now), works)
        self.assertEqual(self.store.session(phone, NOW)[0], MIKE)   # a stranger can't shut him out
        self.signed_in(GRAHAM, OTHER)
        self.assertTrue(self.works(who=GRAHAM, password=OTHER))

    def test_ten_in_a_day_lock_until_a_new_invite(self):
        self.signed_in()
        self.wrong(5)
        self.assertEqual(self.wrong(5, NOW + 20 * MINUTE)[-1], True)
        later = NOW + timedelta(days=400)
        self.assertFalse(self.works(later))
        link = self.store.new_link(MIKE, later)
        self.assertFalse(self.works(later))   # asking is not enough, he has to use it
        self.store.redeem(link, later)
        self.assertTrue(self.works(later))

    def test_wrong_codes_count_as_well(self):
        self.signed_in()
        self.wrong(3)
        got = self.store.password(MIKE, GOOD, NOW)
        bad = f"{(int(got.code) + 1) % 10**6:06d}"
        self.assertEqual([self.store.confirm(got.pending, bad, NOW)[1] for _ in range(2)], [False, True])
        self.assertFalse(self.works())

    def test_a_sign_in_does_not_wipe_the_day(self):
        self.signed_in()
        self.wrong(5)
        later = NOW + 16 * MINUTE
        got = self.store.password(MIKE, GOOD, later)
        self.assertIsNotNone(self.store.confirm(got.pending, got.code, later)[0])
        self.assertEqual(self.wrong(5, later), [False] * 4 + [True])
        self.assertFalse(self.works(NOW + timedelta(days=30)))   # ten in a day: until he uses a new link

    def test_a_sign_in_does_not_wipe_the_quarter_of_an_hour(self):
        """Three wrong, a sign-in, two wrong: that is five. Also when the sign-in finishes while one of the five is being checked."""
        for overlapping in (False, True):
            with self.subTest(overlapping=overlapping):
                self.setUp()
                self.signed_in()
                got = self.store.password(MIKE, GOOD, NOW)

                def sign_in():
                    self.assertIsNotNone(self.store.confirm(got.pending, got.code, NOW)[0])   # noqa: B023
                self.assertEqual(self.wrong(3), [False] * 3)
                if overlapping:
                    self.assertFalse(SigningIn.during(self, sign_in, "wrong guess").locked)
                else:
                    sign_in()
                    self.assertEqual(self.wrong(1), [False])
                self.assertEqual(self.wrong(1, NOW + 14 * MINUTE), [True])
                self.assertFalse(self.works(NOW + 28 * MINUTE))
                self.assertTrue(self.works(NOW + 29 * MINUTE))

    def test_a_right_try_takes_back_only_its_own_lock(self):
        """His right password is the fifth try and locks for a moment. While it is checked, a wrong code locks too: that lock stays."""
        self.signed_in()
        got = self.store.password(MIKE, GOOD, NOW)
        self.wrong(4)
        bad = f"{(int(got.code) + 1) % 10**6:06d}"
        SigningIn.during(self, lambda: self.store.confirm(got.pending, bad, NOW))
        self.assertFalse(self.works())
        self.assertTrue(self.works(NOW + 15 * MINUTE))

    def test_the_right_one_as_the_fifth_try_is_right(self):
        self.signed_in()
        self.wrong(4)
        got = self.store.password(MIKE, GOOD, NOW)
        self.assertFalse(got.locked and got.pending is None)
        self.assertIsNotNone(self.store.confirm(got.pending, got.code, NOW)[0])
        self.assertEqual(self.wrong(1), [True])   # the four still count: this is the fifth wrong one

    def test_guesses_at_the_same_moment_count_one_by_one(self):
        self.signed_in()
        checked, gate, slow = [], threading.Barrier(12), cc._slow
        real = self.store._locked

        def counted(db, who, at):
            got = real(db, who, at)
            checked.append(got)
            return got

        def guess(n):
            gate.wait()
            cc.Credentials(self.state).password(MIKE, f"wrong guess {n}", NOW)
        with mock.patch.object(cc.Credentials, "_locked", staticmethod(counted)), mock.patch.object(cc, "_slow", slow):
            threads = [threading.Thread(target=guess, args=(n,)) for n in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual((checked.count(False), checked.count(True)), (5, 7))
        self.assertFalse(self.works())


class WhatIsSaidAndKept(Case):
    def test_every_refusal_is_the_same_and_as_slow(self):
        self.store.redeem(self.store.new_link(GRAHAM, NOW), NOW)   # known, but he never set a password
        self.signed_in()
        asked = []
        slow = cc._slow
        with mock.patch.object(cc, "_slow", lambda *a: asked.append(1) or slow(*a)):
            answers = [self.store.password(who, word, NOW) for who, word in (
                ("nobody", GOOD), (GRAHAM, GOOD), (MIKE, OTHER), (MIKE, ""), (MIKE, None), (MIKE, "x" * 100_000), (None, GOOD), ("", GOOD))]
            self.wrong(5)
            answers.append(self.store.password(MIKE, GOOD, NOW))
        self.assertEqual(set(answers), {cc.Try()})
        self.assertEqual(len(asked), len(answers) + 5)

    def test_what_may_be_a_password(self):
        session = self.signed_in()
        for bad, why in ((None, "short"), ("", "short"), ("elevenchars", "short"), ("x" * 201, "long"), ("aaaaaaaaaaaaaaaa", "common"), ("Password1234", "common"),
                         ("123456789012", "common"), ("098765432109", "common"), ("+1 805 555 0100 22", "common"), ("The Avocado Shack 2026", "common")):
            with self.subTest(bad=bad), self.assertRaisesRegex(cc.Weak, f"^{why}$"):
                self.store.set_password(session, bad, NOW)
        self.assertTrue(self.works())   # the old one still holds
        for good in ("caf\u00e9 at the corner", "\U0001f951 avocados forever"):
            self.assertTrue(self.store.set_password(session, good, NOW))
        self.store.set_password(session, "caf\u00e9 at the corner", NOW)
        self.assertTrue(self.works(password="cafe\u0301 at the corner"))   # typed on another keyboard

    def test_the_file_keeps_nothing_readable(self):
        mock.patch.stopall()
        with mock.patch.dict(cc.COST, n=2**15):
            self.signed_in()
            got = self.store.password(MIKE, GOOD, NOW)
        path = console_store.path_for(self.state)
        kept = b"".join(p.read_bytes() for p in path.parent.iterdir())
        for secret in (GOOD, got.pending, got.code):
            self.assertNotIn(secret.encode(), kept)
        self.assertEqual((path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777), (0o600, 0o700))
        for shown in (repr(got), repr(self.store)):
            self.assertIsNone(re.search(f"{re.escape(got.pending)}|{got.code}", shown))

    def test_no_file_is_made_by_a_stranger(self):
        self.assertEqual((self.store.password(MIKE, GOOD, NOW), self.store.confirm("A" * 43, "123456", NOW)), (cc.Try(), (None, False)))
        self.assertFalse(console_store.path_for(self.state).parent.exists())

    def test_a_file_from_before_gets_the_new_tables(self):
        session = console_store.Store(self.state).redeem(console_store.Store(self.state).new_link(MIKE, NOW), NOW)[0]
        self.assertTrue(self.store.set_password(session, GOOD, NOW))
        self.assertTrue(self.works())


if __name__ == "__main__":
    unittest.main()
