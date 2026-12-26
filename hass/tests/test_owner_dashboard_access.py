"""Owner dashboard boundary (AGE-596, Spec Kit hass-owner-dashboard V01). T002 skeleton contract, extended by T003.

Contract: the dashboard is private and read only. It ships switched off; no public, publish or deploy path loads it; its
modules import only allowlisted hass read modules and no outbound transport; its fixtures live outside the checkout.
Believable bugs caught: a config read from a file as the string "false" (truthy) opening the dashboard, or an enabled
switch with nobody enrolled; a dashboard module importing the Clover client, sync or the site publisher, or reaching the
allowlisted cache's writers (`from hass.clover.cache import write_items`, `cache.write_items(...)`, a getattr or alias of
the module), or a new writer added to an allowlisted module without being listed in HASS_WRITERS; the storefront,
the site generator or a deploy unit importing or naming the dashboard; a published site file carrying a dashboard path;
fixture data written into the checkout or readable under another till.

T003 (owner gate, request handling): only a verified, live, enrolled and unrevoked owner sees a page, and the gate runs
before any source is read. Believable bugs caught: a subroute or public helper that serves data without the gate; an
identity taken from an ordinary header, a cookie or a string/dict the sign-in passed through; an expired, naive or
empty session, a not-enrolled or revoked owner (mid-session included) or a failing sign-in let through; a denial that
differs by reason or path; a response that is cacheable, echoes the request or shows the principal; a read that
writes, creates or touches the till cache.

T009 (pages): believable bugs caught: a page pulling a stylesheet, font, image or script from elsewhere, or a style
the content policy's hash does not cover; a form that posts or submits elsewhere; the selected period and the current
page sharing one aria-current marker; another till's cache shown on the overview card.
"""
import ast
import base64
import hashlib
import inspect
import os
import re
import stat
import subprocess
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from hass import owner_dashboard, sitegen
from hass.clover import cache
from hass.content_model import REPO_ROOT, load_and_validate
from hass.owner_dashboard import (ALLOWED_HASS_IMPORTS, HASS_WRITERS, OUTBOUND_MODULES, DashboardConfig, access,
                                  inventory, views)
from hass.owner_dashboard.access import Session
from hass.tests.owner_dashboard_fixtures import IDENTITY, NOW, OTHER_STORE, every_status_rows, till_state

PACKAGE = REPO_ROOT / "hass" / "owner_dashboard"
MARKS = ("owner_dashboard", "owner-dashboard")
PACKAGE_NAME = "hass.owner_dashboard"


def _outbound(name):
    return any(name == m or name.startswith(m + ".") for m in OUTBOUND_MODULES)


def _hass_ok(name):
    return name in ALLOWED_HASS_IMPORTS or name == PACKAGE_NAME or name.startswith(PACKAGE_NAME + ".")


def _out_of_bounds(module, name):
    """Why `module.name` is out of bounds for a dashboard module (`module` allowlisted), or None for a permitted read."""
    if name == "*":
        return f"star import from {module}"
    if name.startswith("_"):
        return f"private {module}.{name}"
    if name in HASS_WRITERS.get(module, ()):
        return f"writer {module}.{name}"
    return None


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id] + parts[::-1]) if isinstance(node, ast.Name) else None


