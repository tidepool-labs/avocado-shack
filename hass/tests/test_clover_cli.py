"""HASS-CLOVER-2: `hass/clover/cli.py check | sync | status` against recorded fixtures only. No network: every socket entry point is
patched, and the one test that uses the REAL transport proves it tried to connect to the allow-listed host and was stopped by the patch.
Only a FAKE token and the fake merchant FAKEMERCH0001 are used.
Believable bugs caught: a console reader pinning the writer; a failed pull or a missing read token leaving a deceptively fresh copy;
a copy error changing the sync result or replacing a usable copy; turning the console off keeping the old copy.
Run: python3 -B -m unittest hass.tests.test_clover_cli
"""
import contextlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import hass.clover
from hass import editor, voice
from hass.clover import cache, chat, cli, console_copy
from hass.clover import client as cl
from hass.clover.credential import Token
from hass.clover.transport import ReplayTransport
from hass.tests.test_clover_client import FAKE_TOKEN, FakeClock, NoNetwork, fixture

MID = "FAKEMERCH0001"
MID_B = "FAKEMERCH0002"


def ident(environment="production", merchant_id=MID):
    return cache.Identity(environment, merchant_id)


BASE = f"/v3/merchants/{MID}"
ITEMS = f"{BASE}/items?expand=itemStock,categories,tags&limit=1000&offset=0"
STOCKS = f"{BASE}/item_stocks?limit=1000&offset=0"
T0 = datetime(2026, 11, 10, 20, 0, tzinfo=timezone.utc)
FORBIDDEN = ("order", "payment", "customer", "employee", "refund", "credit", "cash", "shift", "device", "tender", "discount", "line_item")
ALLOWED_PATH = re.compile(rf"/v3/merchants/{MID}(?:/items(?:/[A-Za-z0-9]{{1,32}})?|/item_stocks(?:/[A-Za-z0-9]{{1,32}})?|/categories)?")


def good(mid=MID):
    base = f"/v3/merchants/{mid}"
    return {base: (200, {}, fixture("merchant.json")), f"{base}/items?limit=1": (200, {}, {"elements": [fixture("items.json")["elements"][0]]}),
            f"{base}/items?expand=itemStock,categories,tags&limit=1000&offset=0": (200, {}, fixture("items.json")),
            f"{base}/item_stocks?limit=1000&offset=0": (200, {}, fixture("item_stocks.json"))}


class CliCase(NoNetwork):
    def setUp(self):
        super().setUp()
        self.root = Path(tempfile.mkdtemp(prefix="clover-cli-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        os.chmod(self.root, 0o700)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.secret_dir = self.root / "clover"
        self.secret_dir.mkdir(mode=0o700)
        self.token_file = self.secret_dir / "production-read.token"
        self.put_token()
        self.clock, self.now = FakeClock(), T0
        self.write_host()

    def put_token(self, mode=0o600):
        fd = os.open(self.token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, (FAKE_TOKEN + "\n").encode())
        os.close(fd)
        os.chmod(self.token_file, mode)

    def block(self, **over):
        return {"environment": "production", "merchantId": MID, "tokenFile": str(self.token_file), "liveApproved": False, **over}

    def write_host(self, clover="default", **over):
        cfg = {"state": str(self.state), "secretFile": str(self.root / "envelope.key"), "listen": "127.0.0.1:8795", "allowedPeers": ["127.0.0.1"],
               "approvals": "hold", "runtimeCommit": "0" * 40, "interpreter": {"url": "http://127.0.0.1:11434", "model": "m"}, **over}
        if clover == "default":
            cfg["clover"] = self.block()
        elif clover is not None:
            cfg["clover"] = clover
        self.host = self.root / "host.json"
        fd = os.open(self.host, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, json.dumps(cfg).encode())
        os.close(fd)
        os.chmod(self.host, 0o600)

    def run_cli(self, *argv, transport=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv) + ["--host", str(self.host)], transport=transport, sleep=self.clock.sleep,
                            monotonic=self.clock.monotonic, clock=lambda: self.now)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1, "exactly one JSON line")
        self.assertEqual(err.getvalue(), "")
        return code, json.loads(lines[0]), out.getvalue()


class CheckTests(CliCase):
    def test_check_makes_exactly_two_reads_and_prints_redacted_facts(self):
        transport = ReplayTransport(good())
        code, doc, text = self.run_cli("check", transport=transport)
        self.assertEqual(code, 0)
        self.assertEqual(doc, {"result": "ok", "environment": "production", "merchantId": MID, "readOnly": True, "tokenFileOk": True,
                               "merchant": "2xx", "merchantMatches": True, "items": "2xx", "itemsOnPage": 1, "itemCount": None,
                               "elapsedMs": doc["elapsedMs"], "tokenAccepted": True})
        self.assertIsInstance(doc["elapsedMs"], int)
        self.assertEqual([r.url for r in transport.seen], [f"https://api.clover.com{BASE}", f"https://api.clover.com{BASE}/items?limit=1"])
        self.assertTrue(all(r.method == "GET" and r.body is None for r in transport.seen))
        self.assertEqual(transport.seen[0].headers["Authorization"], "Bearer " + FAKE_TOKEN)    # only the transport ever sees it
        for secret in (FAKE_TOKEN, "Bearer", "Authorization", "Sunshine", "1250", "12.50", "Fake Test Shop", str(self.token_file), "AS-PAN"):
            self.assertNotIn(secret, text)
        self.assertFalse(cache.path_for(self.state).exists())          # check writes nothing

    def test_a_reported_item_count_is_shown(self):
        recorded = {**good(), f"{BASE}/items?limit=1": (200, {}, {"elements": [{"id": "FAKEITEM00001"}], "count": 6})}
        self.assertEqual(self.run_cli("check", transport=ReplayTransport(recorded))[1]["itemCount"], 6)

    def test_refused_key_unreachable_and_a_merchant_read_without_permission(self):
        auth = {BASE: (401, {}, {"message": "x"}), f"{BASE}/items?limit=1": (401, {}, {"message": "x"})}
        code, doc, _ = self.run_cli("check", transport=ReplayTransport(auth))
        self.assertEqual((code, doc["result"], doc["merchant"], doc["items"], doc["tokenAccepted"]), (1, "failed", "4xx", "4xx", False))
        partial = {**good(), BASE: (403, {}, {"message": "x"})}
        code, doc, _ = self.run_cli("check", transport=ReplayTransport(partial))
        self.assertEqual((code, doc["result"], doc["merchant"], doc["merchantMatches"], doc["tokenAccepted"]), (0, "ok", "4xx", None, True))

        def down(request):
            raise OSError(f"connect failed with {request.headers['Authorization']}")
        code, doc, text = self.run_cli("check", transport=down)
        self.assertEqual((code, doc["merchant"], doc["items"], doc["tokenAccepted"]), (1, "unreachable", "unreachable", None))
        self.assertNotIn(FAKE_TOKEN, text)

    def test_token_file_problems_are_one_word_and_never_the_path(self):
        for mode, word in ((0o644, "mode"), (0o640, "mode")):
            self.put_token(mode)
            code, doc, text = self.run_cli("check", transport=ReplayTransport(good()))
            self.assertEqual((code, doc), (2, {"result": "token", "problem": word, "tokenFileOk": False}))
            self.assertNotIn(str(self.secret_dir), text)
        os.unlink(self.token_file)
        self.assertEqual(self.run_cli("check", transport=ReplayTransport(good()))[1]["problem"], "missing")

    def test_not_configured_and_a_bad_block(self):
        self.write_host(clover=None)
        self.assertEqual(self.run_cli("check")[:2], (2, {"result": "not-configured"}))
        self.write_host(clover=self.block(merchantId="../x", tokenFile="relative"))
        code, doc, text = self.run_cli("check")
        self.assertEqual((code, doc), (2, {"result": "config", "fields": ["clover.merchantId", "clover.tokenFile"]}))
        self.assertNotIn("relative", text)

    def test_the_real_transport_is_used_and_stopped_by_the_socket_patch(self):
        """No fixture: the default UrllibTransport tries api.clover.com:443 and the patched socket refuses; nothing leaves the box."""
        self.net[1].side_effect = OSError("blocked by the test")
        self.addCleanup(setattr, self, "net", [m for m in self.net if m is not self.net[1]])   # this one is meant to be called
        code, doc, text = self.run_cli("check")
        self.assertEqual((code, doc["merchant"], doc["items"]), (1, "unreachable", "unreachable"))
        hosts = {c.args[0] for c in self.net[1].call_args_list}
        self.assertEqual(hosts, {("api.clover.com", 443)})
        self.assertNotIn(FAKE_TOKEN, text)


