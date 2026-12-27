"""AV-CI-SHARD-1: the hass/tests CI planner (hass/tests/ci_shards.py): stable shards, the union proof, the
changed-files -> test-modules map with its FULL fallbacks, and the aggregate verdict."""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import cast
from unittest import mock

from hass.tests import ci_shards as cs


def graph(files):
    """build_graph over an in-memory tree written to a temp dir."""
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    texts, edges = cs.build_graph(root, sorted(files))
    tmp.cleanup()
    return texts, edges


TREE = {
    "hass/__init__.py": '"""pkg"""\n',
    "hass/leaf.py": "VALUE = 1\n",
    "hass/mid.py": "from hass import leaf\n",
    "hass/hub.py": "from . import mid\n",
    "hass/runner.py": "import subprocess\nsubprocess.run(['node', 'hass/screen.cjs'])\n",
    "hass/screen.cjs": "const env = require('./qa-env.cjs');\n",
    "hass/qa-env.cjs": "module.exports = {};\n",
    "hass/lonely.py": "X = 2\n",
    "hass/prose.py": '"""Mentions lonely.py in a docstring only."""\n# and lonely.py in a comment\n',
    "hass/tests/__init__.py": "",
    "hass/tests/test_leaf.py": "from hass.leaf import VALUE\n",
    "hass/tests/test_hub.py": "from hass import hub\n",
    "hass/tests/test_shot.py": "from hass import runner\n",
    "hass/tests/test_doc.py": "DOC = 'docs/hass/GUIDE.md'\n",
    "hass/tests/test_prose.py": "from hass import prose\n",
    "hass/tests/test_reuse.py": "from hass.tests.test_leaf import VALUE\n",
}
MODULES = sorted(Path(p).stem for p in TREE if p.startswith("hass/tests/test_"))


class PartitionTest(unittest.TestCase):
    def test_every_module_once_and_stable(self):
        names = [f"test_{i:03d}" for i in range(40)]
        weights = {n: (i * 7) % 13 + 1 for i, n in enumerate(names)}
        shards = cs.partition(names, 4, weights)
        self.assertEqual(len(shards), 4)
        ok, lines = cs.union_proof(names, shards)
        self.assertTrue(ok, lines)
        self.assertEqual(shards, cs.partition(list(reversed(names)), 4, weights))  # input order never matters
        loads = [sum(weights[n] for n in s) for s in shards]
        self.assertLessEqual(max(loads) - min(loads), max(weights.values()))

    def test_more_shards_than_modules(self):
        self.assertEqual(cs.partition(["test_a", "test_b"], 4, {}), [["test_a"], ["test_b"]])

    def test_union_proof_names_each_difference(self):
        ok, lines = cs.union_proof(["a", "b", "c"], [["a", "b"], ["b", "d"]])
        self.assertFalse(ok)
        text = "\n".join(lines)
        self.assertIn("DIFFERENT", text)
        self.assertIn("missing: c", text)
        self.assertIn("extra: d", text)
        self.assertIn("duplicated: b", text)


PARALLEL_MODULE = '''\
import os, shutil, subprocess, tempfile, time, unittest
from pathlib import Path

SHARED = Path(os.environ["CI20_TEST_ROOT"])
CHECKOUT = Path(__file__).resolve().parents[2]
SCENARIO = os.environ["CI20_SCENARIO"]


def wait_for(name):
    end = time.monotonic() + 10
    while not (SHARED / name).exists():
        if time.monotonic() > end:
            raise AssertionError("timed out waiting for " + name)
        time.sleep(0.02)


def status():
    return subprocess.run(["git", "status", "--porcelain"], cwd=CHECKOUT, capture_output=True, text=True, check=True).stdout


class Work(unittest.TestCase):
    def test_one(self):
        (SHARED / __name__).write_text(f"{tempfile.gettempdir()}|{CHECKOUT}|{os.getcwd()}|{os.getpid()}")
        if SCENARIO == "late":  # no lane waits for another; LATE_START decides which process starts when
            (SHARED / ("done-" + __name__)).touch()
            return
        if __name__.endswith("test_a"):
            # the sibling: a default-named scratch dir inside ITS checkout, created after the observer's first look
            wait_for("b-before")
            scratch = Path(tempfile.mkdtemp(dir=CHECKOUT))
            (scratch / "file").touch()  # git status lists an untracked dir only once it holds a file
            (SHARED / "a-ready").touch()
            try:
                wait_for("b-done")
            finally:
                shutil.rmtree(scratch)
            return
        # the observer: the unfiltered "this run left the checkout as it found it" assert
        try:
            before = status()
            (SHARED / "b-before").touch()
            wait_for("a-ready")
            if SCENARIO == "leak":
                (Path(tempfile.mkdtemp(dir=CHECKOUT)) / "shot.png").touch()  # same shape as the sibling's, but left behind by the code under test
            self.assertEqual(status(), before)
        finally:
            (SHARED / "b-done").touch()
'''
# Python imports this in every process it starts. The first worker process to start then waits until two lanes are
# done, which is what a slow start on a busy runner amounts to.
LATE_START = '''\
import os, sys, time
from pathlib import Path

SHARED = Path(os.environ["CI20_TEST_ROOT"])
if "--multiprocessing-fork" in sys.argv:
    try:
        open(SHARED / "held", "x").close()
    except FileExistsError:
        pass
    else:
        end = time.monotonic() + 10
        while len(list(SHARED.glob("done-*"))) < 2 and time.monotonic() < end:
            time.sleep(0.02)
'''