def import_findings(source, filename="<dashboard module>"):
    """Every import or module access in `source` a dashboard module may not make, as readable strings (empty when clean)."""
    tree = ast.parse(source, filename)
    found = []
    bound = {}   # a local name or full dotted path -> the allowlisted hass module it reaches
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
            bound.update({a.asname or a.name: a.name for a in node.names if a.name in ALLOWED_HASS_IMPORTS})
        elif isinstance(node, ast.ImportFrom):
            if node.level > 1:
                found.append(f"relative import outside the package (level {node.level})")
                continue
            if node.level == 1:  # within hass.owner_dashboard
                continue
            base = node.module or ""
            if _outbound(base) or _hass_ok(base):
                names = [base]
                if base in ALLOWED_HASS_IMPORTS:   # `from hass.clover.cache import write_items` names a writer directly
                    found.extend(filter(None, (_out_of_bounds(base, a.name) for a in node.names)))
            else:  # `from hass.clover import client` imports the submodule hass.clover.client
                names = [f"{base}.{a.name}" for a in node.names]
                bound.update({a.asname or a.name: n for a, n in zip(node.names, names) if n in ALLOWED_HASS_IMPORTS})
        elif (isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute))
              and getattr(node.func, "id", getattr(node.func, "attr", "")) in ("import_module", "__import__")):
            found.append("dynamic import")
            continue
        else:
            continue
        for name in names:
            if _outbound(name):
                found.append(f"outbound {name}")
            elif (name == "hass" or name.startswith("hass.")) and not _hass_ok(name):
                found.append(f"not allowlisted {name}")
    # Module-qualified access (`cache.write_items(...)`): an allowlisted module is used only as `module.<permitted read>`;
    # getattr/vars on it, or handing the module object on (`save = cache`), would let a writer through unseen.
    prefixes = {p for path in bound for p in (".".join(path.split(".")[:i]) for i in range(1, path.count(".") + 1))}
    values = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Name, ast.Attribute)) or (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)):
            continue
        path = _dotted(node)
        if isinstance(node, ast.Attribute) and _dotted(node.value) in bound:
            module = bound[_dotted(node.value)]
            reason = _out_of_bounds(module, node.attr)
            if reason:
                found.append(reason)
            elif not isinstance(node.ctx, ast.Load):
                found.append(f"assignment into {module}")
        elif path in bound and id(node) not in values:
            found.append(f"module object {bound[path]} used as a value")
        elif path in prefixes and id(node) not in values:
            found.append(f"module object {path} used as a value")
    return found


SQL_WRITE = re.compile(r"\b(INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER)\b")


def module_writers(source):
    """The public functions of a module's source that write: they run write SQL (a literal, a module constant holding one,
    or executescript) themselves or through another function of the module. Docstrings are not SQL."""
    tree = ast.parse(source)
    sql = {t.id for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
           and isinstance(n.value.value, str) and SQL_WRITE.search(n.value.value) for t in n.targets if isinstance(t, ast.Name)}
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}

    def nodes(fn):
        body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
        return [n for stmt in body for n in ast.walk(stmt)]

    def direct(fn):
        return any((isinstance(n, ast.Constant) and isinstance(n.value, str) and SQL_WRITE.search(n.value))
                   or (isinstance(n, ast.Name) and n.id in sql)
                   or (isinstance(n, ast.Attribute) and n.attr == "executescript") for n in nodes(fn))

    calls = {name: {n.id for n in nodes(fn) if isinstance(n, ast.Name) and n.id in funcs} for name, fn in funcs.items()}
    writes = {name for name, fn in funcs.items() if direct(fn)}
    while True:
        more = {name for name, called in calls.items() if called & writes} - writes
        if not more:
            return {name for name in writes if not name.startswith("_")}
        writes |= more


class SwitchedOffByDefault(unittest.TestCase):
    def test_default_is_off_with_nobody_enrolled(self):
        self.assertEqual(owner_dashboard.OFF, DashboardConfig())
        self.assertFalse(owner_dashboard.OFF.switched_on())
        self.assertEqual(owner_dashboard.OFF.owners, frozenset())

    def test_only_an_explicit_true_with_an_enrolled_owner_switches_it_on(self):
        self.assertFalse(DashboardConfig(enabled=True).switched_on())              # enabled, nobody enrolled
        self.assertFalse(DashboardConfig(owners=frozenset({"p1"})).switched_on())  # enrolled, not enabled
        for loose in ("false", "true", 1, "yes"):                                  # values read from a file
            with self.subTest(enabled=loose):
                self.assertFalse(DashboardConfig(enabled=loose, owners=frozenset({"p1"})).switched_on())  # type: ignore[arg-type]
        self.assertFalse(DashboardConfig(enabled=True, owners=["p1"]).switched_on())  # type: ignore[arg-type]
        self.assertTrue(DashboardConfig(enabled=True, owners=frozenset({"p1"})).switched_on())