class SyncTests(CliCase):
    def set_console(self, block):
        (self.state / "config.json").write_text(json.dumps({"settings": {"console": block}}))

    def test_console_copy_replaces_a_locked_inode_and_removes_it_when_off(self):
        path = cache.console_path(self.state)
        self.run_cli("sync", transport=ReplayTransport(good()))
        self.assertFalse(path.parent.exists())
        self.set_console({"on": True})
        self.assertEqual(self.run_cli("sync", transport=ReplayTransport(good()))[0], 0)
        folder_inode, old_inode = path.parent.stat().st_ino, path.stat().st_ino
        self.assertNotEqual(path.stat().st_ino, cache.path_for(self.state).stat().st_ino)
        self.assertEqual((stat.S_IMODE(path.parent.stat().st_mode), stat.S_IMODE(path.stat().st_mode)), (0o700, 0o600))
        with contextlib.closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as old:
            old.execute("BEGIN")
            query = "SELECT value FROM meta WHERE key='asOf'"
            self.assertEqual(old.execute(query).fetchone(), (cache._iso(T0),))
            with contextlib.closing(sqlite3.connect(path, timeout=0)) as would_block:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    would_block.execute("BEGIN EXCLUSIVE")
            self.now += timedelta(hours=1)
            with editor._writer_lock(self.state) as held:
                self.assertTrue(held)
                code, out, _ = self.run_cli("sync", transport=ReplayTransport(good()))
            self.assertEqual((code, out["result"], out.get("copy")), (0, "ok", None))
            self.assertNotEqual(path.stat().st_ino, old_inode)
            self.assertEqual(old.execute(query).fetchone(), (cache._iso(T0),))
            pull = cache.read_console(self.state, ident(), history=True)
            assert pull is not None
            snapshot, reachable, facts, history = pull
            assert snapshot is not None
            self.assertEqual((snapshot.fetched_at, reachable, facts["itemCount"]), (self.now, True, len(snapshot.items)))
            self.assertEqual([taken for taken, _ in history], [T0, self.now])
        self.set_console({"on": 1})   # truthy is not on
        self.assertEqual(self.run_cli("sync", transport=ReplayTransport(good()))[0], 0)
        self.assertFalse(path.exists())
        self.assertTrue(cache.path_for(self.state).exists())
        self.set_console({"on": True})
        self.assertEqual(self.run_cli("sync", transport=ReplayTransport(good()))[0], 0)
        self.assertEqual(path.parent.stat().st_ino, folder_inode)
        self.assertTrue(path.exists())

    def test_no_copy_is_left_when_the_console_is_switched_off_during_a_sync(self):
        """An older sync saw "on". Then somebody switches off and a second sync runs from its start to its end, at each place where the first one can be: before there is a
        folder, before the lock, and while it holds the lock and copies."""
        path = cache.console_path(self.state)
        for owner, name in ((console_copy, "prepare"), (console_copy.fcntl, "flock"), (console_copy, "_publish")):
            with self.subTest(name):
                self.set_console({"on": True})
                if name != "prepare":   # else there is no folder yet
                    self.assertEqual(self.run_cli("sync", transport=ReplayTransport(good()))[0], 0)
                    self.assertTrue(path.exists())
                real, seen = getattr(owner, name), []

                def first(*args):
                    if not seen:
                        seen.append(None)
                        self.set_console({"on": False})
                        seen[0] = self.run_cli("sync", transport=ReplayTransport(good()))[:2]
                    return real(*args)
                with mock.patch.object(owner, name, side_effect=first):
                    code, out, _ = self.run_cli("sync", transport=ReplayTransport(good()))
                self.assertEqual((code, out["result"], out.get("copy")), (0, "ok", None))
                self.assertEqual((seen[0][0], seen[0][1].get("copy")), (0, "failed" if name == "_publish" else None))   # it can't get the lock then, and says so
                self.assertFalse(path.exists())
                self.assertEqual(list(path.parent.iterdir()), [])

    def test_a_switch_off_at_the_very_end_of_a_copy_leaves_none(self):
        """The first sync has its copy and is about to let the lock go. Somebody switches off, and a second sync can't get the lock."""
        path = cache.console_path(self.state)
        self.set_console({"on": True})
        self.assertEqual(self.run_cli("sync", transport=ReplayTransport(good()))[0], 0)
        for name in (".cache-left", ".cache-left-journal"):   # a copy that was killed
            (path.parent / name).write_bytes(b"x")
        close, second = os.close, []

        def last(fd):
            if not second and os.path.sameopenfile(fd, held[0]) and path.stat().st_ino != before:
                second.append(None)
                self.set_console({"on": False})
                second[0] = self.run_cli("sync", transport=ReplayTransport(good()))[1].get("copy")
            close(fd)
        before = path.stat().st_ino
        held = [os.open(path.parent, os.O_RDONLY)]
        self.addCleanup(close, held[0])
        with mock.patch.object(console_copy.os, "close", side_effect=last):
            code, out, _ = self.run_cli("sync", transport=ReplayTransport(good()))
        self.assertEqual((code, out.get("copy"), second), (0, None, ["failed"]))
        self.assertEqual(list(path.parent.iterdir()), [])

    def test_a_sync_that_saw_off_never_takes_a_newer_copy_away(self):
        """The console is off and an old copy is there. At each look of the first sync at the switch somebody switches on, right after it, and a second sync runs from start to end."""
        path, real, at = cache.console_path(self.state), console_copy.enabled, 0
        looks = at + 1
        while at < looks:
            self.set_console({"on": True})
            self.run_cli("sync", transport=ReplayTransport(good()))
            self.set_console({"on": False})
            seen, second = [], []

            def look(state):
                on = real(state)
                if not second:
                    seen.append(on)
                    if len(seen) == at + 1:
                        second.append(None)
                        self.set_console({"on": True})
                        second[0] = self.run_cli("sync", transport=ReplayTransport(good()))[1].get("copy")
                return on
            with self.subTest(at=at), mock.patch.object(console_copy, "enabled", side_effect=look):
                self.run_cli("sync", transport=ReplayTransport(good()))
                if second:   # it got the lock and its copy is there, or it said that it didn't
                    self.assertEqual((second[0], path.exists()) in ((None, True), ("failed", True), ("failed", False)), True, second)
                    looks = at + 2
            at += 1
        self.assertGreater(at, 3)

    def test_console_reads_meta_items_and_history_in_one_transaction(self):
        self.set_console({"on": True})
        self.run_cli("sync", transport=ReplayTransport(good()))
        read_items = cache._snapshot

        def replace_while_reading(db, meta):
            self.assertTrue(db.in_transaction)
            cache.write_items(self.state, [], T0 + timedelta(hours=1), ident())
            console_copy.refresh(self.state, wrote=True)
            return read_items(db, meta)

        with mock.patch.object(cache, "_snapshot", side_effect=replace_while_reading):
            pull = cache.read_console(self.state, ident(), history=True)
        assert pull is not None and pull[0] is not None
        self.assertEqual((pull[0].fetched_at, len(pull[0].items), pull[2]["itemCount"], [taken for taken, _ in pull[3]]), (T0, 6, 6, [T0]))

    def test_console_copy_keeps_good_age_and_records_both_kinds_of_failure(self):
        self.set_console({"on": True})
        self.run_cli("sync", transport=ReplayTransport(good()))
        self.now += timedelta(minutes=30)
        down = ReplayTransport({ITEMS: (503, {}, {})})
        self.assertEqual(self.run_cli("sync", transport=down)[:2], (1, {"result": "unreachable", "status": "5xx", "failures": 1}))
        for word in ("unreachable", "token"):
            if word == "token":
                self.now += timedelta(hours=1)
                self.token_file.unlink()
                code, out, _ = self.run_cli("sync", transport=down)
                self.assertEqual((code, out["result"], out["failures"]), (2, "token", 2))
            pull = cache.read_console(self.state, ident())
            assert pull is not None
            snapshot, reachable, facts, _ = pull
            assert snapshot is not None
            self.assertEqual((snapshot.fetched_at, len(snapshot.items), reachable), (T0, 6, False))
            self.assertEqual((facts["lastAttempt"], facts["lastResult"]), (cache._iso(self.now), word))
        self.set_console(None)
        self.assertEqual(self.run_cli("sync", transport=down)[1]["result"], "skipped")
        self.assertFalse(cache.console_path(self.state).exists())

    def test_copy_publish_error_keeps_the_old_copy_and_live_sync_result(self):
        self.set_console({"on": True})
        path = cache.console_path(self.state)
        self.assertEqual(self.run_cli("sync", transport=ReplayTransport(good()))[0], 0)
        old = path.read_bytes()
        self.now += timedelta(hours=1)
        with mock.patch.object(console_copy.os, "replace", side_effect=PermissionError("private canary")) as replace:
            code, out, text = self.run_cli("sync", transport=ReplayTransport(good()))
        replace.assert_called_once()
        self.assertEqual(replace.call_args.args[1], path)
        self.assertEqual((code, out.pop("copy")), (0, "failed"))
        self.assertNotIn("private canary", text)
        self.assertEqual(path.read_bytes(), old)
        self.assertEqual(list(path.parent.iterdir()), [path])
        live = cache.facts(self.state, ident())
        assert live is not None
        self.assertEqual(live["asOf"], cache._iso(self.now))
        self.set_console({"on": False})
        self.assertEqual(self.run_cli("sync", transport=ReplayTransport(good()))[:2], (code, out))

    def test_a_copy_module_that_cannot_be_loaded_does_not_stop_the_sync(self):
        self.set_console({"on": True})
        with mock.patch.dict(sys.modules, {"hass.clover.console_copy": None}), mock.patch.object(hass.clover, "console_copy"):
            del hass.clover.console_copy   # so the import is asked again, and refused
            code, out, _ = self.run_cli("sync", transport=ReplayTransport(good()))
        self.assertEqual((code, out["result"], out["copy"]), (0, "ok", "failed"))

    def test_copy_does_not_retry_a_busy_live_source(self):
        self.set_console({"on": True})
        self.run_cli("sync", transport=ReplayTransport(good()))
        path = cache.console_path(self.state)
        old_inode = path.stat().st_ino
        with contextlib.closing(sqlite3.connect(cache.path_for(self.state))) as live:
            live.execute("BEGIN EXCLUSIVE")
            with self.assertRaisesRegex(sqlite3.OperationalError, "busy"):
                console_copy.refresh(self.state, wrote=True)
        self.assertEqual(path.stat().st_ino, old_inode)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def rows(self):
        db = sqlite3.connect(cache.path_for(self.state))
        self.addCleanup(db.close)
        return {r[0]: r for r in db.execute("SELECT id, name, sku, code, price_cents, category_ids, hidden, stock FROM items")}

    def test_an_answer_without_the_whole_category_list_is_counted(self):
        """Clover may leave the list out for an item that has none, or send it in part. An empty list is an answer; the rest is not."""
        whole = {"elements": [{"id": "FAKECAT000001", "name": "Pantry"}]}
        for block, unknown in ((whole, 0), ({"elements": []}, 0), (None, 1), ({}, 1), ({"elements": [{"id": "FAKECAT000001"}]}, 1)):
            with self.subTest(block=block):
                answers = good()
                item = {k: v for k, v in answers[ITEMS][2]["elements"][0].items() if k != "categories"}
                answers[ITEMS] = (200, {}, {"elements": [item if block is None else {**item, "categories": block}]})
                self.assertEqual(self.run_cli("sync", transport=ReplayTransport(answers))[1]["categoriesUnknown"], unknown)

    def test_an_item_sent_twice_counts_once_as_the_copy_that_is_kept(self):
        whole, none = {"categories": {"elements": []}}, {}
        for first, second, unknown in ((none, none, 1), (whole, whole, 0), (none, whole, 0), (whole, none, 1)):
            for older_first in (True, False):   # the newer copy is kept, wherever it is on the list
                with self.subTest(first=first, second=second, older_first=older_first):
                    answers = good()
                    item = {k: v for k, v in answers[ITEMS][2]["elements"][0].items() if k != "categories"}
                    copies = [{**item, **first, "modifiedTime": 5}, {**item, **second, "modifiedTime": 6}]
                    answers[ITEMS] = (200, {}, {"elements": copies if older_first else copies[::-1]})
                    got = self.run_cli("sync", transport=ReplayTransport(answers))[1]
                    self.assertEqual((got["items"], got["skipped"], got["categoriesUnknown"]), (1, 1, unknown))
        answers[ITEMS] = (200, {}, {"elements": [{**item, "modifiedTime": 5}, {**item, **whole, "modifiedTime": 5}]})   # a tie: the first listed
        self.assertEqual(self.run_cli("sync", transport=ReplayTransport(answers))[1]["categoriesUnknown"], 1)

    def test_coverage_only_counts_the_retained_copy_and_emits_no_values(self):
        for reverse in (False, True):
            answers = good()
            base = answers[ITEMS][2]["elements"][0]
            first = {**base, "modifiedTime": 1, "cost": 918273, "expiryDate": "2027-04-01"}
            newer = {**base, "modifiedTime": 2, "cost": 0, "expiryDate": "broken"}
            others = [{**base, "id": "FAKEITEM00002", "cost": 876543, "bestBy": "2027-01-04"},
                      {**base, "id": "FAKEITEM00003", "cost": True, "expirationDate": "2027-02-29"},
                      {**base, "id": "FAKEITEM00004", "cost": -1},
                      {**base, "id": "FAKEITEM00005", "cost": None},
                      {"cost": 123, "expires": "2026-12-29"}]
            rows = [first, newer, *others]
            answers[ITEMS] = (200, {}, {"elements": rows[::-1] if reverse else rows})
            stocks = [{"item": {"id": "FAKEITEM00004"}, "modifiedTime": 1, "expires": "2027-01-08"},
                      {"item": {"id": "FAKEITEM00004"}, "modifiedTime": 2},
                      {"item": {"id": "FAKEITEM00005"}, "bestBefore": 1798761600000}]
            answers[STOCKS] = (200, {}, {"elements": stocks[::-1] if reverse else stocks})
            transport = ReplayTransport(answers)
            code, doc, text = self.run_cli("sync", transport=transport)
            self.assertEqual((code, len(transport.seen)), (0, 2))
            self.assertEqual([doc[k] for k in ("examined", "costReported", "withCost", "expiryField", "withExpiry", "skipped")],
                             [5, 2, 1, 4, 2, 2])
            cache_bytes = cache.path_for(self.state).read_bytes()
            for marker in ("918273", "876543", "2027-01-04", "1798761600000", "2027-04-01", "broken"):
                self.assertNotIn(marker, text)
                self.assertNotIn(marker.encode(), cache_bytes)

    def test_no_items_and_failed_read_are_different(self):
        empty = {k: (200, {}, {"elements": []}) for k in (ITEMS, STOCKS)}
        code, doc, _ = self.run_cli("sync", transport=ReplayTransport(empty))
        self.assertEqual((code, doc["examined"], doc["withCost"], doc["withExpiry"]), (0, 0, 0, 0))
        self.now = T0 + timedelta(minutes=15)
        failed = good()
        failed[STOCKS] = (503, {}, {})
        code, doc, _ = self.run_cli("sync", transport=ReplayTransport(failed))
        self.assertEqual(code, 1)
        self.assertTrue({"examined", "costReported", "withCost", "expiryField", "withExpiry"}.isdisjoint(doc))

    def test_equal_versions_keep_the_first_and_never_parse_free_text(self):
        answers = good()
        item = {**answers[ITEMS][2]["elements"][0], "modifiedTime": 2}
        some = {**item, "cost": 187643, "itemStock": {"expirationTime": "2027-01-07T15:00:00Z"}}
        unknown = {**item, "cost": "187643", "note": "expires 2027-01-01", "itemStock": {}}
        answers[STOCKS] = (200, {}, {"elements": []})
        for ordered, want in (([some, unknown], 1), ([unknown, some], 0)):
            answers[ITEMS] = (200, {}, {"elements": ordered})
            code, doc, text = self.run_cli("sync", transport=ReplayTransport(answers))
            self.assertEqual((code, doc["examined"], doc["withCost"], doc["withExpiry"]), (0, 1, want, want))
            self.assertNotIn("187643", text)
            self.assertNotIn("2027-01", text)

    def test_sync_fills_the_private_cache_from_items_and_item_stocks(self):
        transport = ReplayTransport(good())
        code, doc, text = self.run_cli("sync", transport=transport)
        self.assertEqual(code, 0)
        self.assertEqual({k: doc[k] for k in ("result", "items", "counted", "skipped", "categoriesUnknown", "asOf")},
                         {"result": "ok", "items": 6, "counted": 5, "skipped": 0, "categoriesUnknown": 2, "asOf": "2026-11-10T20:00:00+00:00"})
        self.assertEqual([r.url.split("?")[0] for r in transport.seen], [f"https://api.clover.com{BASE}/items", f"https://api.clover.com{BASE}/item_stocks"])
        rows = self.rows()
        self.assertEqual(rows["FAKEITEM00001"], ("FAKEITEM00001", "Sunshine olive oil", "AS-PAN-SUNSHINE-OLIVE-OIL-01", "0123456789012", 1250,
                                                 '["FAKECAT000001"]', 0, "11"))          # 11 from item_stocks, not the expanded 12
        self.assertEqual(rows["FAKEITEM00003"][7], "0")
        self.assertEqual(rows["FAKEITEM00004"][6], 1)
        self.assertIsNone(rows["FAKEITEM00006"][7])                                       # not counted by the merchant
        self.assertIsNone(rows["FAKEITEM00006"][4])                                       # variable price
        folder, path = cache.path_for(self.state).parent, cache.path_for(self.state)
        self.assertEqual((stat.S_IMODE(os.stat(folder).st_mode), stat.S_IMODE(os.stat(path).st_mode)), (0o700, 0o600))
        blob = path.read_bytes()
        for secret in (FAKE_TOKEN.encode(), b"Bearer", b"cost", b"defaultTaxRates"):
            self.assertNotIn(secret, blob)
        for leak in ("Sunshine", "1250", FAKE_TOKEN):
            self.assertNotIn(leak, text)
        self.assertEqual(self.run_cli("status")[1], {"result": "ok", "asOf": "2026-11-10T20:00:00+00:00", "lastAttempt": "2026-11-10T20:00:00+00:00",
                                                     "lastResult": "ok", "failures": 0, "nextAttempt": None, "itemCount": 6,
                                                     "environment": "production", "merchantId": MID})

    def test_a_failing_till_keeps_the_old_items_records_the_failure_and_backs_off(self):
        self.run_cli("sync", transport=ReplayTransport(good()))
        self.now = T0 + timedelta(minutes=15)
        down = ReplayTransport({ITEMS: (503, {}, {}), STOCKS: (503, {}, {})})
        code, doc, _ = self.run_cli("sync", transport=down)
        self.assertEqual((code, doc), (1, {"result": "unreachable", "status": "5xx", "failures": 1}))
        self.assertEqual(len(down.seen), 4)                                 # the first try plus three retries, then gives up
        self.assertEqual(len(self.rows()), 6)                               # the last good pull is kept
        facts = cache.facts(self.state, ident())
        self.assertEqual((facts["asOf"], facts["lastResult"], facts["nextAttempt"]), ("2026-11-10T20:00:00+00:00", "unreachable", "2026-11-10T20:30:00+00:00"))
        self.now = T0 + timedelta(minutes=20)
        self.assertEqual(self.run_cli("sync", transport=down)[:2], (0, {"result": "skipped", "reason": "backoff",
                                                                        "nextAttempt": "2026-11-10T20:30:00+00:00", "failures": 1}))
        self.assertEqual(len(down.seen), 4)                                 # skipped: nothing asked
        code, doc, _ = self.run_cli("sync", "--force", transport=down)
        self.assertEqual((code, doc["failures"]), (1, 2))
        self.assertEqual(cache.facts(self.state, ident())["nextAttempt"], "2026-11-10T20:50:00+00:00")   # 30 minutes after the second failure
        self.now = T0 + timedelta(hours=1)
        self.assertEqual(self.run_cli("sync", transport=ReplayTransport(good()))[1]["result"], "ok")
        self.assertEqual(cache.facts(self.state, ident())["failures"], 0)

    def test_rate_limit_refused_key_and_token_problems_are_recorded_as_fixed_words(self):
        limited = ReplayTransport({ITEMS: (429, {"Retry-After": "30"}, {})})
        code, doc, _ = self.run_cli("sync", transport=limited)
        self.assertEqual((code, doc["result"], doc["status"]), (1, "rate-limited", "4xx"))
        self.now += timedelta(hours=5)
        code, doc, _ = self.run_cli("sync", transport=ReplayTransport({ITEMS: (401, {}, {})}))
        self.assertEqual((code, doc["result"]), (1, "refused-key"))
        self.now += timedelta(hours=5)
        self.put_token(0o644)
        code, doc, _ = self.run_cli("sync", transport=ReplayTransport(good()))
        self.assertEqual((code, doc), (2, {"result": "token", "problem": "mode", "tokenFileOk": False, "failures": 3}))
        self.assertEqual(cache.facts(self.state, ident())["lastResult"], "token")

    def test_the_cache_never_lands_in_the_repository_or_an_unsafe_folder(self):
        self.write_host(state=str(cli.REPO_ROOT / "hass"))
        self.assertEqual(self.run_cli("sync", transport=ReplayTransport(good()))[:2], (2, {"result": "state", "problem": "unsafe"})
                         if os.stat(cli.REPO_ROOT / "hass").st_mode & 0o077 else (2, {"result": "state", "problem": "inside-repo"}))
        self.write_host()
        os.chmod(self.state, 0o750)
        self.assertEqual(self.run_cli("sync", transport=ReplayTransport(good()))[:2], (2, {"result": "state", "problem": "unsafe"}))
        os.chmod(self.state, 0o700)
        (self.state / "clover").mkdir(mode=0o755)
        os.chmod(self.state / "clover", 0o755)
        self.assertEqual(self.run_cli("sync", transport=ReplayTransport(good()))[:2], (2, {"result": "cache", "problem": "unsafe"}))

    def test_status_with_no_cache(self):
        self.assertEqual(self.run_cli("status")[:2], (0, {"result": "no-cache"}))