class ParallelRunTest(unittest.TestCase):
    """Each --workers lane runs in its own checkout, so one lane's scratch is invisible to the other's whole-checkout status.

    Protects the clean-checkout asserts in test_preview/test_fixture_chat/test_demo_browser_photo, which stay unfiltered.
    Bugs that fail it: lanes sharing one checkout (the sibling's dir shows in the observer's status), a runner that hides
    every untracked dir (the observer's own leak passes), a dropped lane, a shared temporary root, an ignored failure.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.shared = Path(tmp.name) / "repo", Path(tmp.name) / "shared"
        self.shared.mkdir()
        tests = self.root / "hass" / "tests"
        tests.mkdir(parents=True)
        (tests / "__init__.py").touch()
        (tests.parent / "__init__.py").touch()
        shutil.copyfile(cs.__file__, tests / "ci_shards.py")
        self.names = ["test_a", "test_b"]
        for name in self.names:
            (tests / f"{name}.py").write_text(PARALLEL_MODULE, encoding="utf-8")
        for args in (("init", "-q"), ("add", "-A"), ("commit", "-q", "-m", "base")):
            subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                           check=True, capture_output=True)

    def run_scenario(self, scenario, workers="2", env=None):
        rec = self.root.parent / f"record-{scenario}"
        run = subprocess.run([sys.executable, "-B", str(self.root / "hass" / "tests" / "ci_shards.py"), "run", "--shard", "0",
                              "--workers", workers, "--record-dir", str(rec)],
                             cwd=self.root, capture_output=True, text=True, timeout=60,
                             env={**os.environ, "CI20_TEST_ROOT": str(self.shared), "CI20_SCENARIO": scenario,
                                  "HASS_PLAN": json.dumps({"tier": "full", "shards": [self.names]}), **(env or {})})
        # A run that raised wrote no record. Show why here: the caller's look at the exit code comes too late for that.
        self.assertTrue((rec / "0.json").exists(),
                        f"no shard record, exit {run.returncode}\n{run.stdout[-1500:]}{run.stderr[-3000:]}")
        seen = {name: self.shared.joinpath(f"hass.tests.{name}").read_text().split("|") for name in self.names}
        for marker in self.shared.iterdir():
            marker.unlink()
        return run, json.loads((rec / "0.json").read_text()), (rec / "0.log").read_text(), seen

    def untracked(self):
        out = subprocess.run(["git", "-C", str(self.root), "status", "--porcelain"], check=True, capture_output=True, text=True)
        return out.stdout

    def test_sibling_scratch_is_invisible_but_a_leak_in_the_observing_checkout_fails(self):
        run, result, log, seen = self.run_scenario("sibling")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual((result["modules"], result["tests_run"], result["ok"]), (self.names, 2, True))
        # Worker duration rows must survive log replay; the old interpreter still reports the same passing cases.
        case_rows = re.findall(r"^\d+\.\d{3}s +test_one \(([^)]+)\)$", log, re.M)
        expected = [f"hass.tests.{name}.Work.test_one" for name in self.names] if sys.version_info >= (3, 12) else []
        self.assertCountEqual(case_rows, expected)
        (tmp_a, checkout_a, cwd_a, _), (tmp_b, checkout_b, cwd_b, _) = (seen[name] for name in self.names)
        self.assertNotEqual((tmp_a, checkout_a), (tmp_b, checkout_b))
        self.assertEqual((cwd_a, cwd_b), (checkout_a, checkout_b))
        self.assertNotIn(str(self.root), (checkout_a, checkout_b))
        self.assertEqual(self.untracked(), "")  # the parent checkout is nobody's worker checkout and keeps no worktree
        run, result, log, _ = self.run_scenario("leak")
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual((result["modules"], result["tests_run"], result["ok"], result["failures"]),
                         (self.names, 2, False, 1))
        self.assertIn("=" * 70 + "\nFAIL: test_one (hass.tests.test_b", log)
        self.assertEqual(self.untracked(), "")
        listed = subprocess.run(["git", "-C", str(self.root), "worktree", "list"], capture_output=True, text=True).stdout
        self.assertEqual(len(listed.splitlines()), 1)  # worker checkouts are removed after the run

    def test_three_lanes_each_get_their_own_checkout_and_temporary_root(self):
        # check.yml asks for three lanes per shard. Bugs that fail it: a parser or a packer that stops at two (the third
        # module then runs in a sibling's lane and reports that lane's checkout), a lane without its own TMPDIR, and a
        # lane handed to a process that already ran another one: that process imported hass from the other checkout.
        # Here two lanes end before the third lane's process is up, the order that needs every lane to own a process.
        self.names.append("test_c")
        (self.root / "hass" / "tests" / "test_c.py").write_text(PARALLEL_MODULE, encoding="utf-8")
        for args in (("add", "-A"), ("commit", "-q", "-m", "third module")):
            subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                           check=True, capture_output=True)
        hook = self.root.parent / "late-start"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(LATE_START, encoding="utf-8")
        run, result, _, seen = self.run_scenario("late", workers="3", env={"PYTHONPATH": str(hook)})
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual((result["modules"], result["tests_run"], result["ok"]), (self.names, 3, True))
        self.assertEqual(len({tmp for tmp, _, _, _ in seen.values()}), 3, seen)
        self.assertEqual(len({checkout for _, checkout, _, _ in seen.values()}), 3, seen)
        self.assertEqual(len({pid for _, _, _, pid in seen.values()}), 3, seen)
        for _, checkout, cwd, _ in seen.values():
            self.assertEqual(cwd, checkout)
            self.assertNotEqual(checkout, str(self.root))
        self.assertEqual(self.untracked(), "")
        listed = subprocess.run(["git", "-C", str(self.root), "worktree", "list"], capture_output=True, text=True).stdout
        self.assertEqual(len(listed.splitlines()), 1)


class TimedResultTest(unittest.TestCase):
    def test_class_set_up_time_counts_for_its_module(self):
        # The measured seconds become the shard weights. Bug: only the time inside each test was counted, so a module
        # that does its work in setUpClass weighed almost nothing and its shard ran minutes longer than planned.
        clock = [100.0]

        class Slow(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                clock[0] += 190

            def test_one(self):
                clock[0] += 7

            def test_two(self):
                clock[0] += 1

        class Quick(unittest.TestCase):
            def test_one(self):
                clock[0] += 2

        Slow.__module__, Quick.__module__ = "hass.tests.test_zz_slow", "hass.tests.test_zz_quick"
        suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(case) for case in (Slow, Quick))
        with mock.patch.object(cs.time, "perf_counter", lambda: clock[0]):
            result = cast(cs.TimedResult, unittest.TextTestRunner(stream=io.StringIO(), resultclass=cs.TimedResult).run(suite))
        self.assertEqual((result.testsRun, result.wasSuccessful()), (3, True))
        self.assertEqual(result.seconds, {"hass.tests.test_zz_slow": 198.0, "hass.tests.test_zz_quick": 2.0})


class InventoryTest(unittest.TestCase):
    def test_walk_matches_discovery_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            for rel in ("test_a.py", "tests_b.py", "helper.py", "pkg/__init__.py", "pkg/test_c.py",
                        "fixtures/test_not_a_package.py"):
                (t / rel).parent.mkdir(parents=True, exist_ok=True)
                (t / rel).write_text("")
            self.assertEqual(cs.all_modules(t), ["pkg.test_c", "test_a", "tests_b"])

    def test_real_tree_full_plan_covers_every_module(self):
        modules = cs.all_modules()
        self.assertIn("test_ci_shards", modules)
        plan = cs.make_plan("push", "HEAD^1", cs.DEFAULT_SHARDS, cs.load_weights(), modules)
        self.assertEqual(plan["tier"], "full")
        self.assertEqual(len(plan["shards"]), cs.DEFAULT_SHARDS)
        ok, lines = cs.union_proof(modules, plan["shards"])
        self.assertTrue(ok, lines)


class GraphTest(unittest.TestCase):
    def setUp(self):
        self.texts, self.edges = graph(TREE)

    def test_imports_relative_imports_and_mentions(self):
        self.assertIn("hass/leaf.py", self.edges["hass/mid.py"])
        self.assertIn("hass/mid.py", self.edges["hass/hub.py"])  # from . import mid
        self.assertIn("hass/screen.cjs", self.edges["hass/runner.py"])  # a path in a string constant
        self.assertIn("hass/qa-env.cjs", self.edges["hass/screen.cjs"])  # require() in JS
        self.assertIn("hass/tests/test_leaf.py", self.edges["hass/tests/test_reuse.py"])

    def test_docstrings_and_comments_are_not_references(self):
        self.assertNotIn("hass/lonely.py", self.edges["hass/prose.py"])

    def sel(self, *paths):
        return cs.select(list(paths), MODULES, self.texts, self.edges)

    def test_changed_module_selects_tests_that_reach_it(self):
        self.assertEqual(self.sel("hass/leaf.py"), ({"test_leaf", "test_hub", "test_reuse"}, None))
        self.assertEqual(self.sel("hass/qa-env.cjs"), ({"test_shot"}, None))  # test -> runner -> screen -> qa-env

    def test_changed_test_module_selects_itself_and_its_importers(self):
        self.assertEqual(self.sel("hass/tests/test_leaf.py"), ({"test_leaf", "test_reuse"}, None))

    def test_docs_are_mapped_by_mention(self):
        self.assertEqual(self.sel("docs/hass/GUIDE.md"), ({"test_doc"}, None))
        self.assertEqual(self.sel("docs/hass/OTHER.md"), ({"test_doc"}, None))  # its directory is named
        self.assertEqual(self.sel("planning/notes.md"), (set(), None))  # known area, no test reads it
        self.assertEqual(self.sel("BUILD_LEDGER.md"), (set(), None))

    def test_full_suite_fallbacks(self):
        for path in (".github/workflows/check.yml", "hass/tests/run_parallel.py", "hass/tests/fixtures/x.json",
                     "hass/tests/ci_weights.json", "hass/__init__.py", "hass/ops/catalog.py", "hass/content/a.json",
                     "hass/templates/page.html", "package-lock.json",
                     "hass/lonely.py",  # a hass module no test reaches
                     "hass/new_file.txt",  # an unmapped hass path
                     "toplevel.cfg", "newarea/thing.py", "scripts/hass/unreferenced.py"):
            with self.subTest(path=path):
                selected, why = self.sel("hass/leaf.py", path)
                self.assertIsNone(selected)
                self.assertTrue(why.startswith(path), why)

    def test_shared_library_runs_everything(self):
        files = dict(TREE)
        for i in range(10):
            files[f"hass/tests/test_more{i}.py"] = "from hass import hub\n"
        texts, edges = graph(files)
        modules = sorted(Path(p).stem for p in files if p.startswith("hass/tests/test_"))
        selected, why = cs.select(["hass/mid.py"], modules, texts, edges)
        self.assertIsNone(selected)
        self.assertIn("shared library", why)


class ScriptPlanTest(unittest.TestCase):
    PATH = "scripts/hass/install_probe.py"
    TEST = "test_install_probe"
    MODULES = [cs.SMOKE, cs.PRIVACY_GUARD, TEST, "test_other", "test_qa"]

    def plan(self, consumer, additional_consumers=False):
        # The shared helper deliberately mentions the directory, a glob in a *different*
        # directory, and a longer filename: none is a dependency on install_probe.py.
        files = {self.PATH: "VALUE = 1\n", "hass/qa_helpers.py":
                 "SCRIPTS = 'scripts'\nPATTERN = 'hass/ops/*.py'\nNAME = 'other_install_probe.py'\n"}
        for module in self.MODULES:
            files[cs.test_path(module)] = "from hass import qa_helpers\n"
        files[cs.test_path(self.TEST)] += consumer
        if additional_consumers:
            files[cs.test_path("test_other")] += "import scripts.hass.install_probe\n"
            files[cs.test_path("test_qa")] += "from install_probe import VALUE\n"
        texts, edges = graph(files)
        with mock.patch.object(cs, "changed_paths", return_value=[self.PATH]), \
                mock.patch.object(cs, "build_graph", return_value=(texts, edges)), \
                contextlib.redirect_stdout(io.StringIO()):
            return cs.make_plan("pull_request", "base", 4, {}, self.MODULES)

    def test_script_selects_its_consumer_not_users_of_shared_qa_helpers(self):
        # Catches both broad token fan-out and dropping an import-only or literal-only consumer.
        for consumer in ("from scripts.hass import install_probe\n", "import install_probe\n",
                         "PATH = 'scripts/hass/install_probe.py'\n", "NAME = 'install_probe'\n"):
            with self.subTest(consumer=consumer):
                plan = self.plan(consumer)
                self.assertEqual(plan["tier"], "affected", plan["reason"])
                self.assertEqual(plan["shards"], [sorted([cs.SMOKE, cs.PRIVACY_GUARD, self.TEST])])

    def test_script_selects_matching_directory_glob_not_unrelated_glob(self):
        files = {
            self.PATH: "VALUE = 1\n",
            cs.test_path(self.TEST): "import scripts.hass.install_probe\n",
            cs.test_path("test_other"): "PATTERN = 'scripts/hass/*.py'\n",
            cs.test_path("test_qa"): "PATTERN = 'hass/ops/*.py'\n",
        }
        texts, edges = graph(files)
        selected, reason = cs.select([self.PATH], self.MODULES, texts, edges)
        self.assertIsNone(reason)
        self.assertEqual(selected, {self.TEST, "test_other"})

    def test_script_used_by_majority_is_full_even_below_budget(self):
        # Catches treating widely imported scripts like local scripts just because they are cheap.
        plan = self.plan("from scripts.hass import install_probe\n", additional_consumers=True)
        self.assertEqual(plan["tier"], "full")
        self.assertIn("shared library, reached by 3 of 5", plan["reason"])
        self.assertTrue(cs.union_proof(self.MODULES, plan["shards"])[0])


def record(key, modules, tests, ok=True):
    return {"shard": key, "modules": modules, "tests_run": tests, "ok": ok, "failures": 0 if ok else 1,
            "errors": 0, "skipped": 0, "seconds": 1.0}


class WeightReaderTest(unittest.TestCase):
    """load_weights over real temporary JSON files: a defect means {} plus ONE fixed warning, never an exception."""
    WARNING = (f"::warning::shard weights unavailable (seconds must map module names to ints >= 1); "
               f"every module weighs {cs.DEFAULT_WEIGHT}s\n")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def read(self, raw, name="weights.json"):
        """(result, stdout) of cs.load_weights on a file holding `raw` (text); raw None = absent file."""
        path = self.dir / name
        if raw is not None:
            path.write_text(raw, encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = cs.load_weights(path)
        return result, out.getvalue()

    def test_non_mapping_seconds_warns_and_falls_back(self):
        for seconds in ("[]", "[1, 2]", "null", "3", '"slow"', "true", "false"):
            with self.subTest(seconds=seconds):
                raw = '{"seconds": %s}' % seconds
                path = self.dir / "weights.json"
                path.write_text(raw, encoding="utf-8")
                before = (path.read_bytes(), path.stat().st_mode)
                result, out = self.read(raw)
                self.assertEqual(result, {})
                self.assertEqual(out, self.WARNING)
                self.assertEqual((path.read_bytes(), path.stat().st_mode), before)

    def test_valid_weight_maps_are_unchanged(self):
        high, low = cs.DEFAULT_WEIGHT + 40, 1
        for data in ({}, {"test_a": high}, {"test_z": low, "test_a": high, "test_m": cs.DEFAULT_WEIGHT},
                     {"test_a": high, "test_z": low, "test_m": cs.DEFAULT_WEIGHT}):
            with self.subTest(data=data):
                result, out = self.read(json.dumps({"seconds": data}))
                self.assertEqual(result, data)
                self.assertEqual(out, "")

    def test_full_shard_weights_do_not_change_the_pr_budget(self):
        path = self.dir / "weights.json"
        path.write_text(json.dumps({
            "seconds": {cs.SMOKE: 1, cs.PRIVACY_GUARD: 1, "test_leaf": 479, "test_other": 100},
            "full_shard_seconds": {"test_leaf": 25},
        }), encoding="utf-8")
        budget = cs.load_weights(path)
        scheduling = cs.load_weights(path, full_shard=True)
        self.assertEqual(scheduling, budget | {"test_leaf": 25})
        modules = [cs.SMOKE, cs.PRIVACY_GUARD, "test_leaf", "test_other"]
        with mock.patch.object(cs, "changed_paths", return_value=["hass/leaf.py"]), \
                mock.patch.object(cs, "build_graph", return_value=({}, {
                    cs.test_path("test_leaf"): {"hass/leaf.py"}})):
            plan = cs.make_plan("pull_request", "base", 2, budget, modules, full_shard_weights=scheduling)
        self.assertEqual(plan["tier"], "full")  # original budget is 481 seconds, not 27
        self.assertEqual(plan["shards"], cs.partition(modules, 2, scheduling))
        self.assertNotEqual(plan["shards"], cs.partition(modules, 2, budget))
        self.assertTrue(cs.union_proof(modules, plan["shards"])[0])

    def test_existing_invalid_weights_keep_fallback(self):
        cases = {"absent": None, "malformed": "{not json", "root-null": "null", "root-list": "[]",
                 "missing-seconds": "{}", "zero": '{"seconds": {"test_a": 0}}',
                 "negative": '{"seconds": {"test_a": -2}}', "bool": '{"seconds": {"test_a": true}}',
                 "string": '{"seconds": {"test_a": "9"}}'}
        for label, raw in cases.items():
            with self.subTest(case=label):
                result, out = self.read(raw, name=f"{label}.json")
                self.assertEqual(result, {})
                self.assertEqual(out.count("::warning::shard weights unavailable"), 1)
                self.assertEqual(out.count("\n"), 1)

    def test_default_weight_fallback_plan_covers_every_module_once(self):
        modules = ["test_d", "test_b", "test_a", "test_c", "test_e"]
        weights, _ = self.read('{"seconds": []}')
        self.assertEqual(weights, {})
        plan = cs.make_plan("push", "base", 2, weights, modules)
        self.assertEqual(plan["tier"], "full")
        self.assertEqual(plan["modules"], len(modules))
        ok, lines = cs.union_proof(sorted(modules), plan["shards"])
        self.assertTrue(ok, lines)
        self.assertIn("IDENTICAL", lines[0])
        # equal default weights: heaviest-first ties break by name onto the lightest shard (lower index first)
        self.assertEqual(plan["shards"], [["test_a", "test_c", "test_e"], ["test_b", "test_d"]])
        again = cs.make_plan("push", "base", 2, weights, list(reversed(modules)))
        self.assertEqual(again["shards"], plan["shards"])


class VerifyTest(unittest.TestCase):
    MODS = ["test_a", "test_b", "test_c"]
    FULL = {"tier": "full", "reason": "push", "event": "push", "shards": [["test_a", "test_c"], ["test_b"]],
            "tests": 5}
    NEEDS = {"quick": {"result": "success"}, "site": {"result": "success"}, "hass": {"result": "success"}}

    def run_verify(self, plan=None, needs=None, records=None, recomputed=None):
        plan = plan or self.FULL
        records = records if records is not None else {"0": record("0", ["test_a", "test_c"], 3),
                                                       "1": record("1", ["test_b"], 2)}
        recomputed = plan if recomputed is None else recomputed
        problems, _ = cs.verify(plan, recomputed, needs or self.NEEDS, records, {}, self.MODS)
        return problems

    def test_all_shards_ran_everything_once(self):
        self.assertEqual(self.run_verify(), [])

    def test_missing_record_fails(self):
        problems = self.run_verify(records={"0": record("0", ["test_a", "test_c"], 3)})
        self.assertTrue(any("shard 1: no record" in p for p in problems), problems)
        self.assertTrue(any("executed shard union differs" in p for p in problems), problems)

    def test_failed_shard_fails(self):
        problems = self.run_verify(records={"0": record("0", ["test_a", "test_c"], 3),
                                            "1": record("1", ["test_b"], 2, ok=False)})
        self.assertIn("shard 1: failed", problems)

    def test_plan_that_drops_a_module_fails(self):
        plan = dict(self.FULL, shards=[["test_a"], ["test_b"]], tests=4)
        problems = self.run_verify(plan=plan, records={"0": record("0", ["test_a"], 2),
                                                       "1": record("1", ["test_b"], 2)})
        self.assertIn("planned shard union differs from the expected module list", problems)

    def test_test_count_and_job_results_are_checked(self):
        problems = self.run_verify(records={"0": record("0", ["test_a", "test_c"], 2),
                                            "1": record("1", ["test_b"], 2)})
        self.assertIn("ran 4 tests, planned 5", problems)
        problems = self.run_verify(needs=dict(self.NEEDS, hass={"result": "skipped"}))
        self.assertIn("job hass result skipped, expected success", problems)
        problems = self.run_verify(needs=dict(self.NEEDS, site={"result": "failure"}))
        self.assertIn("job site result failure, expected success", problems)

    def test_recomputed_plan_must_match(self):
        other = dict(self.FULL, tier="affected", shards=[["test_a"]])
        problems = self.run_verify(recomputed=other)
        self.assertIn("the plan recomputed here differs from the quick job's plan", problems)

    def test_affected_tier_runs_in_quick_and_skips_shards(self):
        plan = {"tier": "affected", "reason": "x", "event": "pull_request", "shards": [["test_b"]], "tests": 2}
        needs = dict(self.NEEDS, hass={"result": "skipped"})
        self.assertEqual(self.run_verify(plan=plan, needs=needs, records={"quick": record("quick", ["test_b"], 2)}),
                         [])
        problems = self.run_verify(plan=plan, needs=self.NEEDS, records={"quick": record("quick", ["test_b"], 2)})
        self.assertIn("job hass result success, expected skipped", problems)

    def test_affected_plan_always_runs_the_private_file_guard(self):
        modules = sorted(set(MODULES) | {cs.SMOKE, cs.PRIVACY_GUARD})
        texts, edges = graph(TREE)
        with mock.patch.object(cs, "changed_paths", return_value=["branding/customer-export.db"]), \
                mock.patch.object(cs, "build_graph", return_value=(texts, edges)):
            plan = cs.make_plan("pull_request", "base", 4, {}, modules)
        self.assertEqual(plan["tier"], "affected")
        self.assertIn(cs.PRIVACY_GUARD, plan["shards"][0])

    def test_affected_cost_budget_boundary(self):
        modules = [cs.SMOKE, cs.PRIVACY_GUARD, "test_leaf", "test_other"]
        for cost, tier in ((240, "affected"), (241, "affected"),
                           (480, "affected"), (481, "full")):
            with self.subTest(cost=cost), \
                    mock.patch.object(cs, "changed_paths", return_value=["hass/leaf.py"]), \
                    mock.patch.object(cs, "build_graph", return_value=({}, {
                        cs.test_path("test_leaf"): {"hass/leaf.py"}})):
                weights = {cs.SMOKE: 1, cs.PRIVACY_GUARD: 1, "test_leaf": cost - 2}
                plan = cs.make_plan("pull_request", "base", 4, weights, modules)
                self.assertEqual(plan["tier"], tier)
                expected = modules if tier == "full" else modules[:3]
                self.assertTrue(cs.union_proof(expected, plan["shards"])[0])

    def test_non_pr_events_ignore_affected_budget(self):
        modules = [cs.SMOKE, cs.PRIVACY_GUARD, "test_leaf"]
        for event in ("push", "schedule", "workflow_dispatch"):
            with self.subTest(event=event), mock.patch.object(cs, "changed_paths") as changed:
                plan = cs.make_plan(event, "base", 4, {}, modules)
                self.assertEqual(plan["tier"], "full")
                self.assertTrue(cs.union_proof(modules, plan["shards"])[0])
                changed.assert_not_called()


if __name__ == "__main__":
    unittest.main()
