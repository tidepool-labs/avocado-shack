"""Owner dashboard boundary (AGE-596, Spec Kit hass-owner-dashboard V01). T002 skeleton contract; T003 extends this module.

Contract: the dashboard is private and read only. It ships switched off; no public, publish or deploy path loads it; its
modules import only allowlisted hass read modules and no outbound transport; its fixtures live outside the checkout.
Believable bugs caught: a config read from a file as the string "false" (truthy) opening the dashboard, or an enabled
switch with nobody enrolled; a dashboard module importing the Clover client, sync or the site publisher, or reaching the
allowlisted cache's writers (`from hass.clover.cache import write_items`, `cache.write_items(...)`, a getattr or alias of
the module), or a new writer added to an allowlisted module without being listed in HASS_WRITERS; the storefront,
the site generator or a deploy unit importing or naming the dashboard; a published site file carrying a dashboard path;
fixture data written into the checkout or readable under another till.
"""
import ast
import os
import re
import stat
import subprocess
import unittest
from pathlib import Path

from hass import owner_dashboard, sitegen
from hass.clover import cache
from hass.content_model import REPO_ROOT, load_and_validate
from hass.owner_dashboard import ALLOWED_HASS_IMPORTS, HASS_WRITERS, OUTBOUND_MODULES, DashboardConfig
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
        tracked = subprocess.run(["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, check=True).stdout
        offenders = []
        for rel in filter(None, tracked.decode("utf-8").split("\0")):
            if rel.startswith(("hass/owner_dashboard/", "hass/tests/")) or rel.endswith((".md", ".txt")):
                continue
            path = REPO_ROOT / rel
            if not path.is_file() or path.is_symlink() or path.stat().st_size > 2_000_000:
                continue
            text = path.read_bytes().decode("utf-8", "replace")
            if any(mark in text for mark in MARKS):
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


if __name__ == "__main__":
    unittest.main()
