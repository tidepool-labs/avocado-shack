"""AGE-8149: the owners' sign-in for the dashboard, from the link to the page, with a synthetic till and invented owners. No network.
Run: python3 -B -m unittest hass.tests.test_owner_dashboard_signin

Believable bugs caught: a link used up by the preview Messages draws; a link that works twice, or for two phones that press at once; an old
link that still works after a new one; a cookie taken as an identity; a revoked owner still signed in; a secret in the file, a page or a log;
a page that tells a stranger whether a name or password was right; a code texted to nobody, or shown; a form another website sends; a page of
one owner that changes the other one's sign-in.
"""
import base64
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import EllipsisType
from unittest import mock

from hass import console_credentials as cc, console_passkeys as cp, console_store, console_words, statebackup
from hass.owner_dashboard import OFF, DashboardConfig, access, signin, views
from hass.tests.owner_dashboard_fixtures import NOW, every_status_rows, till_state
from hass.tests.test_console_passkeys import SITE, Phone
from hass.tests.test_owner_dashboard_access import SpyTill
from hass.tests.test_statebackup import BackupTestCase

MIKE, GRAHAM = "owner-canary-one", "owner-canary-two"
ON = DashboardConfig(enabled=True, owners=frozenset({MIKE, GRAHAM}))
MINUTE, DAY = timedelta(minutes=1), timedelta(days=1)


class Case(unittest.TestCase):
    def setUp(self):
        context = till_state((NOW, every_status_rows()))
        self.state = Path(context.__enter__())
        self.addCleanup(context.__exit__, None, None, None)
        self.store, self.till, self.texts = cp.Passkeys(self.state, SITE), SpyTill(), []
        cheap = mock.patch.dict(cc.COST, n=2)
        cheap.start()
        self.addCleanup(cheap.stop)

    def ask(self, method="GET", path="/", query=(), form=(), cookie=None, now=NOW, config=ON, store: object = ..., headers=(), tell: object = ..., origin: str | None = SITE,
            passwords: bool | EllipsisType = True):
        """`origin`: a browser says with every form where it comes from."""
        headers = (*headers, *(() if cookie is None else (("cookie", cookie),)), *((("Origin", origin),) if method == "POST" and origin is not None else ()))
        return signin.front(views.Request(method, path, query, headers), form, now=now, config=config, store=self.store if store is ... else store,
                            sources={"till": self.till}, people={"mike": MIKE, "graham": GRAHAM}, tell=(lambda *text, **more: self.texts.append(text)) if tell is ... else tell,
                            **({} if passwords is ... else {"passwords": passwords}))

    def press(self, link, now=NOW, **kw):
        return self.ask("POST", "/sign-in", form=(("t", link),), now=now, **kw)

    def phone(self, who=MIKE, now=NOW):
        """The cookie of a phone that signed in, as the browser sends it back."""
        return self.cookies(self.press(self.store.new_link(who, now), now)).split("; ")[0]

    @staticmethod
    def cookies(response):
        """What a browser that had none sends after this response."""
        given = (v.split(";")[0] for n, v in response.headers if n == "Set-Cookie" and "Max-Age=0;" not in v)
        return "; ".join(given)