class IdentitySwitchTests(CliCase):
    """RETURN t_54d7c993: the cache must say which till it holds. After host.json moves to another merchant or environment (same state
    folder), the old till's counts are never reported as the new one's, and the old till's backoff never delays the new one's first pull."""

    def answer(self, block):
        return voice.plain(chat.TillDesk(str(self.state), block).answer(("how_many", "hass avocado"), self.now))

    def strip_identity(self):
        db = sqlite3.connect(cache.path_for(self.state))
        with db:
            db.execute("DELETE FROM meta WHERE key IN ('environment', 'merchantId', 'schema')")
        db.close()

    def test_merchant_a_to_b_never_reports_a_as_b(self):
        self.assertEqual(self.run_cli("sync", transport=ReplayTransport(good()))[1]["result"], "ok")
        self.write_host(clover=self.block(merchantId=MID_B))
        self.assertEqual(self.answer(self.block(merchantId=MID_B)), chat.NEVER_READ)       # before B has ever synced
        self.assertEqual(self.run_cli("status")[:2], (0, {"result": "identity", "environment": "production", "merchantId": MID_B,
                                                          "cacheEnvironment": "production", "cacheMerchantId": MID}))
        transport = ReplayTransport(good(MID_B))
        code, doc, _ = self.run_cli("sync", transport=transport)
        self.assertEqual((code, doc["result"], doc["items"]), (0, "ok", 6))
        self.assertTrue(all(f"/merchants/{MID_B}/" in r.url for r in transport.seen))
        code, doc, _ = self.run_cli("status")
        self.assertEqual((code, doc["result"], doc["environment"], doc["merchantId"]), (0, "ok", "production", MID_B))
        self.assertEqual(self.answer(self.block(merchantId=MID_B)), "Hass avocado: 40 in the till.")
        self.assertEqual(self.answer(self.block()), chat.NEVER_READ)                       # and A's desk no longer reads B's rows

    def test_sandbox_to_production_never_reports_sandbox_counts(self):
        self.write_host(clover=self.block(environment="sandbox"))
        transport = ReplayTransport(good())
        self.assertEqual(self.run_cli("sync", transport=transport)[1]["result"], "ok")
        self.assertTrue(transport.seen[0].url.startswith("https://apisandbox.dev.clover.com/"))
        self.write_host()
        self.assertEqual(self.answer(self.block()), chat.NEVER_READ)
        self.assertEqual(self.run_cli("status")[1], {"result": "identity", "environment": "production", "merchantId": MID,
                                                     "cacheEnvironment": "sandbox", "cacheMerchantId": MID})
        self.assertEqual(self.answer(self.block(environment="sandbox")), "Hass avocado: 40 in the till.")
        self.assertEqual(self.run_cli("sync", transport=ReplayTransport(good()))[1]["result"], "ok")
        self.assertEqual(self.answer(self.block()), "Hass avocado: 40 in the till.")
        self.assertEqual(self.answer(self.block(environment="sandbox")), chat.NEVER_READ)

    def test_another_tills_backoff_is_not_inherited(self):
        down = ReplayTransport({ITEMS: (503, {}, {}), STOCKS: (503, {}, {})})
        self.assertEqual(self.run_cli("sync", transport=down)[:2], (1, {"result": "unreachable", "status": "5xx", "failures": 1}))
        self.now = T0 + timedelta(minutes=5)                                 # A's backoff runs to 20:15
        self.assertEqual(self.run_cli("sync", transport=down)[1]["result"], "skipped")
        self.write_host(clover=self.block(merchantId=MID_B))
        b_down = ReplayTransport({f"/v3/merchants/{MID_B}/items?expand=itemStock,categories,tags&limit=1000&offset=0": (503, {}, {})})
        code, doc, _ = self.run_cli("sync", transport=b_down)
        self.assertEqual((code, doc), (1, {"result": "unreachable", "status": "5xx", "failures": 1}))   # asked, and B's first failure
        self.assertEqual(len(b_down.seen), 4)
        self.write_host()                                                    # back to A: B's backoff is not A's either
        transport = ReplayTransport(good())
        self.assertEqual(self.run_cli("sync", transport=transport)[1]["result"], "ok")
        self.assertEqual(len(transport.seen), 2)

    def test_a_legacy_cache_without_identity_is_refused_then_replaced(self):
        self.assertEqual(self.run_cli("sync", transport=ReplayTransport(good()))[1]["result"], "ok")
        self.now = T0 + timedelta(minutes=15)
        self.run_cli("sync", transport=ReplayTransport({ITEMS: (503, {}, {})}))   # a backoff to 20:30 in the same old cache
        self.strip_identity()
        self.assertEqual(self.answer(self.block()), chat.NEVER_READ)
        self.assertEqual(self.run_cli("status")[1], {"result": "identity", "environment": "production", "merchantId": MID,
                                                     "cacheEnvironment": None, "cacheMerchantId": None})
        self.now = T0 + timedelta(minutes=20)
        transport = ReplayTransport(good())
        self.assertEqual(self.run_cli("sync", transport=transport)[1]["result"], "ok")     # the unidentified backoff is not obeyed
        self.assertEqual(len(transport.seen), 2)
        self.assertEqual(self.run_cli("status")[1]["result"], "ok")
        self.assertEqual(self.answer(self.block()), "Hass avocado: 40 in the till.")


