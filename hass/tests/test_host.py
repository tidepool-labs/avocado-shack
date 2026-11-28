"""HASS-RCV-1 tests: hass/host.py (serve, work, start-point, check) on fixtures: loopback sockets on port 0, temp state and
host dirs, a throwaway key, FixtureInterpreter. Run: python3 -B -m unittest hass.tests.test_host"""

import contextlib, http.client, io, json, logging, os, shutil, tempfile, threading, unittest  # noqa: E401
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from hass import bridge, host, inbox as inbox_mod, receiver, relay
from hass.tests.test_bridge import OWNER_CHAT, event
from hass.tests.test_conversation import GROUP, OWNER, T0
from hass.tests.test_editor import DESC, NEW_HOURS, _req, git
from hass.tests.test_receiver import NOW, SECRET, ReceiverTestCase

KEY_HEX = "cd" * 32


class Stop:  # a stop flag that lets Worker.run make `n` cycles
    def __init__(self, n):
        self.n, self.waits = n, []

    def is_set(self): return len(self.waits) >= self.n

    def wait(self, t): self.waits.append(t)


class HostCase(ReceiverTestCase):
    def setUp(self):
        super().setUp()
        self.hostdir = Path(tempfile.mkdtemp(prefix="hass-host-"))
        self.addCleanup(lambda: shutil.rmtree(self.hostdir, ignore_errors=True))
        self.keyfile = self.write(self.hostdir / "key", KEY_HEX.encode())
        self.store = relay.RelayStore(self.hostdir)
        self.clock = lambda: self.now
        self.builds = 0
        self.records = []
        handler = logging.Handler()
        handler.emit = self.records.append
        host.LOG.addHandler(handler)
        host.LOG.setLevel(logging.DEBUG)
        self.addCleanup(host.LOG.removeHandler, handler)

    def write(self, path, data, mode=0o600):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        os.write(fd, data)
        os.close(fd)
        os.chmod(path, mode)
        return path

    def host_json(self, **over):
        cfg = {"state": str(self.repo.state), "secretFile": str(self.keyfile), "listen": "127.0.0.1:8795",
               "allowedPeers": ["127.0.0.1"], "approvals": "hold", "runtimeCommit": "0" * 40,
               "interpreter": {"url": "http://127.0.0.1:11434", "model": "m"}, **over}
        return self.write(self.hostdir / "host.json", json.dumps({k: v for k, v in cfg.items() if v is not None}).encode())

    def server(self, peers=("127.0.0.1",), rx=None):
        cfg = host.load_host(self.host_json(listen="127.0.0.1:0", allowedPeers=list(peers)), allow_port_zero=True)
        srv = host.Server(cfg, SECRET, rx or receiver.Receiver(state=self.inbox, settings=None), self.store, self.clock)
        self.addCleanup(srv.server_close)
        return srv

    def post(self, srv, path, body=b"", method="POST", headers=None):
        box = {}

        def go():
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            box["r"] = (resp.status, resp.read())
            conn.close()
        thread = threading.Thread(target=go)
        thread.start()
        srv.handle_request()
        thread.join()
        return box["r"]

    def inbound(self, srv, raw):
        status, body = self.post(srv, "/v1/inbound", raw.encode() if isinstance(raw, str) else raw)
        return status, json.loads(body)["result"] if body else None

    def worker(self, private, build=None):
        rx = receiver.Receiver(state=self.inbox, settings=self.conv, apply=private)

        def make():
            self.builds += 1
            return self.interp
        return host.Worker(self.conv, rx, self.store, self.repo.wt, build or make, self.clock)

    def owner_says(self, text, guid, t):
        return self.seal(self.event_from("new-message", guid=guid, text=text, dateCreated=t * 1000), now=t)

    def relay_rows(self):
        return [r[0] for r in self.store.db.execute("SELECT text FROM relay ORDER BY id")]

    def draft_then_yes(self, srv, work, t, yes_guid="FAKE-YES"):
        self.inbound(srv, self.seal(self.event_from("new-message", text="hours")))
        work.cycle()
        code = self.drafts()[0]["code"]
        self.now = T0 + timedelta(seconds=t - NOW)
        out = self.inbound(srv, self.owner_says(f"yes {code}", yes_guid, t))
        work.cycle()
        return code, out