class FromTheLinkToThePage(Case):
    def test_a_link_signs_one_phone_in_and_the_page_opens(self):
        link = self.store.new_link(MIKE, NOW)
        for method in ("GET", "HEAD", "GET"):   # Messages draws its preview, then he taps it: opening uses nothing up
            page = self.ask(method, "/link")
            self.assertEqual((page.status, page.outcome), (200, "shown"))
            self.assertEqual(self.ask(method, "/sign-in", (("t", link),)).status, 400)   # not in the part of an address that servers see
        self.assertIn(b'method="post" action="sign-in" hidden><input type="hidden" name="t">', page.body)
        self.assertEqual(self.till.reads, 0)
        got = self.press(link, NOW + 9 * MINUTE)
        headers = dict(got.headers)
        self.assertEqual((got.status, got.outcome, headers["Location"], got.body), (303, "signed-in", "account", b""))
        headers["Set-Cookie"] = next(v for n, v in got.headers if n == "Set-Cookie" and v.startswith(signin.COOKIE))
        self.assertRegex(headers["Set-Cookie"], r"^__Host-console=[A-Za-z0-9_-]{43}; Path=/; Max-Age=2592000; Secure; HttpOnly; SameSite=Lax$")
        self.assertIn("no-store", headers["Cache-Control"])
        cookie = "theme=dark; " + headers["Set-Cookie"].split(";")[0]
        for now, status in ((NOW + 10 * MINUTE, 200), (NOW + 30 * DAY, 200), (NOW + 9 * MINUTE + 30 * DAY, 303)):
            with self.subTest(now=now):
                self.assertEqual(self.ask(cookie=cookie, now=now).status, status)

    def test_a_link_works_once_in_time_and_only_the_newest(self):
        first, second = self.store.new_link(MIKE, NOW), self.store.new_link(MIKE, NOW)
        other = self.store.new_link(GRAHAM, NOW)
        for link, now, status in ((first, NOW, 403), (second, NOW + 10 * MINUTE, 403), (second, NOW - MINUTE, 403), (second, NOW + 9 * MINUTE, 303),
                                  (second, NOW + 9 * MINUTE, 403), (other, NOW, 303), ("x" * 43, NOW, 403), ("", NOW, 403), ("é" * 43, NOW, 403)):
            with self.subTest(link=(first, second, other).index(link) if link in (first, second, other) else link, now=now):
                got = self.press(link, now)
                self.assertEqual(got.status, status)
                self.assertEqual("Set-Cookie" in dict(got.headers), status == 303)
        for form in ((), (("t", other), ("t", other)), (("x", other),), (("t", other), ("x", ""))):
            self.assertIs(self.ask("POST", "/sign-in", form=form), views.BAD_REQUEST)

    def test_two_presses_at_once_sign_one_phone_in(self):
        link, start, got = self.store.new_link(MIKE, NOW), threading.Barrier(8), []

        def press():
            start.wait()
            got.append(console_store.Store(self.state).redeem(link, NOW))
        threads = [threading.Thread(target=press) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(g is not None for g in got), 1)

    def test_an_owner_can_ask_five_times_an_hour_and_keeps_five_phones(self):
        for n in range(5):
            self.store.new_link(MIKE, NOW + n * MINUTE)
        with self.assertRaises(console_store.TooMany):
            self.store.new_link(MIKE, NOW + 5 * MINUTE)
        self.store.new_link(GRAHAM, NOW)
        phones = [self.phone(now=NOW + 2 * n * 60 * MINUTE) for n in range(1, 7)]
        self.assertEqual([self.ask(cookie=c, now=NOW + DAY).status for c in phones], [303] + [200] * 5)