class ReadOnlyImports(unittest.TestCase):
    def test_dashboard_modules_import_only_allowlisted_reads_and_no_transport(self):
        modules = sorted(PACKAGE.rglob("*.py"))
        self.assertIn(PACKAGE / "__init__.py", modules)
        for path in modules:
            with self.subTest(module=str(path.relative_to(REPO_ROOT))):
                self.assertEqual(import_findings(path.read_text(encoding="utf-8"), str(path)), [])

    def test_the_import_check_flags_writers_transport_and_dynamic_imports(self):
        bad = {
            "from hass.clover import client": "not allowlisted hass.clover.client",
            "import hass.clover.sync": "not allowlisted hass.clover.sync",
            "from hass import sitegen": "not allowlisted hass.sitegen",
            "from hass.publish_live import main": "not allowlisted hass.publish_live.main",
            "import urllib.request": "outbound urllib.request",
            "from urllib import request": "outbound urllib.request",
            "from http.client import HTTPSConnection": "outbound http.client",
            "import subprocess": "outbound subprocess",
            "from .. import editor": "relative import outside the package (level 2)",
            "importlib.import_module('hass.clover.sender')": "dynamic import",
            # The cache module is allowlisted for its reads; its writers open the real cache for writing.
            "from hass.clover.cache import write_items": "writer hass.clover.cache.write_items",
            "from hass.clover.cache import read, record_failure as note": "writer hass.clover.cache.record_failure",
            "from hass.clover.cache import _open_write": "private hass.clover.cache._open_write",
            "from hass.clover.cache import *": "star import from hass.clover.cache",
            "from hass.clover import cache\ncache.write_items(s, [], now, i)": "writer hass.clover.cache.write_items",
            "from hass.clover import cache as c\nc.record_failure(s, 'x', now)": "writer hass.clover.cache.record_failure",
            "import hass.clover.cache\nhass.clover.cache.write_items(s, [], now, i)": "writer hass.clover.cache.write_items",
            "import hass.clover.cache as c\nc._open_write(s)": "private hass.clover.cache._open_write",
            "from hass.clover import cache\ngetattr(cache, 'write_' + 'items')": "module object hass.clover.cache used as a value",
            "from hass.clover import cache\nsave = cache\nsave.write_items()": "module object hass.clover.cache used as a value",
            "import hass.clover.cache\nvars(hass.clover)": "module object hass.clover used as a value",
            "from hass.clover import cache\ncache.read = lambda *a: None": "assignment into hass.clover.cache",
        }
        for source, finding in bad.items():
            with self.subTest(source=source):
                self.assertIn(finding, import_findings(source))
        clean = ("from hass.clover import cache, reads\nfrom hass.clover.cache import read, history\nimport hass.clover.mapper\n"
                 "from . import access\nfrom hass.owner_dashboard import periods\nimport sqlite3, json\n"
                 "from urllib.parse import quote\nimport hass.clover.cache as c\n"
                 "snap, ok = cache.read(state, cache.identity_of(config))\nc.history(state, i)\n"
                 "reads.freshness(snap, now)\nhass.clover.mapper.format_money(1)\nerr = cache.CacheUnsafe\n")
        self.assertEqual(import_findings(clean), [])

    def test_the_writer_list_names_every_writer_of_each_allowlisted_module(self):
        # A writer added to an allowlisted module (or a read that starts writing) must be listed, so it is refused here.
        self.assertLessEqual(set(HASS_WRITERS), ALLOWED_HASS_IMPORTS)
        for module in sorted(ALLOWED_HASS_IMPORTS):
            with self.subTest(module=module):
                path = REPO_ROOT / (module.replace(".", "/") + ".py")
                self.assertEqual(module_writers(path.read_text(encoding="utf-8")), set(HASS_WRITERS.get(module, ())))
        self.assertEqual(module_writers("Q = 'DELETE FROM t'\ndef _w(db):\n    db.execute(Q)\ndef save(db):\n    _w(db)\n"
                                        "def look(db):\n    '''UPDATE nothing.'''\n    return db.execute('SELECT 1')\n"),
                         {"save"})


