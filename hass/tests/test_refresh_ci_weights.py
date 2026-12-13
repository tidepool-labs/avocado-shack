"""Contract tests for turning successful Hass full-run artifacts into weights."""
import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import types
import unittest
from unittest import mock

import hass.tests
from hass.tests import ci_shards
from scripts.hass import refresh_ci_weights
from scripts.hass.refresh_ci_weights import reexported_keys, render_weights


def run(root, run_id, changes=None, shards=4):
    records = [
        {"shard": str(i), "tier": "full", "modules": [f"test_m{i}"],
         "ok": True, "tests_run": 1, "errors": 0, "failures": 0,
         "unexpected_successes": 0, "module_seconds": {f"test_m{i}": 1.0}}
        for i in range(shards)
    ]
    for i, fields in (changes or {}).items():
        records[i].update(fields)
    run_dir = root / run_id
    for i, record in enumerate(records):
        dest = run_dir / f"hass-record-{i}" / f"{i}.json"
        dest.parent.mkdir(parents=True)
        dest.write_text(json.dumps(record), encoding="utf-8")
    return run_dir


class RefreshWeightsTest(unittest.TestCase):
    def test_medians_filter_cross_shard_keys_and_keep_missing_modules_unweighted(self):
        # Last-writer-wins would overweight the re-exported test_m2 timing
        # or drop its later valid observation, and would not be repeatable.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = run(root, "100", {0: {"module_seconds": {"test_m0": 2.1, "test_m2": 900}},
                                      1: {"module_seconds": {"test_m0": 800, "test_m1": 0}},
                                      3: {"module_seconds": {"test_m3": 99}}})
            second = run(root, "200", {0: {"module_seconds": {"test_m0": 4.1}},
                                       2: {"module_seconds": {"test_m2": 8.2}}})
            latest = run(root, "300", {0: {"module_seconds": {"test_m0": 6.1}}})
            modules = {"test_m0", "test_m1", "test_m2", "test_new"}
            output = render_weights([first, second, latest], modules, set())
            self.assertEqual(json.loads(output)["seconds"], {"test_m0": 6, "test_m1": 1, "test_m2": 5})
            self.assertEqual(output, render_weights([latest, first, second], modules, set()))

    def test_a_run_is_read_for_the_shard_count_it_used_or_refused(self):
        # The shard count is a repository setting (HASS_SHARD_JOBS). Bug: only records 0 to 3 were read, so
        # the modules of a six-shard run's last two shards silently kept the default weight.
        with TemporaryDirectory() as tmp:
            six = run(Path(tmp), "100", shards=6)
            modules = {f"test_m{i}" for i in range(6)}
            self.assertEqual(json.loads(render_weights([six], modules, set(), 6))["seconds"],
                             {name: 1 for name in sorted(modules)})
            with self.assertRaisesRegex(ValueError, "expected the records of 4 shards"):
                render_weights([six], modules, set())
            for wrong in (5, 7, 0, ci_shards.MAX_SHARDS + 1):
                with self.subTest(shards=wrong), self.assertRaises(ValueError):
                    render_weights([six], modules, set(), wrong)

    def test_same_shard_reexport_key_is_never_weighted(self):
        # Contract: a defining module whose test class another listed module
        # re-exports ran twice under one key, so the timing is not attributable
        # even when both modules share a shard. Bug: such a doubled key passed
        # the one-observation, owner-shard check and was weighted.
        with TemporaryDirectory() as tmp:
            same_shard = run(Path(tmp), "100", {0: {"modules": ["test_m0", "test_m0_alias"],
                                                     "module_seconds": {"test_m0": 30.0}}})
            modules = {"test_m0", "test_m1"}
            self.assertEqual(json.loads(render_weights([same_shard], modules, set()))["seconds"],
                             {"test_m0": 30, "test_m1": 1})
            output = render_weights([same_shard], modules, {"test_m0"})
            self.assertEqual(json.loads(output)["seconds"], {"test_m1": 1})

    def test_reexported_keys_finds_modules_executed_by_another_module(self):
        # Contract: the ambiguous set comes from what unittest actually loads
        # for each module. Bug: judging by module name alone misses a class
        # imported into another module's namespace.
        class Own(unittest.TestCase):
            def test_one(self):
                pass

        Own.__module__ = "hass.tests.test_zz_owner"
        alias = types.ModuleType("hass.tests.test_zz_alias")
        alias.Own = Own  # a re-export: unittest loads Own again under the owner's key
        owner = types.ModuleType("hass.tests.test_zz_owner")
        owner.Own = Own
        with mock.patch.dict(sys.modules, {alias.__name__: alias, owner.__name__: owner}), \
                mock.patch.object(hass.tests, "test_zz_alias", alias, create=True), \
                mock.patch.object(hass.tests, "test_zz_owner", owner, create=True):
            self.assertEqual(reexported_keys(["test_zz_alias", "test_zz_owner"]), {"test_zz_owner"})
            self.assertEqual(reexported_keys(["test_zz_owner"]), set())

    def test_unloadable_module_fails_closed_and_writes_no_weights(self):
        # Contract: a module the refresh cannot load may hide re-exports, so
        # the tool stops instead of weighting owners it cannot vet. Bug: the
        # loader's failed-import placeholder was read as a normal test, the
        # hidden alias was never inspected, and a doubled timing was kept.
        with self.assertRaisesRegex(ValueError, "cannot load test_zz_missing"):
            reexported_keys(["test_zz_missing"])
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "weights.json"
            argv = ["refresh_ci_weights.py", tmp, "--output", str(output)]
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(ci_shards, "all_modules", return_value=["test_zz_missing"]), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                refresh_ci_weights.main()
            self.assertFalse(output.exists())

    def test_invalid_receipts_cannot_contribute_weights(self):
        # A cancelled shard, a failed shard, overlapping modules, or a bad
        # sample must not be treated as successful observations.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            partial = run(root, "100")
            (partial / "hass-record-2" / "2.json").rename(partial / "interrupted.json")
            valid = run(root, "101")
            for dirs in ([partial], [valid, valid]):
                with self.subTest(dirs=dirs), self.assertRaises((OSError, ValueError)):
                    render_weights(dirs, {"test_m0"}, set())
            for i, fields in enumerate((
                {"ok": False, "failures": 1}, {"tier": "affected"}, {"shard": "1"},
                {"modules": ["test_m1"]}, {"tests_run": 0},
                *({"module_seconds": {"test_m0": n}} for n in (float("nan"), -1, True)),
            ), 110):
                broken = run(root, str(i), {0: fields})
                with self.subTest(fields=fields), self.assertRaises(ValueError):
                    render_weights([valid, broken], {"test_m0"}, set())