class WhoMayLook(Case):
    def test_a_cookie_is_a_secret_and_never_an_identity(self):
        good = self.phone()
        for cookie in (None, "", f"{signin.COOKIE}={MIKE}", f"console={good.partition('=')[2]}", good + "x", good[:-1], f"{good}; {good}", good.replace("=", "=x", 1),
                       f"{signin.COOKIE}={'a' * 43}"):
            with self.subTest(cookie=cookie and cookie[:24]):
                self.assertIs(self.ask(cookie=cookie), signin.FIRST)
        self.assertEqual(self.till.reads, 0)
        self.assertEqual(self.ask(cookie=good).status, 200)

    def test_sign_out_revocation_and_the_switch_end_it_at_once(self):
        mike, graham = self.phone(), self.phone(GRAHAM)
        waiting = self.store.new_link(MIKE, NOW)
        for config in (OFF, DashboardConfig(enabled=False, owners=ON.owners), DashboardConfig(enabled=True, owners=frozenset({GRAHAM})),
                       DashboardConfig(enabled=True, owners=ON.owners, revoked=frozenset({MIKE}))):
            self.assertIs(self.ask(cookie=mike, config=config), signin.FIRST if config.enabled else views.DENIED)
        self.assertEqual(self.store.sign_out(MIKE), 1)
        self.assertIs(self.ask(cookie=mike), signin.FIRST)
        self.assertIs(self.press(waiting), signin.SPENT)
        self.assertEqual(self.ask(cookie=graham).status, 200)

    def test_signed_out_while_the_page_is_made(self):
        """A page that began before the sign-out is not sent after it."""
        other = self.phone().partition("=")[2]
        for why, end in (("a new password on another phone", lambda: self.store.set_password(other, "plum jam on rye", NOW)), ("sign out everywhere", lambda: self.store.sign_out(MIKE))):
            with self.subTest(why):
                cookie, till = self.phone(), self.till

                class Slow:
                    def __getattr__(self, name):
                        got = getattr(till, name)   # noqa: B023
                        return got if not callable(got) else lambda *a, **kw: (got(*a, **kw), end())[0]   # noqa: B023

                    def __call__(self, *a, **kw):
                        return till(*a, **kw), end()   # noqa: B023
                reads = till.reads
                with mock.patch.object(self, "till", Slow()):
                    self.assertIs(self.ask(cookie=cookie), signin.FIRST)
                self.assertGreater(till.reads, reads)   # he was let in, and the page was made
        new, passkey = self.store.new_passkey, cp._b64(b"no passkey")
        for who, method, path, form in ((MIKE, "GET", "/account", ()), (GRAHAM, "POST", "/new-password", (("password", "tiny one"),)),
                                        (GRAHAM, "POST", "/new-passkey", (("client", passkey), ("data", passkey)))):
            with self.subTest(path):
                cookie, made = self.phone(who), []

                def late(*a):   # his page is made: what is on it is read by now
                    made.append(new(*a))
                    self.store.sign_out(who)   # noqa: B023
                    return made[-1]
                self.assertIn(b"How you sign in", self.ask(method, path, form=form, cookie=cookie).body)
                with mock.patch.object(self.store, "new_passkey", late):
                    self.assertIs(self.ask(method, path, form=form, cookie=cookie), signin.FIRST)
                self.assertEqual(len(made), 1)

    def test_switched_off_the_sign_in_page_is_the_same_denial_and_uses_nothing(self):
        link = self.store.new_link(MIKE, NOW)
        for method, form in (("GET", ()), ("POST", (("t", link),))):
            for config, store, tell in ((OFF, ..., ...), (ON, None, ...), (ON, ..., None)):
                self.assertIs(self.ask(method, "/sign-in", (("t", link),), form, config=config, store=store, tell=tell), views.DENIED)
        self.assertEqual(self.press(link).status, 303)

    def test_other_methods_and_a_link_on_other_pages(self):
        link = self.store.new_link(MIKE, NOW)
        self.assertIs(self.ask("PUT", "/sign-in"), views.NOT_ALLOWED)
        self.assertIs(self.ask("POST", "/", form=(("t", link),)), views.DENIED)
        self.assertIs(self.ask("POST", "/", cookie=self.phone(GRAHAM)), views.NOT_ALLOWED)   # signed in: the pages stay read only
        self.assertIs(self.ask(query=(("t", link),)), signin.FIRST)