class AllowListTests(CliCase):
    """The hard rule: only the merchant's basic record, items, item stocks, categories and item labels can ever be asked for."""

    def test_the_allow_list_is_exactly_the_five_read_families(self):
        self.assertEqual(cl.READ_PATH_TEXT, ("", "/items", rf"/items/{cl.ID}", "/item_stocks", rf"/item_stocks/{cl.ID}", "/categories", "/tags", "/modifier_groups"))
        self.assertEqual(cl.READ_METHODS, frozenset({"GET"}))
        for pattern in cl.READ_PATH_TEXT:
            for word in FORBIDDEN:
                self.assertNotIn(word, pattern)
        client = cl.CloverClient(MID, Token(FAKE_TOKEN), ReplayTransport({}), "production")
        for path in ("/orders", "/orders/A1", "/payments", "/customers", "/customers/A1", "/employees", "/employees/A1/shifts", "/refunds",
                     "/credits", "/cash_events", "/devices", "/tenders", "/discounts", "/line_items", "/opportunities", "/tags/A1", "/tags/A1/items", "/properties",
                     "/address", "/items/A1/orders", "/item_stocks/A1/history", "/categories/A1/items", "/v3/merchants/OTHER0001/items"):
            with self.subTest(path=path), self.assertRaises(cl.CloverRefused):
                client.build("GET", path, {})
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            with self.assertRaises(cl.CloverRefused):
                client.build(method, "/items", {})

    def test_check_and_sync_never_call_a_forbidden_path(self):
        seen = []

        def recording(request):
            seen.append(request)
            return ReplayTransport(good())(request)
        self.run_cli("check", transport=recording)
        self.run_cli("sync", "--force", transport=recording)
        self.assertEqual(len(seen), 4)
        for request in seen:
            path = request.url.split("?")[0].removeprefix("https://api.clover.com")
            self.assertRegex(path, ALLOWED_PATH)
            self.assertEqual((request.method, request.body), ("GET", None))
            for word in FORBIDDEN:
                self.assertNotIn(word, request.url.lower())

    def test_a_client_asked_for_a_forbidden_path_sends_nothing(self):
        seen = []
        client = cl.CloverClient(MID, Token(FAKE_TOKEN), seen.append, "production", min_interval=0)
        with self.assertRaises(cl.CloverRefused):
            client._get("/orders", {})
        self.assertEqual(seen, [])


