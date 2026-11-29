"""scripts/hass/clover_switch.py (practice | live | off | status) on a COPY of host.json, and the session end enforced by the write
client right before each send (C2-S, #679). Synthetic files and a fake till only; no network, no real host, no service control.
Run: python3 -B -m unittest hass.tests.test_clover_switch -v
"""
import contextlib
import dataclasses
import importlib.util
import io
import json
import os
from datetime import datetime
from pathlib import Path
from unittest import mock

from hass import editor
from hass.clover import apply as apply_mod, credential, drafts, dryrun
from hass.clover.client import CloverWriteClient, SessionEnded
from hass.clover.config import ConfigProblem, from_settings
from hass.clover.mapper import parse_item
from hass.clover.transport import UrllibTransport
from hass.tests.test_clover_apply import Till
from hass.tests.test_clover_cli import MID, CliCase
from hass.tests.test_clover_client import FAKE_TOKEN

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "hass" / "clover_switch.py"
UNTIL = "2026-11-29 11:30"                                                    # the session end, local time (as typed)
END = datetime.strptime(UNTIL, "%Y-%m-%d %H:%M").astimezone().timestamp()   # ... as the engine and client read liveUntil
WALL = END - 2 * 3600                                                        # "now" for the switch: two hours before the end
_spec = importlib.util.spec_from_file_location("clover_switch", SCRIPT)
assert _spec is not None and _spec.loader is not None
switch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(switch)


