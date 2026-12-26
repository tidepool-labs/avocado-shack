"""AGE-596 V01. Exercise the site's entry point without a login, passkey, connection or message.

The console can have a well-formed name for another chat. That must never make it a shop owner.
Check authorization ahead of *every* data reader, including when the route or selection is invalid.
"""
import base64
import hashlib
import json
import os
import re
import subprocess
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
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
        self.assertIn(b'<main hidden data-owner-ms="120000" data-owner-until="', page.body)
        scripts = re.findall(b"<script>(.*?)</script>", page.body, re.S)
        self.assertEqual(scripts, [signin.PRIVATE.encode()])
        self.assertEqual(page.body.count(b"<script"), 1)
        digest = base64.b64encode(hashlib.sha256(scripts[0]).digest()).decode()
        headers = dict(page.headers)
        self.assertIn(f"script-src 'sha256-{digest}';", headers["Content-Security-Policy"])
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertIn("connect-src 'self';", headers["Content-Security-Policy"])
        self.assertEqual(scripts[0].count(b"fetch("), 1)
        self.assertIn(b'fetch("account"', scripts[0])
        for outside in (b"XMLHttpRequest", b"localStorage", b"sessionStorage", b"document.cookie",
                        b"indexedDB", b"sendBeacon", b"fixture-a"):
            self.assertNotIn(outside, page.body)

    def test_account_head_revalidates_without_opening_a_reader_or_creating_a_challenge(self):
        self.store.session.return_value = ("fixture-a", END)
        checked = front(self.store, self.sources, "HEAD", "/account")
        self.assertEqual((checked.status, checked.body), (200, b""))
        self.assertEqual(dict(checked.headers)["X-Owner-Until"], END.isoformat())
        self.store.session.return_value = None
        expired = front(self.store, self.sources, "HEAD", "/account")
        self.assertEqual((expired.status, expired.body), (303, b""))
        self.assertNotIn("X-Owner-Until", dict(expired.headers))
        self.assertEqual({call[0] for call in self.store.mock_calls}, {"session"})
        self.assertUnread()

    def test_only_the_data_pages_include_the_extra_report_styles_and_each_policy_matches(self):
        self.store.session.return_value = ("fixture-a", END)
        self.store.mine.return_value = ()
        self.store.new_passkey.return_value = (b"", b"", ())
        account = front(self.store, {}, path="/account")
        data = front(self.store, {})
        for page in (data, account, signin.SPENT, front(self.store, {}, path="/sign-in")):
            with self.subTest(outcome=page.outcome, form=page is not data):
                self.assertEqual(page.status, 403 if page is signin.SPENT else 200)
                styles = re.findall(b"<style>(.*?)</style>", page.body, re.S)
                self.assertEqual(len(styles), 1)
                self.assertEqual(b".report meter" in styles[0], page is data)
                digest = base64.b64encode(hashlib.sha256(styles[0]).digest()).decode()
                policy = dict(page.headers)["Content-Security-Policy"]
                self.assertIn(f"style-src 'sha256-{digest}';", policy)
                self.assertNotIn("unsafe-inline", policy)

    @unittest.skipUnless(os.environ.get("PLAYWRIGHT_MODULE"), "PLAYWRIGHT_MODULE is not set")
    def test_an_in_flight_page_delivered_after_sign_out_stays_hidden(self):
        def page(path, method="GET", **readers):
            got = front(self.store, readers, method, path)
            return {"status": got.status, "headers": dict(got.headers), "body": got.body.decode()}

        self.store.session.return_value = ("fixture-a", END)
        self.store.mine.return_value = ()
        self.store.new_passkey.return_value = (b"", b"", ())
        with till_state((NOW, [item("abc", MARKER, "1")])) as state:
            documents = {"inventory": page("/inventory", till=views.TillSource(state, IDENTITY)),
                         "account": page("/account")}
        for doc in documents.values():
            self.assertEqual(doc["status"], 200)
            self.assertIn("<main hidden", doc["body"])
        allowed = page("/account", "HEAD")
        self.store.session.return_value = None
        denied = page("/account", "HEAD")
        result = subprocess.run(["node", str(Path(__file__).with_name("owner_dashboard_delivery.cjs"))],
                                input=json.dumps(dict(documents=documents, allowed=allowed, denied=denied)),
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
