"""AGE-596 V01. Exercise the site's entry point without a login, passkey, connection or message.

The console can have a well-formed name for another chat. That must never make it a shop owner.
Check authorization ahead of *every* data reader, including when the route or selection is invalid.
"""
import base64
import hashlib
import re
import unittest
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock, patch

from hass.owner_dashboard import OFF, DashboardConfig, signin, views
from hass.tests.owner_dashboard_fixtures import IDENTITY, NOW, item, till_state

PEOPLE = {"mike": "fixture-a", "graham": "fixture-b"}
ON = DashboardConfig(enabled=True, owners=frozenset(PEOPLE.values()))
END = NOW + timedelta(minutes=2)
MARKER = "private-pear"
READERS = ("till", "sales", "costs")


def pages():
    for path in views.ROUTES:
        yield path, ()
    for name in ("sales", "margin"):
        yield "/sells", (("view", name),)
    yield "/item", (("key", MARKER),)


def front(store, sources, method="GET", path="/", query=(), *, config=ON, people=PEOPLE, tell=None):
    request = views.Request(method, path, query)
    return signin.front(request, now=NOW, config=config, store=store, people=people,
                        tell=tell or Mock(), sources=sources)


class Entry(unittest.TestCase):
    def setUp(self):
        self.store = Mock(session=Mock(return_value=None), challenge=Mock(return_value=b""))
        self.sources = {name: Mock() for name in READERS}
        self.tell = Mock()

    def assertUnread(self):
        for source in self.sources.values():
            self.assertFalse(source.mock_calls)
        self.tell.assert_not_called()

    def test_only_the_two_named_owners_may_be_mapped(self):
        for people in ({"staff": "fixture-a"}, {**PEOPLE, "staff": "fixture-c"}, {"mike": "one", "graham": "one"},
                       {}, {"graham": ""}, {"MIKE": "fixture-a"}):
            config = replace(ON, owners=frozenset(people.values()) or ON.owners)
            self.store.session.return_value = (next(iter(config.owners)), END)
            for path, query in pages():
                response = front(self.store, self.sources, path=path, query=query, config=config, people=people)
                self.assertIs(response, views.DENIED)
        # A principal without a name in the owner's sign-in list must not be admitted either.
        self.store.session.return_value = ("fixture-c", END)
        self.assertIs(front(self.store, self.sources, config=replace(ON, owners=ON.owners | {"fixture-c"})), views.DENIED)
        self.assertFalse(self.store.mock_calls)
        self.assertUnread()

    def test_named_and_enrolled_owners_with_current_sessions_can_read(self):
        with till_state((NOW, [item("abc", MARKER, "1")])) as state:
            for name, principal in PEOPLE.items():
                self.store.session.return_value = (principal, END)
                page = front(self.store, {"till": views.TillSource(state, IDENTITY)},
                             people={name: principal}, config=replace(ON, owners=frozenset({principal})))
                self.assertEqual(page.status, 200)
                self.assertIn(MARKER.encode(), page.body)
                self.assertNotIn(principal.encode(), page.body)

    def test_signed_out_ineligible_expired_and_revoked_get_no_shop_data(self):
        for config, session in ((ON, None), (ON, ("other", END)), (ON, ("fixture-b", NOW)), (OFF, ("fixture-a", END)),
                                (replace(ON, revoked=frozenset({"fixture-a"})), ("fixture-a", END))):
            self.store.session.return_value = session
            for path, query in pages():
                for method in ("GET", "HEAD", "POST"):
                    got = front(self.store, self.sources, method, path, query, config=config, tell=self.tell)
                    self.assertIn(got.status, (303, 403))
                    if got.status == 303:
                        self.assertEqual(dict(got.headers)["Location"], "sign-in")
                        self.assertFalse(got.body)
                    if method == "HEAD":
                        self.assertFalse(got.body)
                    self.assertIn("no-store", dict(got.headers)["Cache-Control"])
                    self.assertNotIn(MARKER.encode(), got.body)
        self.assertUnread()

    def test_sign_in_and_unknown_routes_never_expose_shop_reads(self):
        for path in (*signin.PAGES, "/other", "/data", "/private.svg"):
            for method in ("GET", "HEAD", "POST"):
                got = front(self.store, self.sources, method, path, tell=self.tell)
                self.assertIn(got.status, (200, 303, 400, 403, 404, 405))
                if got.status == 200:
                    self.assertIn(path, ("/sign-in", "/link"))
                if method == "HEAD":
                    self.assertFalse(got.body)
                self.assertIn("no-store", dict(got.headers)["Cache-Control"])
                self.assertNotIn(MARKER.encode(), got.body)
        self.assertUnread()

    def test_an_owner_change_during_a_read_discards_the_page(self):
        with till_state((NOW, [item("abc", MARKER, "1")])) as state:
            self.store.session.side_effect = [("fixture-a", END), ("fixture-b", END)]
            page = front(self.store, {"till": views.TillSource(state, IDENTITY)})
            self.assertIs(page, signin.FIRST)
            self.assertNotIn(MARKER.encode(), page.body)

    def test_expiry_during_a_read_discards_the_page(self):
        self.store.session.return_value = ("fixture-a", END)
        with patch.object(signin, "monotonic", side_effect=[0, 0, 120, 120, 120]):
            page = front(self.store, {})
        self.assertIs(page, signin.FIRST)

    def test_session_deadline_and_only_the_reviewed_local_script_reach_the_browser(self):
        self.store.session.return_value = ("fixture-a", END)
        with patch.object(signin, "monotonic", return_value=12):
            page = front(self.store, {})
            head = front(self.store, {}, method="HEAD")
        self.assertEqual((page.status, head.status, head.body), (200, 200, b""))
        self.assertEqual(page.headers, head.headers)
        self.assertIn(b'<main hidden data-owner-ms="120000">', page.body)
        scripts = re.findall(b"<script>(.*?)</script>", page.body, re.S)
        self.assertEqual(scripts, [signin.PRIVATE.encode()])
        self.assertEqual(page.body.count(b"<script"), 1)
        digest = base64.b64encode(hashlib.sha256(scripts[0]).digest()).decode()
        headers = dict(page.headers)
        self.assertIn(f"script-src 'sha256-{digest}';", headers["Content-Security-Policy"])
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("no-store", headers["Cache-Control"])
        for outside in (b"fetch(", b"XMLHttpRequest", b"localStorage", b"sessionStorage", b"document.cookie",
                        b"indexedDB", b"sendBeacon", b"fixture-a"):
            self.assertNotIn(outside, page.body)


if __name__ == "__main__":
    unittest.main()