class SwitchCase(CliCase):
    def setUp(self):
        super().setUp()
        self.write_token = self.secret_dir / "production-write.token"
        fd = os.open(self.write_token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, b"FAKE-WRITE-TOKEN\n")
        os.close(fd)
        self.original = self.host.read_bytes()

    def sw(self, *argv, wall=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = switch.main(list(argv) + ["--host", str(self.host)], now=wall or (lambda: WALL))
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        for private in (str(self.root), MID, "FAKE-WRITE-TOKEN", "production-write"):
            self.assertNotIn(private, lines[0])
        return code, json.loads(lines[0])

    def live(self):
        code, doc = self.sw("live", "--write-token-file", str(self.write_token), "--until", UNTIL)
        self.assertEqual((code, doc["mode"]), (0, "live"))

    def clover(self):
        return json.loads(self.host.read_text())["clover"]

    def before(self):
        return self.host.with_name(self.host.name + ".clover-before")


class SessionTests(SwitchCase):
    def test_practice_then_live_then_off_returns_the_exact_bytes(self):
        code, doc = self.sw("practice")
        self.assertEqual((code, doc["result"], doc["mode"], doc["dailyWriteCap"], doc["changedKeys"]),
                         (0, "ok", "practice", 4, ["dailyWriteCap", "writeMode"]))
        self.assertEqual(from_settings(self.clover()).write_mode, "dry-run")
        self.assertEqual(self.before().read_bytes(), self.original)
        self.assertEqual(oct(self.before().stat().st_mode & 0o777), "0o600")
        self.assertEqual(self.sw("status")[1], {"result": "ok", "mode": "practice", "beforeKept": True})

        code, doc = self.sw("live", "--write-token-file", str(self.write_token), "--until", UNTIL)
        self.assertEqual((code, doc["mode"], doc["changedKeys"]),
                         (0, "live", ["dailyWriteCap", "liveApproved", "liveUntil", "writeMode", "writeTokenFile", "writes"]))
        cfg = from_settings(self.clover())
        self.assertTrue(cfg.writes_allowed)
        self.assertEqual((cfg.write_mode, cfg.daily_write_cap, cfg.live_until), ("live", 4, END))
        self.assertEqual(self.sw("status")[1], {"result": "ok", "mode": "live", "beforeKept": True, "sessionEnded": False})
        self.assertEqual(self.sw("status", wall=lambda: END)[1]["sessionEnded"], True)
        self.assertEqual(self.before().read_bytes(), self.original)        # the pre-session copy is never overwritten

        self.sw("practice")                                                # live -> practice: no live key carried over
        self.assertFalse(from_settings(self.clover()).writes_allowed)
        self.assertNotIn("writeTokenFile", self.clover())
        self.assertNotIn("liveUntil", self.clover())

        code, doc = self.sw("off")
        self.assertEqual((code, doc["mode"], doc["byteIdentical"], doc["otherKeysChanged"]), (0, "read-only", True, []))
        self.assertEqual(self.host.read_bytes(), self.original)
        self.assertFalse(self.before().exists())
        self.assertEqual(self.sw("status")[1], {"result": "ok", "mode": "read-only", "beforeKept": False})

    def test_off_keeps_another_owners_change_and_restores_only_the_clover_block(self):
        self.live()
        cfg = json.loads(self.host.read_text())
        cfg["approvals"] = "private"                                       # e.g. the site owner's own edit during the session
        self.host.write_text(json.dumps(cfg))
        code, doc = self.sw("off")
        self.assertEqual((code, doc["byteIdentical"], doc["otherKeysChanged"]), (0, False, ["approvals"]))
        after = json.loads(self.host.read_text())
        self.assertEqual(after["approvals"], "private")
        self.assertEqual(after["clover"], json.loads(self.original)["clover"])

    def test_an_uncertain_enable_keeps_the_copy_so_off_still_restores(self):
        real = switch.host._replace_host

        def lands_then_fails(path, updated):
            real(path, updated)
            raise OSError("readback")
        with mock.patch.object(switch.host, "_replace_host", lands_then_fails):
            code, doc = self.sw("live", "--write-token-file", str(self.write_token), "--until", UNTIL)
        self.assertEqual((code, doc), (2, {"result": "refused", "reason": "OSError"}))
        self.assertEqual(self.clover()["writeMode"], "live")                # uncertain: the file did change
        self.assertEqual(self.before().read_bytes(), self.original)        # ... so the recovery copy is kept
        code, doc = self.sw("off")
        self.assertEqual((code, doc["byteIdentical"]), (0, True))
        self.assertEqual(self.host.read_bytes(), self.original)
        self.assertFalse(self.before().exists())

    def test_a_failure_before_anything_landed_leaves_nothing_behind(self):
        def fails_first(path, updated):
            raise OSError("disk")
        with mock.patch.object(switch.host, "_replace_host", fails_first):
            code, doc = self.sw("practice")
        self.assertEqual((code, doc["reason"]), (2, "OSError"))
        self.assertEqual(self.host.read_bytes(), self.original)
        self.assertFalse(self.before().exists())


class DispatchDeadlineTests(SwitchCase):
    """The checker's #686 e02138e6 item 1: the session end is checked immediately before EACH send, after every blocking precheck
    and the client's pacing. Item 2 (stale stop proof) has no code left to fail: there is no fence or service control at all."""

    def setUp(self):
        super().setUp()
        self.live()
        self.cfg = from_settings(self.clover())
        self.till, self.now = Till(), [END - 60]
        patcher = mock.patch.object(apply_mod, "load_write_token", return_value=credential.Token(FAKE_TOKEN))
        patcher.start()
        self.addCleanup(patcher.stop)

    def engine(self, cfg=None, transport=None, sleep=None, min_interval=0):
        cfg = cfg or self.cfg
        clock = lambda: self.now[0]                                         # noqa: E731 - one shared wall clock
        factory = lambda token: CloverWriteClient(MID, token, transport or self.till, until=cfg.live_until, clock=clock,  # noqa: E731
                                                  min_interval=min_interval, sleep=sleep or (lambda s: None),
                                                  monotonic=clock)
        return apply_mod.ApplyEngine(self.state, cfg, factory, mike=("mike", "private"), clock=clock)

    def writes(self):
        return [r for r in self.till.seen if r.method != "GET"]

    def offer_count(self, engine):
        item = parse_item(self.till.items["FAKEITEM00001"])
        return engine.offer(drafts.build_set_stock(item, 7, engine.config), sender="mike", chat="private")[0]

    def assert_ended_nothing_sent(self, engine, code):
        with self.assertRaises(drafts.DraftRefused) as refused:
            engine.handle("yes " + code, sender="mike", chat="private")
        self.assertEqual(str(refused.exception), apply_mod.ENDED)
        self.assertEqual(self.writes(), [])
        with engine.journal.locked() as db:
            self.assertEqual(db.execute("SELECT status FROM changes WHERE code=?", (code,)).fetchone()[0], "failed")

    def test_the_live_factory_always_binds_the_session_end(self):
        client = dryrun.make_client_factory(self.cfg, None, dry_run=False)(credential.Token(FAKE_TOKEN))
        self.assertIsInstance(client, CloverWriteClient)
        self.assertEqual(client._until, END)
        with self.assertRaises(drafts.DraftRefused):                       # a live config object without an end gets no client
            dryrun.make_client_factory(dataclasses.replace(self.cfg, live_until=None), None, dry_run=False)
        self.assertIsInstance(client._transport, UrllibTransport)

    def test_a_slow_pre_write_read_that_crosses_the_end_sends_no_put(self):
        def slow_get(req):
            if req.method == "GET":
                self.now[0] = END + 1                                      # the fresh read returns after the session end
            return self.till(req)
        engine = self.engine(transport=slow_get)
        code = self.offer_count(engine)
        self.assert_ended_nothing_sent(engine, code)
        self.assertEqual(self.till.items["FAKEITEM00001"]["itemStock"]["quantity"], 12)

    def test_pacing_that_crosses_the_end_sends_nothing(self):
        def sleep(seconds):
            self.now[0] = END                                              # the client's pause ends exactly at the deadline
        engine = self.engine(sleep=sleep, min_interval=5)
        code = self.offer_count(engine)
        self.assert_ended_nothing_sent(engine, code)

    def test_a_crossing_between_two_requests_of_one_change_is_uncertain_and_never_resent(self):
        cfg = dataclasses.replace(self.cfg, category_map={"pantry": "Pantry"})
        engine = self.engine(cfg=cfg)
        draft = drafts.build_create_item("Blue mug", 1400, "pantry", [], cfg, categories=(("FAKECAT000001", "Pantry"),))
        self.assertEqual([r["path"] for r in draft.requests], ["/items", "/category_items"])
        code = engine.offer(draft, sender="mike", chat="private")[0]

        def till(req):
            out = self.till(req)
            if req.method == "POST":
                self.now[0] = END                                          # the end arrives right after the create went out
            return out
        engine = self.engine(cfg=cfg, transport=till)
        self.assertEqual(engine.handle("yes " + code, sender="mike", chat="private"), "uncertain")
        self.assertEqual([urlpath(r) for r in self.writes()], ["/items"])  # the category request was not sent
        with self.assertRaises(drafts.DraftRefused):                       # and is never resent
            engine.handle("yes " + code, sender="mike", chat="private")
        self.assertEqual(len(self.writes()), 1)

    def test_a_worker_restarted_after_the_end_cannot_draft_approve_or_send(self):
        code = self.offer_count(self.engine())
        self.now[0] = END + 3600                                           # `off` never ran; the worker restarted late
        restarted = self.engine()
        with self.assertRaises(drafts.DraftRefused):
            self.offer_count(restarted)
        with self.assertRaises(drafts.DraftRefused):
            restarted.handle("yes " + code, sender="mike", chat="private")
        with self.assertRaises(SessionEnded):                              # the client refuses on its own too, unsent
            CloverWriteClient(MID, credential.Token(FAKE_TOKEN), self.till, until=END, clock=lambda: END,
                              min_interval=0).write("PUT", "/item_stocks/FAKEITEM00001", {"quantity": 7})
        self.assertEqual(self.writes(), [])

    def test_control_before_the_end_the_same_block_writes_once(self):
        engine = self.engine()
        code = self.offer_count(engine)
        self.assertEqual(engine.handle("yes " + code, sender="mike", chat="private"), "applied")
        self.assertEqual(len(self.writes()), 1)


def urlpath(req):
    return req.url.split("/FAKEMERCH0001", 1)[1]


class LiveBlockTests(SwitchCase):
    def test_live_refuses_an_until_that_is_past_too_far_or_malformed(self):
        for until, word in (("2026-11-29 09:29", "until-not-ahead"),     # = WALL - 1 min: the session already ended
                            ("2026-11-29 15:31", "until-not-ahead"),     # more than 6 h ahead
                            ("11:30", "until"), ("2026-13-29 11:30", "until")):
            with self.subTest(until=until):
                code, doc = self.sw("live", "--write-token-file", str(self.write_token), "--until", until)
                self.assertEqual((code, doc), (2, {"result": "refused", "reason": word}))
                self.assertEqual(self.host.read_bytes(), self.original)
                self.assertFalse(self.before().exists())
        code, doc = self.sw("live", "--write-token-file", str(self.write_token))
        self.assertEqual((code, doc), (2, {"result": "refused", "reason": "until"}))

    def test_an_enable_that_resumes_after_the_end_writes_nothing(self):
        calls = []

        def wall():
            calls.append(1)
            return WALL if len(calls) <= 2 else END + 1                    # the last check, under the lock, is after the end
        code, doc = self.sw("live", "--write-token-file", str(self.write_token), "--until", UNTIL, wall=wall)
        self.assertEqual((code, doc), (2, {"result": "refused", "reason": "until-not-ahead"}))
        self.assertEqual(self.host.read_bytes(), self.original)
        self.assertFalse(self.before().exists())

    def test_a_hand_edited_live_block_without_an_end_does_not_load(self):
        self.live()
        block = {k: v for k, v in self.clover().items() if k != "liveUntil"}
        with self.assertRaises(ConfigProblem) as problem:
            from_settings(block)
        self.assertEqual(problem.exception.fields, ("liveUntil",))
        with self.assertRaises(ConfigProblem):
            from_settings({**block, "liveUntil": "2026-11-29T11:30:00"})   # no UTC offset = ambiguous = refused
        read_only = {k: v for k, v in json.loads(self.original)["clover"].items()}
        self.assertIsNone(from_settings(read_only).live_until)             # a read-only block needs no end


class RefusalTests(SwitchCase):
    def assert_refused(self, word, *argv):
        code, doc = self.sw(*argv)
        self.assertEqual((code, doc), (2, {"result": "refused", "reason": word}))
        self.assertEqual(self.host.read_bytes(), self.original)
        self.assertFalse(self.before().exists())

    def test_live_needs_a_separate_safe_write_token_file_checked_by_stat_only(self):
        until = ("--until", UNTIL)
        self.assert_refused("write-token-file", "live", *until)
        self.assert_refused("write-token-file", "live", "--write-token-file", "relative.token", *until)
        self.assert_refused("write-token-is-read-token", "live", "--write-token-file", str(self.token_file), *until)
        os.chmod(self.write_token, 0o644)
        self.assert_refused("write-token-mode", "live", "--write-token-file", str(self.write_token), *until)
        self.assert_refused("write-token-missing", "live", "--write-token-file", str(self.secret_dir / "none.token"), *until)

    def test_bad_cap_off_without_a_session_and_a_host_that_is_not_read_only(self):
        self.assert_refused("cap", "practice", "--cap", "0")
        self.assert_refused("no-before-copy", "off")
        self.write_host(clover=self.block(writeMode="dry-run"))
        self.original = self.host.read_bytes()
        self.assert_refused("not-read-only", "practice")
        self.write_host(clover=None)
        self.original = self.host.read_bytes()
        self.assert_refused("not-configured", "practice")

    def test_a_held_host_writer_lock_refuses_without_change(self):
        with editor._writer_lock(self.host.resolve().parent) as held:
            self.assertTrue(held)
            self.assert_refused("busy", "practice")

    def test_the_switch_has_no_service_control(self):
        text = SCRIPT.read_text()
        for word in ("subprocess", "systemd-run", "is-active", "fence"):
            self.assertNotIn(word, text)


if __name__ == "__main__":
    import unittest
    unittest.main()
