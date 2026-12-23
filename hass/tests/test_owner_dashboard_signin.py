"""AGE-8149: the owners' sign-in for the dashboard, from the link to the page, with a synthetic till and invented owners. No network.
Run: python3 -B -m unittest hass.tests.test_owner_dashboard_signin

Believable bugs caught: a link used up by the preview Messages draws; a link that works twice, or for two phones that press at once; an old
link that still works after a new one; a cookie taken as an identity; a revoked owner still signed in; a secret in the file, a page or a log.
"""
import os
import re
import stat
import threading
import unittest
from datetime import timedelta
from pathlib import Path

from hass import console_store, statebackup
from hass.owner_dashboard import OFF, DashboardConfig, access, signin, views
from hass.tests.owner_dashboard_fixtures import NOW, every_status_rows, till_state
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
        self.store, self.till = console_store.Store(self.state), SpyTill()

    def ask(self, method="GET", path="/", query=(), form=(), cookie=None, now=NOW, config=ON, store=...):
        headers = () if cookie is None else (("cookie", cookie),)
        return signin.front(views.Request(method, path, query, headers), form, now=now, config=config, store=self.store if store is ... else store,
                            sources={"till": self.till})

    def press(self, link, now=NOW, **kw):
        return self.ask("POST", signin.SIGN_IN, form=(("t", link),), now=now, **kw)

    def phone(self, who=MIKE, now=NOW):
        """The cookie of a phone that signed in, as the browser sends it back."""
        return dict(self.press(self.store.new_link(who, now), now).headers)["Set-Cookie"].split(";")[0]


class FromTheLinkToThePage(Case):
    def test_a_link_signs_one_phone_in_and_the_page_opens(self):
        link = self.store.new_link(MIKE, NOW)
        for method in ("GET", "HEAD", "GET"):   # Messages draws its preview, then he taps it: opening uses nothing up
            page = self.ask(method, signin.SIGN_IN, (("t", link),))
            self.assertEqual((page.status, page.outcome), (200, "shown"))
        self.assertIn(b'<form class="filters" method="post" action="/sign-in">', page.body)
        self.assertEqual(self.till.reads, 0)
        got = self.press(link, NOW + 9 * MINUTE)
        headers = dict(got.headers)
        self.assertEqual((got.status, got.outcome, headers["Location"], got.body), (303, "signed-in", "/", b""))
        self.assertRegex(headers["Set-Cookie"], r"^__Host-console=[A-Za-z0-9_-]{43}; Path=/; Max-Age=2592000; Secure; HttpOnly; SameSite=Lax$")
        self.assertIn("no-store", headers["Cache-Control"])
        cookie = "theme=dark; " + headers["Set-Cookie"].split(";")[0]
        for now, status in ((NOW + 10 * MINUTE, 200), (NOW + 30 * DAY, 200), (NOW + 9 * MINUTE + 30 * DAY, 403)):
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
        for form in ((), (("t", other), ("t", other)), (("x", other),)):
            self.assertIs(self.ask("POST", signin.SIGN_IN, form=form), signin.SPENT)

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
        self.assertEqual([self.ask(cookie=c, now=NOW + DAY).status for c in phones], [403] + [200] * 5)


class WhoMayLook(Case):
    def test_a_cookie_is_a_secret_and_never_an_identity(self):
        good = self.phone()
        for cookie in (None, "", f"{signin.COOKIE}={MIKE}", f"console={good.partition('=')[2]}", good + "x", good[:-1], f"{good}; {good}", good.replace("=", "=x", 1),
                       f"{signin.COOKIE}={'a' * 43}"):
            with self.subTest(cookie=cookie and cookie[:24]):
                self.assertIs(self.ask(cookie=cookie), views.DENIED)
        self.assertEqual(self.till.reads, 0)
        self.assertEqual(self.ask(cookie=good).status, 200)

    def test_sign_out_revocation_and_the_switch_end_it_at_once(self):
        mike, graham = self.phone(), self.phone(GRAHAM)
        waiting = self.store.new_link(MIKE, NOW)
        for config in (OFF, DashboardConfig(enabled=False, owners=ON.owners), DashboardConfig(enabled=True, owners=frozenset({GRAHAM})),
                       DashboardConfig(enabled=True, owners=ON.owners, revoked=frozenset({MIKE}))):
            self.assertIs(self.ask(cookie=mike, config=config), views.DENIED)
        self.assertEqual(self.store.sign_out(MIKE), 1)
        self.assertIs(self.ask(cookie=mike), views.DENIED)
        self.assertIs(self.press(waiting), signin.SPENT)
        self.assertEqual(self.ask(cookie=graham).status, 200)

    def test_switched_off_the_sign_in_page_is_the_same_denial_and_uses_nothing(self):
        link = self.store.new_link(MIKE, NOW)
        for method, form in (("GET", ()), ("POST", (("t", link),))):
            for kw in ({"config": OFF}, {"store": None}):
                self.assertIs(self.ask(method, signin.SIGN_IN, (("t", link),), form, **kw), views.DENIED)
        self.assertEqual(self.press(link).status, 303)

    def test_other_methods_and_a_link_on_other_pages(self):
        link = self.store.new_link(MIKE, NOW)
        self.assertIs(self.ask("PUT", signin.SIGN_IN), views.NOT_ALLOWED)
        self.assertIs(self.ask("POST", "/", form=(("t", link),)), views.DENIED)
        self.assertIs(self.ask("POST", "/", cookie=self.phone(GRAHAM)), views.NOT_ALLOWED)   # signed in: the pages stay read only
        self.assertIs(self.ask(query=(("t", link),)), views.DENIED)


class Private(Case):
    def test_no_secret_or_name_in_a_page_and_no_secret_in_the_file(self):
        odd = '"><script>alert(1)</script>'
        page = self.ask("GET", signin.SIGN_IN, (("t", odd),))
        self.assertNotIn(b"<script>", page.body)
        link = self.store.new_link(MIKE, NOW)
        got = self.press(link)
        secret = re.search(r"=([A-Za-z0-9_-]{43});", dict(got.headers)["Set-Cookie"])[1]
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
            self.assertIs(self.ask(cookie=cookie), views.DENIED)
            broken.chmod(before)
        self.assertEqual(self.press(link).status, 303)

    def test_looking_creates_no_store(self):
        self.assertIs(self.ask(cookie=f"{signin.COOKIE}={'a' * 43}"), views.DENIED)
        self.assertIs(self.press("a" * 43), signin.SPENT)
        self.assertEqual(self.store.sign_out(MIKE), 0)
        self.assertFalse(console_store.path_for(self.state).parent.exists())


class Backup(BackupTestCase):
    def test_the_nightly_backup_leaves_the_sign_ins_out_and_still_works(self):
        console_store.Store(self.repo.state).new_link(MIKE, NOW)
        backup = self.backup()
        self.assertEqual(statebackup.verify(str(backup))["result"], "ok")
        self.assertFalse(any("console" in rel for rel in self.files(backup)))


class Boundary(unittest.TestCase):
    def test_the_gate_takes_nothing_but_a_session(self):
        self.assertIs(type(access.Session(MIKE, NOW)), access.Session)
        self.assertEqual(signin._cookies((("Cookie", "a=1; __Host-console=x"), ("cookie", "__Host-console=y"), ("X-Cookie", "__Host-console=z"))), ["x", "y"])


if __name__ == "__main__":
    unittest.main()