class LeakTests(CliCase):
    """The fake token never appears in any log record, error, repr or output, on every path, including a transport whose error names it."""

    def test_the_token_never_appears_anywhere(self):
        records = []
        handler = logging.Handler(logging.DEBUG)
        handler.emit = lambda r: records.append(r.getMessage() + repr(r.args) + str(r.exc_info))
        root = logging.getLogger()
        old = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.removeHandler, handler)
        self.addCleanup(root.setLevel, old)

        def hostile(request):
            raise RuntimeError(f"failed: Authorization: {request.headers['Authorization']} url={request.url}")
        texts = []
        for argv, transport in ((("check",), ReplayTransport(good())), (("sync",), ReplayTransport(good())), (("check",), hostile),
                                (("sync", "--force"), hostile), (("check",), ReplayTransport({BASE: (401, {}, {}), f"{BASE}/items?limit=1": (401, {}, {})})),
                                (("sync", "--force"), ReplayTransport({ITEMS: (500, {}, {"message": FAKE_TOKEN})})), (("status",), None)):
            texts.append(self.run_cli(*argv, transport=transport)[2])
        token = cli._token(cli.from_settings(self.block()))
        client = cli._client(cli.from_settings(self.block()), token, hostile, self.clock.sleep, self.clock.monotonic)
        texts += [repr(token), str(token), f"{token}", repr(client), repr(client.build("GET", "/items", {})),
                  repr(cli.from_settings(self.block()))]
        try:
            client.list_items()
        except cl.CloverError as exc:
            texts += [str(exc), repr(exc), repr(exc.args)]
        blob = "\n".join(texts + records) + cache.path_for(self.state).read_bytes().decode("latin-1")
        self.assertGreater(len(records), 0)
        self.assertNotIn(FAKE_TOKEN, blob)
        self.assertNotIn("Bearer FAKE", blob)


