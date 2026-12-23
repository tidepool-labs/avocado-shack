"""AGE-8149: the owners' passkeys and remembered devices (hass/console_passkeys.py). Invented people and phones, a temporary folder, no network.
Run: python3 -B -m unittest hass.tests.test_console_passkeys

Believable bugs caught: a passkey made for, or used on, another website; a phone that did not check its owner; an answer used twice, too late, or
to a challenge that is not ours or was for something else; a new device that gets in without the six digits; a passkey that still works after it was
taken away, or finishes over a sign-out; somebody else's device or passkey; a file that lets its reader sign in.
"""
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hashes import SHA256

from hass import console_credentials as cc, console_passkeys as cp, console_store

NOW = datetime(2032, 3, 4, 20, 0, tzinfo=timezone.utc)
MIKE, GRAHAM = "owner-canary-one", "owner-canary-two"
MINUTE, SECOND = timedelta(minutes=1), timedelta(seconds=1)
SITE = "https://shop.example"
REFUSED = (None, cc.Try())


class Phone:
    """What a phone and its browser do. The private half exists only in this object."""

    def __init__(self, passkey=b"passkey-canary-0001", site="shop.example", origin=SITE):
        self.id, self.site, self.origin, self.count = passkey, site, origin, 0
        self.secret = ec.generate_private_key(ec.SECP256R1())

    def client(self, kind, challenge, **more):
        return json.dumps({"type": kind, "challenge": cp._b64(challenge), "origin": self.origin, "crossOrigin": False, **more}).encode()

    def data(self, flags):
        return hashlib.sha256(self.site.encode()).digest() + bytes([flags]) + self.count.to_bytes(4, "big")

    def key(self):
        at = self.secret.public_key().public_numbers()
        return cp.KEY[0] + at.x.to_bytes(32, "big") + cp.KEY[1] + at.y.to_bytes(32, "big")

    def make(self, challenge, flags=cp.PRESENT | cp.CHECKED | cp.MADE, key=None, rest=b"", **more):
        return self.client("webauthn.create", challenge, **more), self.data(flags) + bytes(16) + len(self.id).to_bytes(2, "big") + self.id + (key or self.key()) + rest

    def answer(self, challenge, flags=cp.PRESENT | cp.CHECKED, kind="webauthn.get", rest=b"", **more):
        client, data = self.client(kind, challenge, **more), self.data(flags) + rest
        return self.id, client, data, self.secret.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(SHA256()))


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cheap = mock.patch.dict(cc.COST, n=2)
        cheap.start()
        self.addCleanup(cheap.stop)
        self.state = Path(folder.name)
        self.store = cp.Passkeys(self.state, SITE)

    def invited(self, who=MIKE, now=NOW):
        return self.store.redeem(self.store.new_link(who, now), now)[0]

    def enrolled(self, who=MIKE, passkey=b"passkey-canary-0001"):
        """(phone with a passkey, its session, its device secret)."""
        session, phone = self.invited(who), Phone(passkey)
        self.assertTrue(self.store.add(session, *phone.make(self.store.new_passkey(session, NOW)[0]), NOW))
        return phone, session, self.store.remember(session, NOW)

    def use(self, phone, device=None, now=NOW, asked=None, **how):
        return self.store.sign_in(*phone.answer(self.store.challenge(asked or now), **how), device, now)