class Signing(Case):
    """The pages after the link: a passkey or a password of his own, and signing in with it on this and another device."""

    def post(self, path, cookie=None, now=NOW, headers=(("Sec-Fetch-Site", "same-origin"),), **form):
        return self.ask("POST", path, form=tuple(form.items()), cookie=cookie, now=now, headers=headers)

    def asked(self, page):
        """The challenge in a page, as the script takes it."""
        return signin._unb64(re.search(rb'data-challenge="([^"]+)"', page.body)[1].decode())

    def enrolled(self, *, passwords=True):
        """(the cookies of Mike's phone, the phone with a passkey made on his page)."""
        cookies, phone = self.cookies(self.press(self.store.new_link(MIKE, NOW), passwords=passwords)), Phone()
        client, data = phone.make(self.asked(self.ask(path="/account", cookie=cookies, passwords=passwords)))
        got = self.ask("POST", "/new-passkey", cookie=cookies, form=(("client", cp._b64(client)), ("data", cp._b64(data))), passwords=passwords)
        self.assertEqual((got.status, dict(got.headers)["Location"]), (303, "account"))
        return cookies, phone

    def touch(self, phone, cookie=None, *, passwords=True):
        parts = phone.answer(self.asked(self.ask(path="/sign-in", passwords=passwords)))
        return self.ask("POST", "/passkey", cookie=cookie, form=tuple(zip(("id", "client", "data", "signature"), map(cp._b64, parts))), passwords=passwords)

    def test_a_passkey_from_the_link_to_the_next_sign_in(self):
        cookies, phone = self.enrolled()
        self.assertEqual([who for who, _ in self.texts], [MIKE])
        self.assertIn("was just set up", self.texts.pop()[1])
        self.assertIn(b"Made ", self.ask(path="/account", cookie=cookies).body)
        device = next(c for c in cookies.split("; ") if c.startswith(signin.DEVICE))
        got = self.touch(phone, device)   # weeks later, the session is over: one look
        self.assertEqual((got.status, dict(got.headers)["Location"], self.texts), (303, "./", []))
        self.assertEqual(self.ask(cookie=self.cookies(got)).status, 200)
        got = self.touch(phone)           # his tablet: the six digits too
        self.assertEqual((dict(got.headers)["Location"], self.texts[0][0]), ("code", MIKE))
        self.assertIs(self.ask(cookie=self.cookies(got)), signin.FIRST)
        code = re.search(r"is ([0-9]{6})\.", self.texts.pop()[1])[1]
        done = self.post("/code", self.cookies(got), code=f"{code[:3]} {code[3:]}")
        self.assertEqual(self.ask(cookie=self.cookies(done)).status, 200)
        tablet = next(c for c in self.cookies(done).split("; ") if c.startswith(signin.DEVICE))
        self.assertEqual((dict(self.touch(phone, tablet).headers)["Location"], self.texts), ("./", []))   # from now on the tablet is known
        self.assertIs(self.touch(Phone(b"passkey-canary-9999")), signin.UNKNOWN)

    def test_without_passwords_a_new_passkey_device_can_still_enter_its_code(self):
        cookies, phone = self.enrolled(passwords=False)
        for path in ("/password", "/new-password"):
            self.assertIs(self.ask("POST", path, cookie=cookies, origin=None, passwords=...), views.NOT_FOUND)
        got = self.touch(phone, passwords=False)
        self.assertEqual(dict(got.headers)["Location"], "code")
        code = re.search(r"is ([0-9]{6})\.", self.texts[-1][1])
        assert code is not None
        form = (("code", code[1]),)
        waiting = self.cookies(got)
        with mock.patch.object(self.store, "_wrong", side_effect=AssertionError("counted like a password")):
            wrong = self.ask("POST", "/code", form=(("code", "bad"),), cookie=waiting, passwords=False)
            self.assertEqual(wrong.status, 403)
        done = self.ask("POST", "/code", form=form, cookie=waiting, passwords=False)
        self.assertEqual(self.ask(cookie=self.cookies(done), passwords=False).status, 200)

    def test_a_stranger_learns_nothing_from_the_password_page(self):
        cookies = self.phone()
        self.assertEqual(self.post("/new-password", cookies, password="plum jam on rye").status, 303)
        self.texts.clear()
        seen = set()
        for name, password in ((" Mike ", "plum jam on rye"), ("mike", "wrong guess"), ("graham", "plum jam on rye"), ("nobody", "plum jam on rye"), ("", "")):
            got = self.post("/password", name=name, password=password)
            page = self.ask(path="/code", cookie=self.cookies(got))
            wrong = self.post("/code", self.cookies(got), code="no")
            seen.add((got.status, got.body, got.outcome, re.sub(r"=[A-Za-z0-9_-]{43};", "=;", str(got.headers)), page.status, page.body, wrong.status, wrong.body))
        self.assertEqual((len(seen), [who for who, _ in self.texts]), (1, [MIKE]))
        code = re.search(r"is ([0-9]{6})\.", self.texts[0][1])[1]
        for shown in seen:
            self.assertNotIn(code, str(shown))
        self.texts.clear()
        self.assertEqual(self.ask("POST", "/password", form=(("name", "mike"), ("password", "plum jam on rye")), tell=lambda *text, **more: 1 / 0).status, 303)   # the text can't go out

    def test_a_code_that_could_not_be_texted_does_not_count(self):
        self.post("/new-password", self.phone(), password="plum jam on rye")
        self.texts.clear()
        form = (("name", "mike"), ("password", "plum jam on rye"))
        answers = {self.ask("POST", "/password", form=form, tell=lambda *text, **more: 1 / 0).status for _ in range(cc.CODES_AN_HOUR + 1)}
        self.assertEqual((answers, self.ask("POST", "/password", form=form).status, len(self.texts)), ({303}, 303, 1))

    def test_the_owner_hears_of_a_lock_and_nobody_else(self):
        self.post("/new-password", self.phone(), password="plum jam on rye")
        self.texts.clear()
        answers = {self.post("/password", name="mike", password=f"wrong {n}").status for n in range(6)}
        self.assertEqual((answers, [who for who, _ in self.texts]), ({303}, [MIKE]))
        self.assertIn("your password is locked", self.texts[0][1])

    def test_a_new_password_and_what_is_refused(self):
        first, second = self.phone(), self.phone()
        for password, says in (("tiny one", b"too short"), ("aaaaaaaaaaaaaa", b"too easy")):
            got = self.post("/new-password", second, password=password)
            self.assertEqual((got.status, says in got.body, password.encode() in got.body), (400, True, False))
        self.assertEqual(self.texts, [])
        self.assertEqual(self.post("/new-password", second, password="plum jam on rye").status, 303)
        self.assertIn("just changed", self.texts[0][1])
        self.assertIs(self.ask(cookie=first), signin.FIRST)
        self.assertEqual(self.ask(cookie=second).status, 200)

    def test_each_owner_changes_only_his_own(self):
        cookies, phone = self.enrolled()
        graham = self.phone(GRAHAM)
        self.assertNotIn(cp._b64(phone.id).encode(), self.ask(path="/account", cookie=graham).body)
        self.post("/remove-passkey", graham, id=cp._b64(phone.id))
        self.assertEqual(self.touch(phone).status, 303)
        self.assertEqual(dict(self.post("/sign-out", graham).headers)["Location"], "sign-in")
        self.assertEqual((self.ask(cookie=graham).status, self.ask(cookie=cookies).status), (303, 200))
        self.post("/remove-passkey", cookies, id=cp._b64(phone.id))
        self.assertIs(self.touch(phone), signin.UNKNOWN)

    def test_a_form_must_come_from_our_own_page_and_from_somebody_signed_in(self):
        cookies = self.phone()
        for path, (look, post, signed_in) in signin.PAGES.items():
            with self.subTest(path=path):
                if signed_in:
                    for method in ("GET", "POST"):
                        self.assertIs(self.ask(method, path), signin.FIRST if (look if method == "GET" else post) else views.NOT_FOUND)
                for site in ("cross-site", "same-site", "none", ""):
                    self.assertIs(self.post(path, cookies, headers=(("sec-fetch-site", site),), password="plum jam on rye"), views.BAD_REQUEST)
                for origin in (None, "null", "", "https://evil.example", SITE + "/", SITE + ":443", SITE.replace("https", "http"), SITE.replace("//", "//www.")):   # also from a browser without sec-fetch-site
                    for said in ((), (("Sec-Fetch-Site", "same-origin"),)):
                        self.assertIs(self.ask("POST", path, form=(("password", "plum jam on rye"),), cookie=cookies, headers=said, origin=origin), views.BAD_REQUEST)
                self.assertIs(self.ask("POST", path, form=(("password", "plum jam on rye"),), cookie=cookies, headers=(("origin", SITE),)), views.BAD_REQUEST)   # twice
                if post:
                    for form in ({"odd": "x"}, {"t": "x" * 7000}, {"id": "é", "client": "x", "data": "x", "signature": "x"}):
                        self.assertIn(self.post(path, cookies, **form), (views.BAD_REQUEST, signin.UNKNOWN))
        self.assertEqual((self.ask(cookie=cookies).status, self.store.mine(cookies.partition("=")[2], NOW), self.texts), (200, [], []))

    def test_somebody_taken_out_gets_nothing_new(self):
        """He keeps his passkey, and an old link, code or phone may still be there. None of it makes anything that works once he is back."""
        cookies, phone = self.enrolled()
        device = next(c for c in cookies.split("; ") if c.startswith(signin.DEVICE))
        begun = self.cookies(self.touch(phone))
        code = re.search(r"is ([0-9]{6})\.", self.texts[-1][1])[1]
        link = self.store.new_link(MIKE, NOW)
        self.store.new_link(GRAHAM, NOW)
        self.texts.clear()
        all_of_us, self.store = self.store, cp.Passkeys(self.state, SITE, people=frozenset({GRAHAM}))

        def kept():
            with closing(sqlite3.connect(console_store.path_for(self.state))) as db:
                return [db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("sessions", "devices", "codes", "passkeys", "passwords", "links WHERE used=0")]
        before = kept()
        self.assertIs(self.touch(phone), signin.UNKNOWN)
        self.assertIs(self.touch(phone, device), signin.UNKNOWN)
        self.assertEqual(self.post("/code", begun, code=code).status, 403)
        self.assertIs(self.press(link), signin.SPENT)
        for path, form in (("/new-password", {"password": "plum jam on rye"}), ("/new-passkey", {"client": "x", "data": "x"}), ("/sign-out", {})):
            self.assertIs(self.post(path, cookies, **form), signin.FIRST)
        secret = cookies.split("; ")[0].partition("=")[2]
        self.assertEqual((self.store.session(secret, NOW), self.store.remember(secret, NOW), self.store.set_password(secret, "plum jam on rye", NOW)), (None, None, False))
        self.assertEqual((kept(), self.texts), (before, []))
        self.assertEqual(self.press(self.store.new_link(GRAHAM, NOW)).status, 303)   # the other one is not disturbed
        self.store = all_of_us   # he is back: his passkey works again
        self.assertEqual(dict(self.touch(phone, device).headers)["Location"], "./")

    def test_every_page_carries_only_our_script_and_no_address(self):
        cookies, _ = self.enrolled()
        pages = [self.ask(path="/sign-in"), self.ask(path="/link"), self.ask(path="/account", cookie=cookies), self.ask(path="/code", cookie=f"{signin.WAITING}={'a' * 43}"), signin.SPENT, signin.UNKNOWN]
        for page, script in zip(pages, (True, True, True, False, False, False)):
            policy, body = dict(page.headers)["Content-Security-Policy"], page.body.decode()
            found = re.findall(r"<script>(.*?)</script>", body, re.S)
            self.assertEqual((len(found), body.count("<script")), (script, script))
            self.assertEqual([f"script-src 'sha256-{base64.b64encode(hashlib.sha256(s.encode()).digest()).decode()}';" in policy for s in found], [True] * script)
            self.assertEqual("script-src" in policy, script)
            self.assertEqual(dict(page.headers)["Referrer-Policy"], "same-origin")   # with no-referrer the browser would not say where our own form comes from
            self.assertIn("no-store", dict(page.headers)["Cache-Control"])
            for outside in ("http:", "https:", " style=", " onclick", 'action="/', 'href="/', MIKE, "unsafe"):
                self.assertNotIn(outside, body + policy)