class ConfigTests(HostCase):
    def test_listen_address_policy(self):
        for listen in ("0.0.0.0:8795", "[::]:8795", "192.168.1.5:8795", "10.0.0.1:8795", "8.8.8.8:8795", "localhost:8795",
                       "127.0.0.1:0", "127.0.0.1:70000"):
            with self.subTest(listen=listen), self.assertRaises(host.HostConfigError) as ctx:
                host.load_host(self.host_json(listen=listen))
            self.assertEqual(ctx.exception.fields, ["listen"])
        for listen in ("127.0.0.1:8795", "[::1]:8795", "100.64.0.9:8795", "[fd7a:115c:a1e0::1]:8795"):
            with self.subTest(listen=listen):
                self.assertEqual(host.load_host(self.host_json(listen=listen, allowedPeers=["100.64.0.2"]))["addr"][1], 8795)
        with self.assertRaises(host.HostConfigError) as ctx:  # no peers on a Tailscale address
            host.load_host(self.host_json(listen="100.64.0.9:8795", allowedPeers=[]))
        self.assertEqual(ctx.exception.fields, ["allowedPeers"])
        self.assertEqual(host.load_host(self.host_json(allowedPeers=[]))["peers"], frozenset())  # loopback may be empty
        for bad in ({"extra": 1}, {"approvals": "yolo"}, {"runtimeCommit": "abc"}, {"previewer": "yes"}, {"interpreter": {"url": "http://8.8.8.8", "model": "m"}}):
            with self.subTest(bad=bad), self.assertRaises(host.HostConfigError):
                host.load_host(self.host_json(**bad))
        os.chmod(self.host_json(), 0o644)
        with self.assertRaises(host.HostConfigError):
            host.load_host(self.hostdir / "host.json")

    def test_interpreter_timeout_and_think(self):
        base = {"url": "http://127.0.0.1:11434", "model": "m"}
        self.assertEqual(host.load_host(self.host_json())["interpreter"], base)  # defaults: nothing added
        ok = host.load_host(self.host_json(interpreter={**base, "timeout": 120, "think": False}))
        self.assertEqual((ok["interpreter"]["timeout"], ok["interpreter"]["think"]), (120, False))
        host.load_host(self.host_json(interpreter={**base, "timeout": 1}))
        for extra in ({"timeout": 0}, {"timeout": 121}, {"timeout": "60"}, {"timeout": 60.0}, {"timeout": True},
                      {"think": "no"}, {"think": 0}, {"other": 1}):
            with self.subTest(extra=extra), self.assertRaises(host.HostConfigError) as ctx:
                host.load_host(self.host_json(interpreter={**base, **extra}))
            self.assertEqual(ctx.exception.fields, ["interpreter"])

    def test_interpreter_builder_passes_timeout_and_think(self):
        cfg = {"interpreter": {"url": "http://127.0.0.1:11434", "model": "m", "timeout": 90, "think": False}}
        with mock.patch.object(host, "load_registry"), mock.patch.object(host, "load_content"), \
                mock.patch.object(host.interpreter_prompt, "build", return_value="p"):
            made = host.interpreter_builder(cfg, "/nonexistent")()
            default = host.interpreter_builder({"interpreter": {"url": "http://127.0.0.1:11434", "model": "m"}}, "/nonexistent")()
        self.assertEqual((made.timeout, made.think, default.timeout, default.think), (90, False, 30, None))

    def test_interpreter_builder_gives_the_interpreter_a_hinter_built_from_the_content(self):  # HASS-NL-1
        cfg = {"interpreter": {"url": "http://127.0.0.1:11434", "model": "m"}}
        content = SimpleNamespace(products=[{"id": "photo-product-001", "name": "Lemons", "status": "active", "category": "fruit"}],
                                        makers={}, community={}, store={})
        with mock.patch.object(host, "load_registry"), mock.patch.object(host, "load_content", return_value=content), \
                mock.patch.object(host.interpreter_prompt, "build", return_value="p"):
            made = host.interpreter_builder(cfg, "/nonexistent")()
        hints = made.hinter("lemons are out", date(2026, 11, 9))
        self.assertEqual(hints["products"][0]["is"]["id"], "photo-product-001")

    def test_live_mode_requires_release_settings(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = host.main(["check", "--host", str(self.host_json(approvals="live"))])
        self.assertEqual((code, json.loads(out.getvalue())), (2, {"result": "config", "fields": ["release", "previewer", "pictures", "liveSite", "approvalNeedsCode"]}))

    def test_live_requires_picture_preview_and_named_site(self):
        cfg = json.loads((self.repo.state / 'config.json').read_text())
        cfg['settings'].update(liveSite='theavocadoman.com', approvalNeedsCode=True)
        from hass import editor
        editor._write_json(self.repo.state / 'config.json', cfg)
        release = dict(siteCheckout='/fixture/site', siteRemote='git@github-avocadoman:Grahammmm/theavocadoman-site.git',
                       liveUrl='https://theavocadoman.com', stopFile='/fixture/STOP')
        for field in ('pictures', 'previewer'):
            over = dict(approvals='live', release=release, pictures=True, previewer=True)
            over[field] = False
            with self.subTest(field=field), self.assertRaises(host.HostConfigError) as ctx:
                host.load_host(self.host_json(**over))
            self.assertIn(field, ctx.exception.fields)
        self.assertEqual(host.load_host(self.host_json(approvals='live', release=release, pictures=True, previewer=True))['release']['dailyCap'], 10)

    def test_runtime_identity(self):
        ck = Path(tempfile.mkdtemp(prefix="hass-ck-"))
        self.addCleanup(lambda: shutil.rmtree(ck, ignore_errors=True))
        for args in (("init", "-q"), ("config", "user.name", "t"), ("config", "user.email", "t@example.invalid")):
            git(ck, *args)
        (ck / "f").write_text("x")
        git(ck, "add", "f")
        git(ck, "commit", "-q", "-m", "c")
        head = git(ck, "rev-parse", "HEAD")

        def run(cmd, sha, root):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = host.main([cmd, "--host", str(self.host_json(runtimeCommit=sha))], root=root)
            return code, json.loads(out.getvalue())
        self.assertEqual(run("check", head, ck), (0, {"result": "ok", "clover": "not configured"}))
        for cmd in ("serve", "work", "check"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run(cmd, "1" * 40, ck), (2, {"result": "runtime-mismatch"}))  # another commit
                self.assertEqual(run(cmd, git(self.repo.wt, "rev-parse", "HEAD"), self.repo.wt), (2, {"result": "runtime-mismatch"}))
        (ck / "dirty").write_text("x")
        self.assertEqual(run("check", head, ck), (2, {"result": "runtime-mismatch"}))
        os.chmod(self.keyfile, 0o644)  # the key check runs after the identity check
        (ck / "dirty").unlink()
        self.assertEqual(run("check", head, ck), (2, {"result": "secret", "code": "mode"}))

    def test_start_point_once_and_serve_work_need_it(self):
        fresh = Path(tempfile.mkdtemp(prefix="hass-state-"))
        self.addCleanup(lambda: shutil.rmtree(fresh, ignore_errors=True))
        os.chmod(fresh, 0o700)
        (fresh / "config.json").write_bytes((self.repo.state / "config.json").read_bytes())
        path = self.host_json(state=str(fresh))
        outs = []
        for argv in (["serve"], ["work"], ["start-point", "--at", "2026-11-02T17:00:00+00:00"],
                     ["start-point", "--at", "2026-11-02T17:00:00+00:00"], ["start-point", "--at", "2026-11-03T17:00:00+00:00"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.object(host, "runtime_problem", return_value=False):
                outs.append((host.main([*argv[:1], "--host", str(path), *argv[1:]]), json.loads(out.getvalue())["result"]))
        self.assertEqual(outs, [(2, "no-start-point")] * 2 + [(0, "ok")] * 2 + [(2, "start-point-refused")])


class ServeTests(HostCase):
    def test_inbound_queues_only_and_work_drafts(self):
        srv, work = self.server(), self.worker(False)
        self.assertEqual(self.inbound(srv, self.seal(event("new-message"))), (200, "queued"))
        self.assertEqual((self.drafts(), [r["state"] for r in self.inbound_rows()]), ([], ["pending"]))  # serve drained nothing
        work.cycle()
        self.assertEqual(len(self.drafts()), 1)
        rows = self.store.db.execute("SELECT chat, text FROM relay").fetchall()
        self.assertEqual((len(rows), rows[0][0]), (1, OWNER_CHAT))
        self.assertIn("Here's the change I'd make:", rows[0][1])
        self.assertEqual(self.conv.db.execute("SELECT COUNT(*) FROM outbox WHERE sent_at IS NULL").fetchone()[0], 0)

    def test_replay_bad_mac_stale_oversize_wrong_path_peer(self):
        srv, raw = self.server(), self.seal(event("new-message"))
        self.assertEqual(self.inbound(srv, raw), (200, "queued"))
        self.assertEqual(self.inbound(srv, raw), (200, "duplicate"))
        env = json.loads(self.seal(self.event_from("new-message", guid="FAKE-B")))
        env["mac"] = ("0" if env["mac"][0] != "0" else "1") + env["mac"][1:]
        self.assertEqual(self.inbound(srv, json.dumps(env)), (200, "rejected"))
        for skew in (-301, 301):
            self.assertEqual(self.inbound(srv, self.seal(self.event_from("new-message", guid="FAKE-C"), now=NOW + skew)), (200, "rejected"))
        self.assertEqual(self.post(srv, "/v1/inbound", b"x", headers={"Content-Length": str(64 * 1024 + 1)})[0], 413)
        self.assertEqual(self.post(srv, "/v1/inbound", method="GET")[0], 404)
        self.assertEqual(self.post(srv, "/v1/other", b"{}")[0], 404)
        self.assertEqual(self.post(self.server(peers=("10.0.0.9",)), "/v1/inbound", raw.encode()), (403, b""))
        self.assertEqual([r["state"] for r in self.inbound_rows()], ["pending"])  # only the first valid envelope was stored

    def test_stranger_and_group_make_no_draft_and_no_reply(self):
        srv, work = self.server(), self.worker(True)
        stranger = bridge.Inbound(provider_id="FAKE-S", chat=OWNER_CHAT, sender="stranger@example.invalid", text="desc",
                                  received_at=T0.isoformat())
        group = bridge.Inbound(provider_id="FAKE-G", chat=GROUP, sender=OWNER, text="desc", received_at=T0.isoformat())
        for n, msg in enumerate((stranger, group)):
            self.assertEqual(self.inbound(srv, json.dumps(bridge.seal(msg, SECRET, nonce=f"{n + 1:032x}", now=NOW))), (200, "queued"))
        work.cycle()
        self.assertEqual((self.drafts(), self.relay_rows()), ([], []))

    def test_relay_over_http_pulls_acks_and_refuses_replay(self):
        srv, store_id = self.server(), self.store.add(OWNER_CHAT, "hello", 0, NOW)
        pull = relay.seal_control({"op": "pull", "max": 5}, SECRET, nonce="aa" * 16, now=NOW)
        status, body = self.post(srv, "/v1/relay", json.dumps(pull).encode())
        reply = relay.unseal_control(json.loads(body), SECRET, now=NOW, seen=set())
        self.assertEqual((status, reply["items"]), (200, [{"id": store_id, "chat": OWNER_CHAT, "text": "hello", "pictures": 0}]))
        self.assertEqual(self.post(srv, "/v1/relay", json.dumps(pull).encode())[0], 400)  # replayed
        ack = relay.seal_control({"op": "ack", "ids": [store_id]}, SECRET, nonce="bb" * 16, now=NOW)
        status, body = self.post(srv, "/v1/relay", json.dumps(ack).encode())
        self.assertEqual((status, relay.unseal_control(json.loads(body), SECRET, now=NOW, seen=set())), (200, {"op": "acked", "ids": [store_id]}))
        v1 = bridge.seal(bridge.Inbound("p", "c", "s", "t", received_at="x"), SECRET, nonce="cc" * 16, now=NOW)
        self.assertEqual(self.post(srv, "/v1/relay", json.dumps(v1).encode())[0], 400)
        self.assertEqual(self.store.status(), {"waiting": 0, "total": 1})


class WorkTests(HostCase):
    def test_hold_mode_yes_is_held(self):
        srv, work = self.server(), self.worker(False)
        code, _ = self.draft_then_yes(srv, work, NOW + 5)
        self.assertEqual((self.editor.applies, self.commits(), [d["state"] for d in self.drafts()]), (0, 0, ["proposed"]))
        self.assertEqual(sum("I can't save changes yet" in t for t in self.relay_rows()), 1)

    def test_private_mode_yes_applies_once(self):
        srv, work = self.server(), self.worker(True)
        code, out = self.draft_then_yes(srv, work, NOW + 5)
        draft = self.drafts()[0]
        self.assertEqual((out, self.editor.applies, draft["state"]), ((200, "queued"), 1, "applied"))
        self.assertEqual(git(self.repo.wt, "log", "-1", "--format=%s"), f"hass content: {draft['change_id']}")
        self.assertTrue(any(t.startswith("Saved:") for t in self.relay_rows()))
        self.assertEqual(self.inbound(srv, self.owner_says(f"yes {code}", "FAKE-YES", NOW + 5)), (200, "duplicate"))  # same provider id
        work.cycle()
        self.assertEqual((self.editor.applies, self.commits()), (1, 1))
        self.assertEqual(self.builds, 1)  # the interpreter prompt was rebuilt only when the content revision changed
        work.cycle()
        self.assertEqual(self.builds, 1)

    def test_interpreter_rebuilt_when_content_revision_changes(self):
        work = self.worker(True)
        work.cycle()
        self.assertEqual(self.builds, 0)
        self.assertEqual(self.repo.apply(self.repo.prepare(_hours())["draft"])["result"], "applied")
        work.cycle()
        work.cycle()
        self.assertEqual(self.builds, 1)

    def test_private_mode_expired_and_stale_refused(self):
        srv, work = self.server(), self.worker(True)
        code, _ = self.draft_then_yes(srv, work, NOW + 601)
        self.assertEqual((self.editor.applies, self.commits(), self.drafts()[0]["state"]), (0, 0, "expired"))
        self.assertTrue(any("timed out" in t for t in self.relay_rows()))
        # stale: a hand edit lands between the proposal and the yes
        self.inbound(srv, self.owner_says("desc", "FAKE-D", NOW + 602))
        work.cycle()
        self.assertEqual(self.repo.apply(self.repo.prepare(_hours())["draft"])["result"], "applied")
        base = self.count()
        self.inbound(srv, self.owner_says("yes", "FAKE-Y2", NOW + 603))
        work.cycle()
        old, new = self.drafts()[1:]
        self.assertEqual((old["state"], old["reason"], new["state"], self.count() - base), ("rejected", "stale", "proposed", 0))
        self.assertNotEqual(old["code"], new["code"])

    def test_relay_refusal_leaves_the_outbox_row_unsent(self):
        srv, work = self.server(), self.worker(False)
        self.inbound(srv, self.seal(event("new-message")))
        work.sender.owner_chat = "someone-else"
        with self.assertRaises(relay.RelayRefused):
            work.cycle()
        self.assertEqual(self.conv.db.execute("SELECT COUNT(*) FROM outbox WHERE sent_at IS NULL").fetchone()[0], 1)
        self.assertEqual(self.store.status()["total"], 0)

    def test_crash_between_accept_and_work_drains_once(self):
        srv, work = self.server(), self.worker(False)
        self.inbound(srv, self.seal(event("new-message")))
        with mock.patch.object(work.rx, "drain", side_effect=RuntimeError("crash")), self.assertRaises(RuntimeError):
            work.cycle()
        self.assertEqual((self.drafts(), [r["state"] for r in self.inbound_rows()]), ([], ["pending"]))
        restarted = self.worker(False)
        restarted.cycle()
        restarted.cycle()
        self.assertEqual((len(self.drafts()), len(self.relay_rows()), [r["state"] for r in self.inbound_rows()]), (1, 1, ["done"]))

    def test_logs_and_outputs_carry_no_private_text(self):
        srv, work = self.server(), self.worker(True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.inbound(srv, self.seal(event("new-message")))
            self.post(srv, "/v1/other?token=" + KEY_HEX, b"{}")
            self.post(srv, "/v1/inbound", b"", method="PRIVATE-TEXT")
            self.post(self.server(peers=("10.0.0.9",)), "/v1/inbound", b"{}")
            with mock.patch.object(work.rx, "drain", side_effect=RuntimeError(f"{OWNER} {OWNER_CHAT} {KEY_HEX}")):
                work.run(Stop(2))
            host.main(["check", "--host", str(self.host_json(secretFile=str(self.hostdir / "nokey")))])
        seen = "\n".join([out.getvalue(), *(r.getMessage() for r in self.records)])
        for private in (OWNER, OWNER_CHAT, KEY_HEX, str(self.repo.state), str(self.hostdir), "desc", "token", "PRIVATE"):
            self.assertNotIn(private, seen)
        self.assertIn("cycle failed: RuntimeError", seen)

    def test_interpreter_refreshed_between_messages_of_one_drain(self):
        srv, work, seen, real = self.server(), self.worker(True), [], self.conv.handle
        for guid in ("FAKE-A", "FAKE-B"): self.inbound(srv, self.seal(self.event_from("new-message", guid=guid)))

        def handle(msg, *a, **kw):  # the first message applies a content change
            seen.append(self.builds)
            if len(seen) == 1: self.assertEqual(self.repo.apply(self.repo.prepare(_hours())["draft"])["result"], "applied")
            return real(msg, *a, **kw)
        with mock.patch.object(self.conv, "handle", side_effect=handle): work.cycle()
        self.assertEqual(seen, [0, 1])  # the second message met a rebuilt interpreter

    def test_worker_backs_off_and_resets(self):
        work, stop = self.worker(False), Stop(4)
        with mock.patch.object(work, "cycle", side_effect=[RuntimeError(), RuntimeError(), None, RuntimeError()]):
            work.run(stop)
        self.assertEqual(stop.waits, [2, 4, 1, 2])


class IntakeFloorTests(HostCase):
    """HASS-DEMO-FLOOR: a turn sent during a closed private demo but first delivered after it is kept unread, end to end."""

    def floor(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = host.main(["intake-floor", "--host", str(self.host_json())], clock=self.clock)
        return code, json.loads(out.getvalue())

    def release(self, path=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = host.main(["intake-release", "--host", str(path or self.hostdir / "host.json")], clock=self.clock)
        return code, json.loads(out.getvalue())

    def row(self, guid):
        return self.inbox.db.execute("SELECT state, disposition, payload FROM inbound WHERE provider_id = ?",
                                     (guid,)).fetchone()

    def test_late_demo_window_turn_is_kept_unread_and_a_later_turn_is_handled(self):
        srv, work = self.server(), self.worker(False)
        self.now = T0 + timedelta(seconds=60)
        self.assertEqual(self.inbound(srv, self.owner_says("hours", "FAKE-FENCE", NOW + 60)), (200, "queued"))
        work.cycle()  # the last demo-window turn, handled while the lock is on
        drafts, relayed = len(self.drafts()), self.relay_rows()
        self.now = T0 + timedelta(seconds=120)
        code, out = self.floor()
        self.assertEqual((code, out["result"]), (0, "ok"))
        self.assertEqual(out["floor_at"], inbox_mod._iso(T0 + timedelta(seconds=420)))  # host clock + 300 s belt is later
        # Sent at NOW+30 (before the fence), first delivered after the floor: the sender gets a word it knows.
        self.now = T0 + timedelta(seconds=125)
        self.assertEqual(self.inbound(srv, self.owner_says("hours please", "FAKE-LATE", NOW + 30)), (200, "history"))
        state, disposition, payload = self.row("FAKE-LATE")
        self.assertEqual((state, disposition), ("done", inbox_mod.HELD_LATE))
        self.assertIn("hours please", json.loads(payload)["text"])  # kept whole for the owner
        work.cycle()
        self.assertEqual((len(self.drafts()), self.relay_rows()), (drafts, relayed))  # never handled, no reply
        self.assertEqual(self.inbound(srv, self.owner_says("hours", "FAKE-LATE", NOW + 30)), (200, "duplicate"))
        self.assertEqual(self.release(), (0, {"result": "ok", "fence_at": None, "released_fence": out["fence_at"],
                                              "mode_gen": 1, "next": "the owner says `resume changes`"}))
        # After the attended release, a turn sent after the floor is ordinary live chat again.
        self.now = T0 + timedelta(seconds=500)
        self.assertEqual(self.inbound(srv, self.owner_says("hours", "FAKE-AFTER", NOW + 500)), (200, "queued"))
        work.cycle()
        self.assertEqual(self.row("FAKE-AFTER")[0], "done")
        self.assertNotEqual(self.row("FAKE-AFTER")[1], inbox_mod.HELD_LATE)
        self.assertGreater(len(self.relay_rows()), len(relayed))
        report, _ = inbox_mod.status(self.repo.state)
        self.assertEqual((report["floor_at"], report["dispositions"].get(inbox_mod.HELD_LATE)), (out["floor_at"], 1))

    def test_floor_uses_the_newest_message_time_and_is_never_lowered(self):
        srv, work = self.server(), self.worker(False)
        self.now = T0 + timedelta(seconds=10)
        self.assertEqual(self.inbound(srv, self.seal(self.event_from("new-message", guid="FAKE-AHEAD", text="hours",
                                                                     dateCreated=(NOW + 900) * 1000), now=NOW + 10)),
                         (200, "queued"))  # the message's own time is ahead of this host's clock
        work.cycle()
        self.assertEqual(self.floor()[1]["floor_at"], inbox_mod._iso(T0 + timedelta(seconds=900)))  # Mac time ahead
        self.assertEqual(self.inbox.raise_floor((T0 + timedelta(seconds=5)).isoformat()),
                         inbox_mod._iso(T0 + timedelta(seconds=900)))
        self.now = T0 + timedelta(seconds=20)
        self.assertEqual(self.inbound(srv, self.seal(self.event_from("new-message", guid="FAKE-BEHIND", text="hours",
                                                                     dateCreated=(NOW + 899) * 1000), now=NOW + 20)),
                         (200, "history"))
        self.assertEqual(self.row("FAKE-BEHIND")[1], inbox_mod.HELD_LATE)

    def test_refused_while_a_message_is_pending_and_nothing_is_recorded(self):
        srv, work = self.server(), self.worker(False)
        self.now = T0 + timedelta(seconds=60)
        self.assertEqual(self.inbound(srv, self.owner_says("hours", "FAKE-WAITING", NOW + 60)), (200, "queued"))
        paused_at = (T0 + timedelta(seconds=60)).isoformat()  # the conversation's own time format
        self.assertEqual(self.floor(), (2, {"result": "intake-floor-refused", "paused_since": paused_at}))
        self.assertIsNone(self.inbox.db.execute("SELECT value FROM meta WHERE name = 'floor_at'").fetchone())
        self.assertIsNone(self.inbox.fence_at())  # nor a fence
        self.assertTrue(host.paused_flag(self.repo.state))  # the refusal still leaves changes paused (fail closed)
        work.cycle()
        self.now = T0 + timedelta(seconds=90)
        self.assertEqual(self.floor(), (0, {"result": "ok", "paused_since": paused_at,  # the older pause keeps its time
                                            "floor_at": inbox_mod._iso(T0 + timedelta(seconds=390)),
                                            "fence_at": inbox_mod._iso(T0 + timedelta(seconds=90))}))

    def test_a_damaged_floor_refuses_intake_and_status_says_unreadable(self):
        self.inbox.db.execute("INSERT INTO meta(name, value) VALUES ('floor_at', 'SYNTHETIC-DAMAGE')")
        msg = bridge.normalize(self.event_from("new-message", guid="FAKE-DAMAGED", dateCreated=(NOW + 60) * 1000))
        with self.assertRaises(ValueError) as ctx:
            self.inbox.enqueue(msg)
        self.assertEqual(str(ctx.exception), "recorded intake floor is unreadable")
        self.assertIsNone(self.row("FAKE-DAMAGED"))
        self.assertEqual(inbox_mod.status(self.repo.state)[0]["floor_at"], "unreadable")
        code, out = self.floor()
        self.assertEqual((code, out["result"]), (2, "intake-floor-refused"))
        self.assertTrue(host.paused_flag(self.repo.state))

    def test_fenced_delayed_demo_turns_are_held_and_only_the_host_release_ends_the_fence(self):
        """Your #673 round-2 case: undelivered demo turns stamped after the floor (a photo-like `hours`, a yes for a draft
        proposed before the fence, and `resume changes`) arrive after `intake-floor`. While fenced none of them is read:
        the pause stays, no draft or reply is made. Only `host.py intake-release` ends the fence; later traffic is handled."""
        srv, work = self.server(), self.worker(False)
        self.now = T0 + timedelta(seconds=100)
        self.assertEqual(self.inbound(srv, self.owner_says("hours", "FAKE-FENCE", NOW + 120)), (200, "queued"))
        work.cycle()
        early = self.drafts()[0]["code"]  # proposed before the fence
        self.now = T0 + timedelta(seconds=150)
        code, out = self.floor()
        self.assertEqual((code, out["floor_at"], out["fence_at"]),
                         (0, inbox_mod._iso(T0 + timedelta(seconds=450)), inbox_mod._iso(T0 + timedelta(seconds=150))))
        drafts, relayed = [dict(r) for r in self.drafts()], self.relay_rows()
        for t_sent, t_seal, guid, text in ((451, 900, "FAKE-AHEAD", "hours"), (910, 910, "FAKE-YES", f"yes {early}"),
                                          (452, 920, "FAKE-RESUME", "resume changes")):
            self.now = T0 + timedelta(seconds=t_seal)
            self.assertEqual(self.inbound(srv, self.seal(self.event_from("new-message", guid=guid, text=text,
                                                                         dateCreated=(NOW + t_sent) * 1000),
                                                         now=NOW + t_seal)), (200, "history"))
            work.cycle()
            self.assertEqual(self.row(guid)[:2], ("done", inbox_mod.HELD_LATE))
        self.assertEqual(([dict(r) for r in self.drafts()], self.relay_rows()), (drafts, relayed))  # nothing read
        self.assertTrue(host.paused_flag(self.repo.state))  # chat could not lift the pause
        self.assertEqual(inbox_mod.status(self.repo.state)[0]["fence_at"], out["fence_at"])
        self.assertEqual(self.release(), (0, {"result": "ok", "fence_at": None, "released_fence": out["fence_at"],
                                              "mode_gen": 1, "next": "the owner says `resume changes`"}))
        self.assertNotIn("fence_at", inbox_mod.status(self.repo.state)[0])
        self.assertTrue(host.paused_flag(self.repo.state))  # the release does not resume changes either
        self.assertEqual(self.release(), (2, {"result": "intake-release-refused", "reason": "not-fenced"}))
        self.now = T0 + timedelta(seconds=1000)  # later legitimate traffic is read and answered again
        self.assertEqual(self.inbound(srv, self.owner_says("hours", "FAKE-LATER", NOW + 1000)), (200, "queued"))
        work.cycle()
        self.assertNotEqual(self.row("FAKE-LATER")[1], inbox_mod.HELD_LATE)
        self.assertGreater(len(self.relay_rows()), len(relayed))

    def test_release_makes_every_draft_proposed_before_it_unappliable_through_the_site_gate(self):
        path = self.host_json(approvals="private")
        ed = host.make_worker(host.load_host(path), self.store, build=lambda: self.interp, clock=self.clock).conv.editor
        self.now = T0 + timedelta(seconds=60)
        early = ed.prepare([{"op": "store.set_hours", "args": {"hours": NEW_HOURS}}])["draft"]
        self.inbox.raise_floor((T0 + timedelta(seconds=60)).isoformat(), fence_at=(T0 + timedelta(seconds=60)).isoformat())
        head = git(self.repo.wt, "rev-parse", "HEAD")
        self.assertEqual(self.release(path)[1]["mode_gen"], 1)
        self.assertNotEqual(ed.apply(early["change_id"], early["draft_hash"])["result"], "applied")
        self.assertEqual(git(self.repo.wt, "rev-parse", "HEAD"), head)  # nothing saved
        fresh = ed.prepare([{"op": "store.set_hours", "args": {"hours": NEW_HOURS}}])["draft"]
        self.assertEqual(ed.apply(fresh["change_id"], fresh["draft_hash"])["result"], "applied")  # a new preview works

    def test_release_refuses_a_damaged_fence_or_a_pending_message_and_a_damaged_fence_refuses_intake(self):
        path = self.host_json()
        self.assertEqual(self.release(path), (2, {"result": "intake-release-refused", "reason": "not-fenced"}))
        self.inbox.db.execute("INSERT INTO meta(name, value) VALUES ('fence_at', 'SYNTHETIC-DAMAGE')")
        msg = bridge.normalize(self.event_from("new-message", guid="FAKE-DAMAGED", dateCreated=(NOW + 60) * 1000))
        with self.assertRaises(ValueError) as ctx:
            self.inbox.enqueue(msg)
        self.assertEqual(str(ctx.exception), "recorded intake fence is unreadable")
        self.assertIsNone(self.row("FAKE-DAMAGED"))
        self.assertEqual(inbox_mod.status(self.repo.state)[0]["fence_at"], "unreadable")
        self.assertEqual(self.release(path), (2, {"result": "intake-release-refused", "reason": "fence-unreadable"}))
        self.inbox.db.execute("DELETE FROM meta WHERE name = 'fence_at'")
        self.now = T0 + timedelta(seconds=60)
        self.assertEqual(self.inbox.enqueue(msg), "queued")
        self.inbox.db.execute("INSERT INTO meta(name, value) VALUES ('fence_at', ?)", (inbox_mod._iso(T0),))
        raw = path.read_bytes()
        self.assertEqual(self.release(path), (2, {"result": "intake-release-refused", "reason": "pending"}))
        self.assertEqual((path.read_bytes(), self.inbox.fence_at()), (raw, inbox_mod._iso(T0)))  # nothing changed

    def test_a_late_photo_turn_is_never_handed_to_the_handler(self):
        self.now = T0 + timedelta(seconds=60)
        self.inbox.raise_floor((T0 + timedelta(seconds=60)).isoformat())
        msg = bridge.normalize(self.event_from("new-message", guid="FAKE-PHOTO", dateCreated=(NOW + 59) * 1000))
        photo = type(msg)(**{**msg.__dict__, "attachments": 1})
        self.assertEqual(self.inbox.enqueue(photo), "held")
        seen = []
        self.inbox.drain(SimpleNamespace(handle=lambda m, **kw: seen.append(m) or "proposed"))
        self.assertEqual((seen, self.row("FAKE-PHOTO")[1]), ([], inbox_mod.HELD_LATE))
        self.assertEqual(json.loads(self.row("FAKE-PHOTO")[2])["attachments"], 1)


def _hours():
    return _req((DESC, {"id": "photo-product-001", "description": "Picked this week."}))


if __name__ == "__main__":
    unittest.main()
