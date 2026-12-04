"""Owner dashboard boundary (AGE-596, Spec Kit hass-owner-dashboard V01). T002 skeleton contract; T003 extends this module.

Contract: the dashboard is private and read only. It ships switched off; no public, publish or deploy path loads it; its
modules import only allowlisted hass read modules and no outbound transport; its fixtures live outside the checkout.
Believable bugs caught: a config read from a file as the string "false" (truthy) opening the dashboard, or an enabled
switch with nobody enrolled; a dashboard module importing the Clover client, sync or the site publisher; the storefront,
the site generator or a deploy unit importing or naming the dashboard; a published site file carrying a dashboard path;
fixture data written into the checkout or readable under another till.
"""
import ast
import os
import stat
import subprocess
import unittest
from pathlib import Path

from hass import owner_dashboard, sitegen
from hass.clover import cache
from hass.content_model import REPO_ROOT, load_and_validate
from hass.owner_dashboard import ALLOWED_HASS_IMPORTS, OUTBOUND_MODULES, DashboardConfig
from hass.tests.owner_dashboard_fixtures import IDENTITY, NOW, OTHER_STORE, every_status_rows, till_state

PACKAGE = REPO_ROOT / "hass" / "owner_dashboard"
MARKS = ("owner_dashboard", "owner-dashboard")
PACKAGE_NAME = "hass.owner_dashboard"


def _outbound(name):
    return any(name == m or name.startswith(m + ".") for m in OUTBOUND_MODULES)


def _hass_ok(name):
    return name in ALLOWED_HASS_IMPORTS or name == PACKAGE_NAME or name.startswith(PACKAGE_NAME + ".")


def import_findings(source, filename="<dashboard module>"):
    """Every import in `source` a dashboard module may not make, as readable strings (empty when clean)."""
    found = []
    for node in ast.walk(ast.parse(source, filename)):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level > 1:
                found.append(f"relative import outside the package (level {node.level})")
                continue
            if node.level == 1:  # within hass.owner_dashboard
                continue
            base = node.module or ""
            if _outbound(base) or _hass_ok(base):
                names = [base]
            else:  # `from hass.clover import client` imports the submodule hass.clover.client
                names = [f"{base}.{a.name}" for a in node.names]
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
    return found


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
        }
        for source, finding in bad.items():
            with self.subTest(source=source):
                self.assertIn(finding, import_findings(source))
        clean = ("from hass.clover import cache, reads\nfrom hass.clover.cache import read\nimport hass.clover.mapper\n"
                 "from . import access\nfrom hass.owner_dashboard import periods\nimport sqlite3, json\n"
                 "from urllib.parse import quote\n")
        self.assertEqual(import_findings(clean), [])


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