class SigningIn(Case):
    def test_on_a_known_device_the_passkey_is_enough(self):
        phone, _, device = self.enrolled()
        got, more = self.use(phone, device)
        self.assertEqual((self.store.session(got[0], NOW)[0], got[1], more), (MIKE, 30 * 86_400, cc.Try()))

    def test_on_another_device_the_six_digits_are_needed_too(self):
        phone, _, device = self.enrolled()
        his = self.enrolled(GRAHAM, b"passkey-canary-0002")[2]
        for other in (None, "", "x" * 43, device[:-1], 7, his):   # `his`: known, but another owner's
            with self.subTest(other=other is his or other):
                session, more = self.use(phone, other)
                self.assertIsNone(session)
                self.assertRegex(more.code, r"^[0-9]{6}$")
                self.assertIsNone(self.store.session(more.pending, NOW))
                self.assertEqual(self.store.session(self.store.confirm(more.pending, more.code, NOW)[0][0], NOW)[0], MIKE)
            with self.store._change() as db:   # CODES_AN_HOUR is not what this test is about
                db.execute("DELETE FROM codes")

    def test_a_device_is_known_for_a_year(self):
        phone, _, device = self.enrolled()
        self.assertIsNotNone(self.use(phone, device, NOW + timedelta(days=365) - SECOND)[0])
        self.assertIsNone(self.use(phone, device, NOW + timedelta(days=365))[0])

    def test_codes_an_hour_hold_here_too(self):
        phone = self.enrolled()[0]
        self.assertEqual([self.use(phone)[1].code is None for _ in range(6)], [False] * 5 + [True])

    def test_wrong_passwords_do_not_lock_the_passkey(self):
        phone, session, _ = self.enrolled()
        self.store.set_password(session, "plum jam on rye", NOW)
        device = self.store.remember(session, NOW)
        for _ in range(10):
            self.store.password(MIKE, "wrong guess", NOW)
        self.assertIsNotNone(self.use(phone, device)[0])


class WhatIsRefused(Case):
    def test_answers_that_are_not_for_us_or_not_checked(self):
        phone, session, device = self.enrolled()
        adding = self.store.new_passkey(session, NOW)[0]
        for why, change, how in (("another page", {"origin": "https://shop.example.evil.example"}, {}), ("plain http", {"origin": "http://shop.example"}, {}),
                                 ("another site's passkey", {"site": "evil.example"}, {}), ("inside a page of somebody else", {}, {"crossOrigin": True}),
                                 ("not touched", {}, {"flags": cp.CHECKED}), ("owner not checked", {}, {"flags": cp.PRESENT}),
                                 ("made, not signed in", {}, {"kind": "webauthn.create"}), ("something behind it", {}, {"rest": b"x"})):
            with self.subTest(why):
                kept = dict(vars(phone))
                vars(phone).update(change)
                self.assertEqual(self.use(phone, device, **how), REFUSED)
                vars(phone).update(kept)
        for why, challenge in (("for adding", adding), ("empty", b""), ("of another shop", cp.Passkeys._seal(bytes(32), "in", int(NOW.timestamp()))), ("made up", bytes(56))):
            with self.subTest(why):
                self.assertEqual(self.store.sign_in(*phone.answer(challenge), device, NOW), REFUSED)
        self.assertIsNotNone(self.use(phone, device, flags=cp.PRESENT | cp.CHECKED | cp.EXTRA, rest=b"\xa0")[0])   # the phone's own additions, and it all works

    def test_every_part_is_signed(self):
        phone, _, device = self.enrolled()
        good = phone.answer(self.store.challenge(NOW))
        stranger = Phone()   # the same id, another key
        for n, other in ((0, b"passkey-canary-9999"), (1, good[1] + b" "), (2, phone.data(5 | cp.MADE)), (3, good[3][:-1] + bytes([good[3][-1] ^ 1])), (3, stranger.answer(self.store.challenge(NOW))[3]),
                         (0, b""), (1, None), (2, "text"), (3, b"x" * 5000)):
            with self.subTest(n=n):
                self.assertEqual(self.store.sign_in(*good[:n], other, *good[n + 1:], device, NOW), REFUSED)
        for odd in (b"{", b"[]", b"7", b'{"type": "webauthn.get"}', b"[" * 4000, json.dumps({"type": "webauthn.get", "origin": SITE, "challenge": 7}).encode()):
            data = phone.data(5)
            with self.subTest(odd=odd[:9]):
                self.assertEqual(self.store.sign_in(phone.id, odd, data, phone.secret.sign(data + hashlib.sha256(odd).digest(), ec.ECDSA(SHA256())), device, NOW), REFUSED)
        self.assertIsNotNone(self.store.sign_in(*good, device, NOW)[0])   # the failed ones did not use it up

    def test_a_challenge_works_once_and_for_five_minutes(self):
        phone, _, device = self.enrolled()
        answer = phone.answer(self.store.challenge(NOW))
        self.assertIsNotNone(self.store.sign_in(*answer, device, NOW)[0])
        for now in (NOW, NOW + 5 * MINUTE - SECOND, NOW + 5 * MINUTE):
            self.assertEqual(self.store.sign_in(*answer, device, now), REFUSED)
        self.assertIsNotNone(self.use(phone, device, NOW + 5 * MINUTE - SECOND, asked=NOW)[0])
        self.assertEqual(self.use(phone, device, NOW + 5 * MINUTE, asked=NOW), REFUSED)
        self.assertEqual(self.use(phone, device, NOW - SECOND, asked=NOW), REFUSED)   # from the future

    def test_a_copy_of_a_phone_that_counts(self):
        phone, _, device = self.enrolled()
        for count, works in ((7, True), (7, False), (6, False), (0, False), (8, True)):
            phone.count = count
            with self.subTest(count=count):
                self.assertEqual(self.use(phone, device)[0] is not None, works)

    def test_something_newer_during_the_check_wins(self):
        for what in ("sign out", "removed", "new link used"):
            with self.subTest(what):
                self.setUp()
                phone, session, device = self.enrolled()
                link, checked = self.store.new_link(MIKE, NOW), self.store._checked
                act = {"sign out": lambda: console_store.Store(self.state).sign_out(MIKE), "removed": lambda: self.store.remove(session, phone.id, NOW),   # noqa: B023
                       "new link used": lambda: self.store.redeem(link, NOW)}[what]   # noqa: B023
                with mock.patch.object(self.store, "_checked", lambda data: (act(), checked(data))[1]):   # noqa: B023
                    self.assertEqual(self.use(phone, device), REFUSED)