class Private(Case):
    def test_no_secret_or_name_in_a_page_and_no_secret_in_the_file(self):
        odd = '"><script>alert(1)</script>'
        for path in ("/sign-in", "/link", "/code"):
            self.assertIs(self.ask("GET", path, (("t", odd),)), views.BAD_REQUEST)
        link = self.store.new_link(MIKE, NOW)
        got = self.press(link)
        secret = self.cookies(got).split("; ")[0].partition("=")[2]
        kept = b"".join(p.read_bytes() for p in console_store.path_for(self.state).parent.iterdir())
        for text in (link, secret):
            self.assertNotIn(text.encode(), kept)
        for shown in (self.ask(cookie=f"{signin.COOKIE}={secret}").body, repr(self.store).encode(), repr(signin.LinkSignIn(self.store, None)).encode()):
            for text in (link, secret, MIKE, str(self.state)):
                self.assertNotIn(text.encode(), shown)

    def test_the_store_is_private_or_it_signs_nobody_in(self):
        link = self.store.new_link(MIKE, NOW)
        path = console_store.path_for(self.state)
        self.assertEqual([stat.S_IMODE(os.stat(p).st_mode) for p in (path, path.parent)], [0o600, 0o700])
        cookie = self.phone(GRAHAM)
        for broken, mode in ((path, 0o644), (path.parent, 0o755)):
            before = stat.S_IMODE(broken.stat().st_mode)
            broken.chmod(mode)
            self.assertIs(self.press(link), views.FAILED)
            self.assertIs(self.ask(cookie=cookie), signin.FIRST)
            broken.chmod(before)
        self.assertEqual(self.press(link).status, 303)

    def test_looking_creates_no_store(self):
        self.assertIs(self.ask(cookie=f"{signin.COOKIE}={'a' * 43}"), signin.FIRST)
        self.assertIs(self.press("a" * 43), signin.SPENT)
        self.assertEqual(self.store.sign_out(MIKE), 0)
        self.assertFalse(console_store.path_for(self.state).parent.exists())