PROBE_ID, PROBE_SKU = "FAKEITEM00009", "AS-TESTITEM-01"
PROBE_PATH = f"{BASE}/items/{PROBE_ID}?expand=itemStock,categories,tags"


def probe(hidden=True, quantity: "float | None" = 7.0, sku=PROBE_SKU, item_id=PROBE_ID):
    return {"id": item_id, "name": "TESTITEM", "sku": sku, "price": 123, "priceType": "FIXED", "hidden": hidden, "modifiedTime": 1794250000000,
            "itemStock": {"item": {"id": item_id}, "quantity": quantity, "modifiedTime": 1794250100000} if quantity is not None else None}


class ItemReadTests(CliCase):
    """`item`: the attended session's after-write proof is ONE fresh GET of exactly one item - never the cache or the sync unit."""

    def read(self, answer, *extra):
        transport = ReplayTransport({PROBE_PATH: answer})
        code, doc, text = self.run_cli("item", "--id", PROBE_ID, "--sku", PROBE_SKU, *extra, transport=transport)
        return code, doc, text, transport

    def test_pass_needs_the_same_id_sku_hidden_and_count_in_one_fresh_read(self):
        code, doc, text, transport = self.read((200, {}, probe()), "--hidden", "yes", "--count", "7")
        self.assertEqual(code, 0)
        self.assertEqual(doc, {"result": "pass", "readOnly": True, "environment": "production", "merchantId": MID, "read": "2xx",
                               "readAt": cache._iso(T0), "idMatches": True, "skuMatches": True, "hidden": True, "hiddenMatches": True,
                               "countMatches": True})
        self.assertEqual([(r.method, r.body) for r in transport.seen], [("GET", None)])      # exactly one read, nothing sent
        self.assertFalse(cache.path_for(self.state).exists())                                # the cache is neither read nor written
        for private in ("TESTITEM", PROBE_SKU, "123", "1.23", FAKE_TOKEN, str(self.token_file)):
            self.assertNotIn(private, text)

    def test_a_showing_probe_a_wrong_count_or_a_moved_sku_is_not_a_pass(self):
        cases = (((200, {}, probe(hidden=False)), "hiddenMatches"), ((200, {}, probe(quantity=6.0)), "countMatches"),
                 ((200, {}, probe(quantity=None)), "countMatches"), ((200, {}, probe(sku="AS-OTHER-01")), "skuMatches"),
                 ((200, {}, probe(item_id="FAKEITEM00008")), "idMatches"))
        for answer, failed in cases:
            with self.subTest(failed=failed):
                code, doc, _, _ = self.read(answer, "--hidden", "yes", "--count", "7")
                self.assertEqual((code, doc["result"], doc[failed]), (1, "differs", False))

    def test_the_real_items_readback_checks_showing_and_its_count(self):
        code, doc, _, _ = self.read((200, {}, probe(hidden=False, quantity=4)), "--hidden", "no", "--count", "4")
        self.assertEqual((code, doc["result"], doc["hidden"]), (0, "pass", False))
        code, doc, _, _ = self.read((200, {}, probe(hidden=False, quantity=4)))          # id + SKU only
        self.assertEqual((code, doc["result"]), (0, "pass"))
        self.assertNotIn("countMatches", doc)

    def test_no_answer_is_never_a_pass(self):
        for answer, word in (((404, {}, {"message": "x"}), "not-found"), ((401, {}, {"message": "x"}), "refused-key"),
                             ((503, {}, {"message": "x"}), "unreachable"), ((200, {}, {"id": PROBE_ID}), "unreadable")):
            with self.subTest(word=word):
                code, doc, _, _ = self.read(answer, "--hidden", "yes")
                self.assertEqual((code, doc["result"], doc["read"]), (1, "failed", word))
                self.assertNotIn("readAt", doc)

    def test_bad_arguments_are_refused_before_any_token_or_network(self):
        for argv, word in ((("--id", "../x", "--sku", PROBE_SKU), "bad-id-or-sku"), (("--id", PROBE_ID, "--sku", "a b"), "bad-id-or-sku"),
                           (("--id", PROBE_ID, "--sku", PROBE_SKU, "--count", "seven"), "bad-count"), ((), "code-or-id-and-sku"),
                           (("--id", PROBE_ID), "code-or-id-and-sku"), (("--code", "ABC123", "--id", PROBE_ID), "code-or-id-and-sku"),
                           (("--code", "../x"), "bad-code"), (("--code", "ABC123"), "no-journal")):
            with self.subTest(argv=argv):
                transport = ReplayTransport({})
                code, doc, _ = self.run_cli("item", *argv, transport=transport)
                self.assertEqual((code, doc), (2, {"result": "item", "problem": word}))
                self.assertEqual(transport.seen, [])
        self.assertFalse((self.state / "clover" / "journal.sqlite3").exists())    # a missing journal is never created

    def journal(self, *rows):
        from hass.clover.config import from_settings
        from hass.clover.journal import Journal
        with Journal(self.state, from_settings(self.block())).locked() as db:
            for code, status, result in rows:
                db.execute("INSERT INTO changes(code, draft, status, day, result) VALUES (?,?,?,?,?)",
                           (code, "{}", status, "2026-11-29", json.dumps(result)))

    def test_code_reads_exactly_the_item_this_sessions_create_made(self):
        create = {"kind": "create_item", "item_id": None, "after": {"name": "TESTITEM", "sku": PROBE_SKU}, "result_item_id": PROBE_ID}
        self.journal(("CODE0", "applied", create), ("LOST01", "uncertain", None),
                     ("COUNT1", "applied", {"kind": "set_stock", "item_id": PROBE_ID, "after": {"stock": "7"}, "result_item_id": PROBE_ID}),
                     ("OTHER1", "applied", {**create, "after": {"name": "x", "sku": "AS-NEIGHBOUR-01"}, "result_item_id": "FAKEITEM00001"}))
        transport = ReplayTransport({PROBE_PATH: (200, {}, probe())})
        code, doc, text = self.run_cli("item", "--code", "CODE0", "--hidden", "yes", "--count", "7", transport=transport)
        self.assertEqual((code, doc["result"], doc["receipt"], doc["idMatches"], doc["skuMatches"]), (0, "pass", "create", True, True))
        self.assertEqual([r.url.split("?")[0].rsplit("/", 1)[1] for r in transport.seen], [PROBE_ID])   # never the neighbour's id
        self.assertNotIn(PROBE_SKU, text)
        transport = ReplayTransport({PROBE_PATH: (200, {}, probe(sku="AS-MOVED-01"))})                 # its SKU moved since the create
        self.assertEqual(self.run_cli("item", "--code", "CODE0", transport=transport)[1]["result"], "differs")
        for code_word, word in (("LOST01", "not-applied"), ("COUNT1", "not-create"), ("NOPE01", "no-receipt")):
            with self.subTest(code=code_word):
                transport = ReplayTransport({})
                self.assertEqual(self.run_cli("item", "--code", code_word, transport=transport)[:2], (2, {"result": "item", "problem": word}))
                self.assertEqual(transport.seen, [])                 # unknown identity -> no read, nothing to act on

    def raw_journal(self, identity, create):
        """A journal file made by hand (not through Journal.locked): `identity` None = no identity row (an unbound journal)."""
        folder = self.state / "clover"
        folder.mkdir(mode=0o700, exist_ok=True)
        path = folder / "journal.sqlite3"
        db = sqlite3.connect(path)
        db.executescript("CREATE TABLE meta(k TEXT PRIMARY KEY,v TEXT); CREATE TABLE changes(code TEXT PRIMARY KEY, draft TEXT,"
                         " sender TEXT, chat TEXT, expires REAL, status TEXT, day TEXT, result TEXT);")
        if identity is not None:
            db.execute("INSERT INTO meta VALUES('identity',?)", (identity,))
        db.execute("INSERT INTO changes(code, draft, status, day, result) VALUES ('CODE0','{}','applied','2026-11-29',?)",
                   (json.dumps(create),))
        db.commit()
        db.close()
        os.chmod(path, 0o600)
        lock = path.with_suffix(".lock")
        lock.touch(mode=0o600)
        return path

    def test_the_receipt_read_never_binds_or_changes_the_journal(self):
        # The checker's #685 RETURN 1: an unbound journal must not be adopted as this till's by the read.
        create = {"kind": "create_item", "item_id": None, "after": {"name": "TESTITEM", "sku": PROBE_SKU}, "result_item_id": PROBE_ID}
        mine = json.dumps(["production", MID])
        for label, identity, word in (("unbound", None, "journal"), ("foreign", json.dumps(["production", "OTHERMERCHANT1"]), "journal"),
                                      ("sandbox", json.dumps(["sandbox", MID]), "journal"), ("bound", mine, None)):
            with self.subTest(journal=label):
                path = self.raw_journal(identity, create)
                before = path.read_bytes()
                transport = ReplayTransport({PROBE_PATH: (200, {}, probe())})
                code, doc, _ = self.run_cli("item", "--code", "CODE0", "--hidden", "yes", transport=transport)
                self.assertEqual(path.read_bytes(), before)                          # never initialised, bound or changed
                db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                self.assertEqual(db.execute("SELECT v FROM meta WHERE k='identity'").fetchone(), None if identity is None else (identity,))
                db.close()
                if word is None:
                    self.assertEqual((code, doc["result"]), (0, "pass"))
                else:
                    self.assertEqual((code, doc), (2, {"result": "item", "problem": word}))
                    self.assertEqual(transport.seen, [])                             # unbound/foreign receipt -> no read at all
                path.unlink()
                path.with_suffix(".lock").unlink()

    def test_a_damaged_or_unsafe_journal_is_refused_without_change(self):
        create = {"kind": "create_item", "item_id": None, "after": {"name": "TESTITEM", "sku": PROBE_SKU}, "result_item_id": PROBE_ID}
        path = self.raw_journal(json.dumps(["production", MID]), create)
        lock = path.with_suffix(".lock")
        cases = (("no-lock", lambda: lock.unlink(), lambda: lock.touch(mode=0o600)),
                 ("open-journal", lambda: os.chmod(path, 0o644), lambda: os.chmod(path, 0o600)))
        for label, spoil, mend in cases:
            with self.subTest(case=label):
                spoil()
                before = path.read_bytes()
                transport = ReplayTransport({PROBE_PATH: (200, {}, probe())})
                self.assertEqual(self.run_cli("item", "--code", "CODE0", transport=transport)[:2], (2, {"result": "item", "problem": "journal"}))
                self.assertEqual((path.read_bytes(), transport.seen), (before, []))
                mend()
        path.write_bytes(b"not a database at all")
        transport = ReplayTransport({PROBE_PATH: (200, {}, probe())})
        self.assertEqual(self.run_cli("item", "--code", "CODE0", transport=transport)[:2], (2, {"result": "item", "problem": "journal"}))
        self.assertEqual((path.read_bytes(), transport.seen), (b"not a database at all", []))

    def test_a_count_draft_is_bound_to_the_receipt_item_before_the_yes(self):
        # Section C rev 5 RETURN 1: TESTITEM's SKU moved to a neighbour, so `set <SKU> to 7` drafted the NEIGHBOUR's count.
        from dataclasses import replace

        from hass.clover import drafts, mapper
        from hass.clover.config import from_settings
        cfg = replace(from_settings(self.block()), writes=True, live_approved=True)
        mine = drafts.build_set_stock(mapper.parse_item(probe(quantity=None)), 7, cfg).to_dict()
        neighbour = drafts.build_set_stock(mapper.parse_item(probe(item_id="FAKEITEM00001", sku=PROBE_SKU, quantity=None)), 7, cfg).to_dict()
        create = {"kind": "create_item", "item_id": None, "after": {"name": "TESTITEM", "sku": PROBE_SKU}, "result_item_id": PROBE_ID}
        self.journal(("CODE0", "applied", create))
        from hass.clover.journal import Journal
        with Journal(self.state, from_settings(self.block())).locked() as db:
            for code, status, draft in (("MINE07", "draft", mine), ("NEIGH7", "draft", neighbour), ("USED07", "applied", mine),
                                        ("HIDE01", "draft", {**mine, "kind": "set_hidden"}), ("UNDO07", "draft", {**mine, "undo_of": "clv-x"})):
                db.execute("INSERT INTO changes(code, draft, status, day) VALUES (?,?,?,?)", (code, json.dumps(draft), status, "2026-11-29"))
        transport = ReplayTransport({PROBE_PATH: (200, {}, probe(quantity=None))})        # before the count: the till has none yet
        code, doc, _ = self.run_cli("item", "--code", "CODE0", "--draft", "MINE07", "--count", "7", transport=transport)
        self.assertEqual((code, doc["result"], doc["draft"], doc["idMatches"], doc["skuMatches"]), (0, "pass", "bound", True, True))
        self.assertNotIn("countMatches", doc)
        for draft_code, count, word in (("NEIGH7", "7", "draft-not-this-item"), ("MINE07", "8", "draft-count"),
                                        ("USED07", "7", "draft-not-waiting"), ("HIDE01", "7", "draft-not-a-count"),
                                        ("UNDO07", "7", "draft-not-a-count"), ("NOPE07", "7", "no-draft")):
            with self.subTest(draft=draft_code):
                transport = ReplayTransport({})
                got = self.run_cli("item", "--code", "CODE0", "--draft", draft_code, "--count", count, transport=transport)[:2]
                self.assertEqual(got, (2, {"result": "item", "problem": word}))
                self.assertEqual(transport.seen, [])                         # refused before any read: G is not asked to approve
        transport = ReplayTransport({})
        got = self.run_cli("item", "--id", PROBE_ID, "--sku", PROBE_SKU, "--draft", "MINE07", transport=transport)[:2]
        self.assertEqual((got, transport.seen), ((2, {"result": "item", "problem": "draft-needs-code"}), []))


if __name__ == "__main__":
    unittest.main()