class Adding(Case):
    def test_only_a_signed_in_phone_adds_one_and_only_for_itself(self):
        phone, session, _ = self.enrolled()
        his = self.invited(GRAHAM)
        new = Phone(b"passkey-canary-0003")
        for nobody in (None, "x", "x" * 43):
            self.assertIsNone(self.store.new_passkey(nobody, NOW))
            self.assertFalse(self.store.add(nobody, *new.make(self.store.new_passkey(session, NOW)[0]), NOW))
        self.assertFalse(self.store.add(his, *new.make(self.store.new_passkey(session, NOW)[0]), NOW))      # Mike's question, Graham's session
        self.assertFalse(self.store.add(session, *new.make(self.store.challenge(NOW)), NOW))                # a question for signing in
        self.assertFalse(self.store.add(his, *phone.make(self.store.new_passkey(his, NOW)[0]), NOW))        # the id is Mike's already
        made = new.make(self.store.new_passkey(session, NOW)[0])
        self.assertTrue(self.store.add(session, *made, NOW))
        self.assertFalse(self.store.add(session, *made, NOW))
        challenge, person, has = self.store.new_passkey(session, NOW)
        self.assertEqual((has, person), ([phone.id, new.id], self.store.new_passkey(session, NOW)[1]))
        self.assertNotEqual(person, self.store.new_passkey(his, NOW)[1])
        self.assertNotIn(MIKE.encode(), person)
        self.assertFalse(self.store.add(session, *Phone(b"passkey-canary-0004").make(challenge), NOW + 5 * MINUTE))

    def test_what_is_not_a_passkey_of_ours(self):
        session, phone = self.invited(), Phone()
        whole = phone.key()
        for why, how in (("owner not checked", {"flags": cp.PRESENT | cp.MADE}), ("no key in it", {"flags": cp.PRESENT | cp.CHECKED}), ("another kind of key", {"key": b"\xa4" + whole[1:]}),
                         ("not on the curve", {"key": whole[:-1] + bytes([whole[-1] ^ 1])}), ("cut off", {"key": whole[:-1]}), ("too long", {"rest": b"x"}), ("in a frame", {"crossOrigin": True}), ("signing in", {"type": "webauthn.get"})):
            with self.subTest(why):
                self.assertFalse(self.store.add(session, *phone.make(self.store.new_passkey(session, NOW)[0], **how), NOW))
        phone.id = b"short"
        self.assertFalse(self.store.add(session, *phone.make(self.store.new_passkey(session, NOW)[0]), NOW))
        self.assertEqual(self.store.mine(session, NOW), [])

    def test_ten_at_most(self):
        session = self.invited()
        self.assertEqual([self.store.add(session, *Phone(b"passkey-canary-%04d" % n).make(self.store.new_passkey(session, NOW)[0]), NOW) for n in range(11)], [True] * 10 + [False])