class NoPublicRoute(unittest.TestCase):
    def test_no_tracked_code_or_deploy_unit_outside_the_package_names_the_dashboard(self):
        # AGE-8149: console_server.py is the one host of the pages, and console_words.py reads its settings (console_settings.py)
        # when an owner texts `console`.
        # worker.mjs would pass /admin of the website on to it. It is a file only: nothing here deploys it, that is Graham's own step.
        # The console and door units are templates. The doors bind without listening, and nothing here installs the units.
        server = ("hass/console_server.py", "hass/console_settings.py", "hass/console_words.py", "deploy/console-worker/worker.mjs", "deploy/hass/hass-console.service", "deploy/hass/hass-console-door@.service")
        tracked = subprocess.run(["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, check=True).stdout
        offenders = []
        for rel in filter(None, tracked.decode("utf-8").split("\0")):
            if rel.startswith(("hass/owner_dashboard/", "hass/tests/")) or rel.endswith((".md", ".txt")):
                continue
            path = REPO_ROOT / rel
            if not path.is_file() or path.is_symlink() or path.stat().st_size > 2_000_000:
                continue
            text = path.read_bytes().decode("utf-8", "replace")
            if rel not in server and any(mark in text for mark in (*MARKS, "console_server")):
                offenders.append(rel)
        self.assertEqual(offenders, [], "only the dashboard package, its tests and docs may name the dashboard")

    def test_published_site_files_carry_no_dashboard_path(self):
        files = sitegen.publish_files(load_and_validate(), REPO_ROOT)
        self.assertTrue(files)
        for rel, data in files.items():
            with self.subTest(file=rel):
                self.assertFalse(any(mark in rel for mark in MARKS))
                self.assertFalse(any(mark.encode() in data for mark in MARKS))


class FixtureIsolation(unittest.TestCase):
    def test_fixture_state_is_private_temporary_outside_the_checkout_and_bound_to_its_till(self):
        rows = every_status_rows()
        with till_state((NOW, rows)) as state:
            self.assertNotIn(Path(os.path.realpath(REPO_ROOT)), Path(os.path.realpath(state)).parents)
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(cache.path_for(state).stat().st_mode) & 0o077, 0)
            snapshot, reachable = cache.read(state, IDENTITY)
            self.assertTrue(reachable)
            assert snapshot is not None
            self.assertEqual(sorted(i.id for i in snapshot.items), sorted(r["id"] for r in rows))
            self.assertEqual(cache.read(state, OTHER_STORE), (None, True))   # another till sees nothing
        self.assertFalse(state.exists())

    def test_no_pull_means_no_cache_and_a_failure_keeps_the_last_good_pull(self):
        with till_state() as state:
            self.assertEqual(cache.read(state, IDENTITY), (None, True))
        with till_state((NOW, every_status_rows()), failure=("unreachable", NOW.replace(hour=21))) as state:
            snapshot, reachable = cache.read(state, IDENTITY)
            self.assertFalse(reachable)
            assert snapshot is not None
            self.assertEqual(snapshot.fetched_at, NOW)


# T003: the owner gate. Principals are synthetic canaries: no response, header or repr may ever contain them.
OWNER = "owner-principal-canary-7f3a"
STRANGER = "stranger-principal-canary-19c2"
ON = DashboardConfig(enabled=True, owners=frozenset({OWNER}))
LATER = NOW + timedelta(minutes=5)
# Ordinary client claims of identity. The dashboard must never treat any of them as who is asking.
CLAIMS = (("X-Forwarded-User", OWNER), ("Remote-User", OWNER), ("X-Owner", OWNER), ("Authorization", f"Bearer {OWNER}"),
          ("Cookie", f"owner={OWNER}"))


class SignIn:
    """A stand-in for the future approved sign-in: answers every verify with a fixed value, or raises it."""

    def __init__(self, answer):
        self.answer = answer

    def verify(self, request):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class SpyTill:
    """Counts reads of the till source; reads the real (fixture) cache when given one, else shows no cache."""

    def __init__(self, inner=None):
        self.inner, self.reads = inner, 0

    def snapshot(self, now):
        self.reads += 1
        if isinstance(self.inner, Exception):
            raise self.inner
        if self.inner is None:
            return inventory.InventoryView("unavailable", "no-cache", "unknown", None, ())
        return self.inner.snapshot(now)


def live(principal=OWNER, minutes=30):
    return Session(principal, NOW + timedelta(minutes=minutes))


_LIVE = object()   # ask()'s default: a sign-in that verifies the enrolled owner


def ask(method="GET", path="/", query=(), *, config=ON, sign_in=_LIVE, till=None, now=LATER):
    sign_in = SignIn(live()) if sign_in is _LIVE else sign_in
    return views.handle(views.Request(method, path, query, CLAIMS), now=now, config=config, sign_in=sign_in,
                        sources={"till": till if till is not None else SpyTill()})


def tree_state(folder):
    """Every file under `folder` with its bytes, size, mode and modification time (a read must change none of them)."""
    return {str(p.relative_to(folder)): (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns)
            for p in sorted(Path(folder).rglob("*")) if p.is_file()}


class OwnerGate(unittest.TestCase):
    def test_every_denial_is_one_fixed_response_given_before_any_read(self):
        denied = {
            "switched off, owner enrolled": (DashboardConfig(owners=frozenset({OWNER})), SignIn(live())),
            "switched on, nobody enrolled": (DashboardConfig(enabled=True), SignIn(live())),
            "no sign-in (only header claims)": (ON, access.NO_SIGN_IN),
            "sign-in missing": (ON, None),
            "identity passed through as a string": (ON, SignIn(OWNER)),
            "identity passed through as a dict": (ON, SignIn({"principal": OWNER, "expires": live().expires})),
            "session look-alike": (ON, SignIn(SimpleNamespace(principal=OWNER, expires=live().expires))),
            "empty principal": (DashboardConfig(enabled=True, owners=frozenset({OWNER, ""})), SignIn(live(""))),
            "not enrolled": (ON, SignIn(live(STRANGER))),
            "expired session": (ON, SignIn(Session(OWNER, LATER))),
            "naive expiry": (ON, SignIn(Session(OWNER, (NOW + timedelta(hours=1)).replace(tzinfo=None)))),
            "revoked while still enrolled": (DashboardConfig(enabled=True, owners=frozenset({OWNER}),
                                                             revoked=frozenset({OWNER})), SignIn(live())),
            "revoked list read as a list": (DashboardConfig(enabled=True, owners=frozenset({OWNER}),
                                                            revoked=[STRANGER]), SignIn(live())),  # type: ignore[arg-type]
            "sign-in fails": (ON, SignIn(RuntimeError("sign-in down"))),
        }
        paths = sorted(views.ROUTES) + ["/inventory", "/../", "//", "/nope"]
        head_denied = replace(views.DENIED, body=b"")      # HEAD: the same denial, no body
        for reason, (config, sign_in) in denied.items():
            for method in ("GET", "HEAD", "POST", "DELETE"):
                for path in paths:
                    with self.subTest(reason=reason, method=method, path=path):
                        till = SpyTill()
                        got = ask(method, path, (("period", "zz"),), config=config, sign_in=sign_in, till=till)
                        if method == "HEAD":
                            self.assertEqual(got, head_denied)
                        else:
                            self.assertIs(got, views.DENIED)
                        self.assertEqual(till.reads, 0)
        self.assertEqual((views.DENIED.status, views.DENIED.outcome), (403, "denied"))

    def test_only_the_approved_owner_gets_the_page_and_it_never_shows_who_they_are(self):
        with till_state((NOW, every_status_rows())) as state:
            till = SpyTill(views.TillSource(state, IDENTITY))
            page = ask(till=till)
            self.assertEqual((page.status, page.outcome, till.reads), (200, "shown", 1))
            self.assertIn(b"Till snapshot (current): last good read 2026-12-02 12:00 PST.", page.body)
            self.assertIn(b"<h2>Sales</h2><p>Not available: no qualified sales source.", page.body)
            head = ask("HEAD", till=till)
            self.assertEqual((head.status, head.body), (200, b""))
            other = ask(till=SpyTill(views.TillSource(state, OTHER_STORE)))   # another till's cache is not this till
            self.assertIn(b"Till snapshot: not available.", other.body)
            self.assertIn(b"belongs to a different till", other.body)
            self.assertNotIn(b"Fixture", other.body)
        grant = access.authorize(views.Request("GET", "/"), ON, SignIn(live()), LATER)
        self.assertIsNotNone(grant)
        for shown in (page.body, repr(page).encode(), repr(ON).encode(), repr(live()).encode(), repr(grant).encode(),
                      repr(views.Request("GET", "/", (), CLAIMS)).encode()):
            self.assertNotIn(OWNER.encode(), shown)
        self.assertEqual(access.entitlement(ON, OWNER).state, "approved")
        self.assertEqual(access.entitlement(ON, STRANGER).state, "not-approved")
        self.assertEqual(access.entitlement(DashboardConfig(enabled=True, owners=frozenset({OWNER}),
                                                            revoked=frozenset({OWNER})), OWNER).state, "revoked")

    def test_each_request_is_checked_so_revocation_and_expiry_end_a_live_session(self):
        sign_in = SignIn(live(minutes=10))          # one session, still presented by the browser
        self.assertEqual(ask(sign_in=sign_in, now=NOW).status, 200)
        self.assertEqual(ask(sign_in=sign_in, now=NOW + timedelta(minutes=9, seconds=59)).status, 200)
        self.assertIs(ask(sign_in=sign_in, now=NOW + timedelta(minutes=10)), views.DENIED)   # expiry is exclusive
        revoked = DashboardConfig(enabled=True, owners=frozenset({OWNER}), revoked=frozenset({OWNER}))
        self.assertIs(ask(sign_in=sign_in, now=NOW, config=revoked), views.DENIED)
        removed = DashboardConfig(enabled=True, owners=frozenset({STRANGER}))
        self.assertIs(ask(sign_in=sign_in, now=NOW, config=removed), views.DENIED)
        self.assertIs(ask(sign_in=sign_in, now=NOW, config=owner_dashboard.OFF), views.DENIED)

    def test_no_view_can_be_reached_around_the_gate(self):
        public = sorted(n for n, v in vars(views).items()
                        if inspect.isfunction(v) and v.__module__ == views.__name__ and not n.startswith("_"))
        self.assertEqual(public, ["handle"], "the only public entry point is handle(); views are registered routes")
        approved = access.OwnerEntitlement(OWNER, "approved")
        with self.assertRaises(PermissionError):
            access.Grant(object(), approved, live().expires)                  # a Grant cannot be made by hand
        for path, (handler, _) in views.ROUTES.items():
            for fake in (None, SimpleNamespace(entitlement=approved, expires=live().expires), "approved"):
                with self.subTest(path=path, grant=type(fake).__name__):
                    till = SpyTill()
                    with self.assertRaises(PermissionError):
                        handler(fake, {}, {"till": till}, LATER)
                    self.assertEqual(till.reads, 0)


class PrivateResponses(unittest.TestCase):
    CANARY = "zz-echo-canary"

    def test_methods_paths_and_parameters_outside_a_route_are_refused_without_echo(self):
        refused = {
            ("POST", "/", ()): views.NOT_ALLOWED, ("PUT", "/", ()): views.NOT_ALLOWED,
            ("DELETE", "/", ()): views.NOT_ALLOWED, ("OPTIONS", "/", ()): views.NOT_ALLOWED,
            ("GET", f"/{self.CANARY}", ()): views.NOT_FOUND, ("GET", "/index.html", ()): views.NOT_FOUND,
            ("GET", "/", (("period", self.CANARY),)): views.BAD_REQUEST,
            ("GET", "/", (("period", "Week"),)): views.BAD_REQUEST,
            ("GET", "/", (("period", "week"), ("period", "month"))): views.BAD_REQUEST,
            ("GET", "/", ((self.CANARY, "1"),)): views.BAD_REQUEST,
        }
        for (method, path, query), expected in refused.items():
            with self.subTest(method=method, path=path, query=query):
                till = SpyTill()
                response = ask(method, path, query, till=till)
                self.assertIs(response, expected)
                self.assertNotIn(self.CANARY.encode(), response.body + repr(response.headers).encode())
        for key in ("today", "week", "month", "ytd", "all"):
            with self.subTest(period=key):
                page = ask(query=(("period", key),))
                self.assertEqual(page.status, 200)
                self.assertIn(f'href="?period={key}" aria-current="true"'.encode(), page.body)
                self.assertEqual(page.body.count(b'aria-current="true"'), 1)    # the selected period
                self.assertEqual(page.body.count(b'aria-current="page"'), 1)    # the page itself

    def test_a_failing_source_is_unavailable_not_a_traceback(self):
        response = ask(till=SpyTill(RuntimeError(f"/private/{self.CANARY}")))
        self.assertIs(response, views.FAILED)
        self.assertNotIn(self.CANARY.encode(), response.body)

    def test_head_has_no_body_on_any_path(self):
        """HTTP HEAD never carries a body (a host sending one can corrupt a kept-alive connection): denied, error and
        shown answers alike keep GET's status, outcome and headers and drop only the body."""
        cases = {   # name: ask() arguments other than the method
            "denied": dict(sign_in=access.NO_SIGN_IN),
            "unknown path": dict(path="/nope"),
            "bad parameter": dict(query=(("period", "zz"),)),
            "failing source": dict(till=SpyTill(RuntimeError("down"))),
            "shown": {},
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                get, head = ask("GET", **kwargs), ask("HEAD", **kwargs)
                self.assertNotEqual(get.body, b"")
                self.assertEqual((head.status, head.outcome, head.headers, head.body),
                                 (get.status, get.outcome, get.headers, b""))
        self.assertEqual([ask("HEAD", **kwargs).status for kwargs in cases.values()], [403, 404, 400, 500, 200])

    def test_every_response_is_no_store_private_and_self_contained(self):
        with till_state((NOW, every_status_rows())) as state:
            till = views.TillSource(state, IDENTITY)
            pages = [ask(till=till), ask(path="/inventory", till=till), ask(path="/sells", till=till), ask(path="/item", query=(("key", "FX-FIVE"),), till=till)]
        self.assertEqual([p.status for p in pages], [200] * 4)
        responses = [views.DENIED, views.NOT_ALLOWED, views.NOT_FOUND, views.BAD_REQUEST, views.FAILED] + pages
        for response in responses:
            with self.subTest(outcome=response.outcome, size=len(response.body)):
                headers = dict(response.headers)
                self.assertIn(response.outcome, views.OUTCOMES)
                self.assertIn("no-store", headers["Cache-Control"])
                self.assertIn("private", headers["Cache-Control"])
                policy = headers["Content-Security-Policy"]
                self.assertIn("default-src 'none'", policy)
                self.assertIn("frame-ancestors 'none'", policy)
                self.assertIn("form-action 'self'", policy)
                self.assertIn("noindex", headers["X-Robots-Tag"])
                self.assertEqual(headers["Referrer-Policy"], "no-referrer")
                body = response.body.replace(b"<!doctype html>", b"")
                for outside in (b"http:", b"https:", b"<script", b"//", b"<link", b"<iframe", b"<img", b"url(",
                                b"@import", b"action=", b"<base"):
                    self.assertNotIn(outside, body)
                # Only the inventory search is a form, and it only reads (GET, to this same page).
                self.assertEqual(body.count(b"<form"), body.count(b'<form method="get" '))
                # The one stylesheet is inline and allowed only by its own hash: an edit to the CSS that is not the
                # hashed text (or a second style element) would be blocked by the browser, leaving the page unstyled.
                styles = re.findall(rb"<style>(.*?)</style>", body, re.S)
                self.assertEqual(len(styles), 1)
                digest = base64.b64encode(hashlib.sha256(styles[0]).digest()).decode()
                self.assertIn(f"style-src 'sha256-{digest}';", policy)
                self.assertNotIn("'unsafe-inline'", policy)
                self.assertNotIn(b" style=", body)
        self.assertEqual(pages[1].body.count(b"<form"), 1)


class ReadsChangeNothing(unittest.TestCase):
    def test_owner_and_denied_requests_leave_the_till_state_byte_for_byte_unchanged(self):
        with till_state((NOW, every_status_rows()), failure=("unreachable", NOW + timedelta(minutes=1))) as state:
            before = tree_state(state)
            self.assertTrue(before)
            till = views.TillSource(state, IDENTITY)
            for key in ("today", "week", "month", "ytd", "all"):
                self.assertEqual(ask(query=(("period", key),), till=till).status, 200)
                self.assertEqual(ask(path="/inventory", query=(("period", key), ("q", "fixture"), ("sort", "count")),
                                     till=till).status, 200)
                self.assertEqual(ask(path="/sells", query=(("period", key),), till=till).status, 200)
                self.assertEqual(ask(path="/item", query=(("period", key), ("key", "FX-NEG")), till=till).status, 200)
            self.assertIn(b"Till snapshot (the till could not be reached on the last try)", ask(till=till).body)
            ask("HEAD", till=till)
            ask("POST", till=till)
            ask(sign_in=SignIn(live(STRANGER)), till=till)
            self.assertEqual(tree_state(state), before)

    def test_a_read_with_no_cache_creates_none(self):
        with till_state() as state:
            self.assertIn(b"Till snapshot: none read yet.", ask(till=views.TillSource(state, IDENTITY)).body)
            self.assertEqual(sorted(state.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