class Backup(BackupTestCase):
    def test_the_nightly_backup_leaves_the_sign_ins_out_and_still_works(self):
        store = console_store.Store(self.repo.state)
        store.new_link(MIKE, NOW)
        store.set_aside()   # as `off` does with a damaged one
        store.new_link(MIKE, NOW)
        self.assertEqual(len([p for p in self.repo.state.iterdir() if p.name.startswith("console")]), 2)
        backup = self.backup()
        self.assertEqual(statebackup.verify(str(backup))["result"], "ok")
        self.assertFalse(any("console" in rel for rel in self.files(backup)))

    def test_no_link_or_code_in_a_backup_and_the_console_off_after_a_restore(self):
        block = {"on": True, "site": SITE, "port": 8471, "people": {"mike": "iMessage;-;mike@shop.example"}}
        self.set_settings({**json.loads((self.repo.state / "config.json").read_text())["settings"], "console": block})
        with self.conv.db:
            console_words.put(self.conv.db, "chat", "Here it is: link-canary", self.now, self.now + 10 * MINUTE)
            console_words.put(self.conv.db, "chat", "Your code is code-canary", self.now, self.now + 5 * MINUTE)
            console_words.put(self.conv.db, "chat", "You are signed out, words-canary", self.now)
        backup = self.backup()
        copy = (backup / "conversation.sqlite3").read_bytes()
        self.assertEqual([word in copy for word in (b"link-canary", b"code-canary", b"words-canary")], [False, False, True])
        self.assertEqual(self.conv.db.execute("SELECT count(*) FROM outbox WHERE text LIKE '%canary'").fetchone()[0], 3)   # the real ones still go out
        self.assertEqual(statebackup.verify(str(backup))["result"], "ok")
        new = self.tmp / "restored"
        self.assertEqual(statebackup.restore(str(backup), str(new), str(self.drill_wt))["result"], "ok")
        self.assertEqual(json.loads((new / "config.json").read_text())["settings"]["console"], {**block, "on": False})
        self.assertIs(json.loads((self.repo.state / "config.json").read_text())["settings"]["console"]["on"], True)


class Boundary(unittest.TestCase):
    def test_the_gate_takes_nothing_but_a_session(self):
        self.assertIs(type(access.Session(MIKE, NOW)), access.Session)
        self.assertEqual(signin._cookies((("Cookie", "a=1; __Host-console=x"), ("cookie", "__Host-console=y"), ("X-Cookie", "__Host-console=z"))), ["x", "y"])


if __name__ == "__main__":
    unittest.main()