class HisOwn(Case):
    def test_see_and_remove(self):
        phone, session, device = self.enrolled()
        his = self.enrolled(GRAHAM, b"passkey-canary-0002")[1]
        self.assertEqual(self.store.mine(session, NOW), [(phone.id, NOW, None)])
        self.use(phone, device, NOW + MINUTE)
        self.assertEqual(self.store.mine(session, NOW), [(phone.id, NOW, NOW + MINUTE)])
        self.assertFalse(self.store.remove(his, phone.id, NOW))
        self.assertFalse(self.store.remove("x" * 43, phone.id, NOW))
        self.assertEqual(self.store.mine("x" * 43, NOW), [])
        self.assertTrue(self.store.remove(session, phone.id, NOW))
        self.assertEqual((self.use(phone, device), self.store.mine(session, NOW)), (REFUSED, []))

    def test_signing_out_and_a_new_password_forget_the_devices(self):
        for what in ("sign out", "password"):
            with self.subTest(what):
                self.setUp()
                phone, session, device = self.enrolled()
                other = self.enrolled(GRAHAM, b"passkey-canary-0002")
                console_store.Store(self.state).sign_out(MIKE) if what == "sign out" else self.store.set_password(session, "plum jam on rye", NOW)
                got, more = self.use(phone, device)
                self.assertEqual((got, more.code is None), (None, False))
                self.assertIsNotNone(self.use(other[0], other[2])[0])

    def test_five_devices_are_remembered(self):
        phone, session, first = self.enrolled()
        rest = [self.store.remember(session, NOW + n * SECOND) for n in range(1, 6)]
        self.assertEqual([self.use(phone, d, NOW + MINUTE)[0] is not None for d in (first, *rest)], [False] + [True] * 5)
        self.assertIsNone(self.store.remember("x" * 43, NOW))


class TheFile(Case):
    def test_it_keeps_no_secret_of_a_device_and_asking_fills_nothing(self):
        phone, session, device = self.enrolled()
        self.use(phone, device)
        kept = console_store.path_for(self.state)
        raw = kept.read_bytes()
        for secret in (session, device):
            self.assertNotIn(secret.encode(), raw)
        self.assertEqual(kept.stat().st_mode & 0o777, 0o600)

        def rows():
            with self.store._change() as db:
                return {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t, in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        before = rows()
        for _ in range(50):
            self.store.sign_in(*Phone().answer(self.store.challenge(NOW)), None, NOW)
        self.assertEqual(rows(), before)
        self.use(phone, device, NOW + 5 * MINUTE)
        self.assertEqual(rows()["spent"], 1)   # the old one is gone

    def test_the_address_is_ours_exactly(self):
        for bad in ("http://shop.example", "https://shop.example/", "https://shop.example/admin", "shop.example", "https://", "https://a@shop.example", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cp.Passkeys(self.state, bad)
        self.assertEqual(repr(self.store), "Passkeys()")


if __name__ == "__main__":
    unittest.main()
