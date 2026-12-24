"""AGE-8149: a process that shut itself in (hass/confine.py), and the console's server started for real. Invented files in a temporary folder.
Run: python3 -B -m unittest hass.tests.test_confine

Believable bugs caught: a console that can read the till's keys, or send something out; a rule that holds for one thread only; a server that goes on
when the kernel can't shut it in; one that is shut in so well that it can't sign anybody in.
"""
import json
import os
import socket
import subprocess
import sys
import textwrap
import time
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
from urllib.parse import urlencode
import http.client

from hass import confine, console_server, console_store
from hass.tests.owner_dashboard_fixtures import IDENTITY
from hass.tests import test_console_server as fixture

ROOT = Path(__file__).resolve().parents[2]


def free_port():
    with closing(socket.create_server(("127.0.0.1", 0))) as one:
        return one.getsockname()[1]


class ShutIn(unittest.TestCase):
    def test_what_it_can_still_do(self):
        """In a process of its own, because it is for good. Tried in the thread that asked for it and in one that came later."""
        with TemporaryDirectory() as made, closing(socket.create_server(("127.0.0.1", 0))) as open_door:
            base = Path(made).resolve()
            for name in ("mine", "code", "keys"):
                (base / name).mkdir()
                (base / name / "file").write_text("canary")
            (base / "mine" / "way-out").symlink_to(base / "keys" / "file")
            port, other = free_port(), free_port()
            system = [path for path in {*console_server.SYSTEM, sys.prefix, sys.base_prefix} if Path(path).exists()]   # else a refusal can be about a file of Python's own
            child = textwrap.dedent(f"""
                import json, os, socket, subprocess, sys, threading
                sys.path.insert(0, {str(ROOT)!r})
                from hass import confine
                base, seen = {str(base)!r}, {{}}
                def tried(what, do):
                    try: do()
                    except PermissionError: seen[threading.current_thread().name + " " + what] = "no"
                    else: seen[threading.current_thread().name + " " + what] = "yes"
                def write(path):
                    with open(base + path, "w") as fh: fh.write("new")
                def all_of_it():
                    tried("read mine", lambda: open(base + "/mine/file").read())
                    tried("write mine", lambda: write("/mine/new"))
                    tried("take mine away", lambda: os.unlink(base + "/mine/new"))
                    tried("read code", lambda: open(base + "/code/file").read())
                    tried("listen", lambda: socket.create_server(("127.0.0.1", {port})).close())
                    tried("NOT write code", lambda: write("/code/file"))
                    tried("NOT read keys", lambda: open(base + "/keys/file").read())
                    tried("NOT list keys", lambda: os.listdir(base + "/keys"))
                    tried("NOT read keys by a link", lambda: open(base + "/mine/way-out").read())
                    tried("NOT move keys here", lambda: os.rename(base + "/keys/file", base + "/mine/key"))
                    tried("NOT listen elsewhere", lambda: socket.create_server(("127.0.0.1", {other})).close())
                    tried("NOT connect", lambda: socket.create_connection(("127.0.0.1", {open_door.getsockname()[1]}), 5).close())
                    tried("NOT run", lambda: subprocess.run(["/bin/true"]))
                def reach():
                    tried("NOT read keys", lambda: open(base + "/keys/file").read())
                    tried("NOT listen elsewhere", lambda: socket.create_server(("127.0.0.1", {other})).close())
                    tried("NOT connect", lambda: socket.create_connection(("127.0.0.1", {open_door.getsockname()[1]}), 5).close())
                    tried("NOT run", lambda: subprocess.run(["/bin/true"]))
                before = threading.Thread(target=reach, name="before"); before.start(); before.join()
                confine.shut_in({system!r} + [base + "/code"], [base + "/mine"], {port})
                all_of_it()
                late = threading.Thread(target=all_of_it, name="late"); late.start(); late.join()
                print(json.dumps(seen))
            """)
            ran = subprocess.run([sys.executable, "-B", "-"], input=child, capture_output=True, text=True, timeout=60)
            self.assertEqual(ran.returncode, 0, ran.stderr[-2000:])
            seen = json.loads(ran.stdout)
            self.assertEqual([seen.pop(f"before NOT {what}") for what in ("read keys", "listen elsewhere", "connect", "run")], ["yes"] * 4)   # it was the shutting in
            self.assertEqual(len(seen), 26)
            self.assertEqual({what for what, got in seen.items() if (got == "no") != ("NOT" in what)}, set(), seen)
            self.assertEqual((base / "keys" / "file").read_text(), "canary")

    def test_a_kernel_that_cannot(self):
        with mock.patch.object(confine, "_call", return_value=confine.VERSION - 1), self.assertRaises(confine.Unconfined):
            confine.shut_in([], [], 1)
        with mock.patch.object(confine, "CREATE", 100_000), self.assertRaises(confine.Unconfined):   # no such call
            confine.shut_in([], [], 1)


class TheRealServer(fixture.Case):
    def host_json(self, port):
        self.set({**fixture.BLOCK, "port": port})
        path = self.state.parent / "host-console.json"
        clover = {"environment": IDENTITY.environment, "merchantId": IDENTITY.merchant_id, "tokenFile": "/nonexistent/token", "writeMode": "dry-run"}
        path.write_text(json.dumps({"state": str(self.state), "secretFile": "/nonexistent/secret", "approvals": "hold", "runtimeCommit": "0" * 40, "listen": "127.0.0.1:8080",
                                    "allowedPeers": [], "interpreter": {"url": "http://127.0.0.1:11434", "model": "m"}, "clover": clover}))
        path.chmod(0o600)
        self.addCleanup(path.unlink)
        return str(path)

    def test_it_signs_in_shows_the_till_and_texts_from_inside(self):
        port = free_port()
        command = [sys.executable, "-B", str(ROOT / "hass" / "console_server.py"), "serve", "--host", self.host_json(port)]
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as run:
            try:
                def ask(method, path, headers=(), **form):
                    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=20)) as conn:
                        conn.request(method, path, urlencode(form) or None, {"Host": fixture.HOST, **(fixture.FORM if form else {}), **dict(headers)})
                        got = conn.getresponse()
                        return got.status, got.msg, got.read()
                deadline = time.monotonic() + 60
                while run.poll() is None and time.monotonic() < deadline:
                    try:
                        self.assertEqual(ask("GET", "/admin/sign-in")[0], 200)
                        break
                    except ConnectionError:
                        time.sleep(0.1)
                self.assertIsNone(run.poll())
                status = Path(f"/proc/{run.pid}/status").read_text()
                self.assertIn("NoNewPrivs:\t1", status)
                link = console_store.Store(self.state).new_link(fixture.MIKE, fixture.conversation.datetime.now(fixture.conversation.timezone.utc))
                cookies = fixture.OverTheSocket.cookies(ask("POST", "/admin/sign-in", t=link))
                for path in ("/admin/", "/admin/inventory", "/admin/sells", "/admin/account"):
                    self.assertEqual(ask("GET", path, cookies)[0], 200, path)
                self.assertEqual(ask("POST", "/admin/new-password", cookies, password=fixture.PASSWORD)[0], 303)
                [text] = (self.state / "console").glob("text-*.json")
                self.assertIn("just changed", text.read_text())
                self.assertIsNone(run.poll())
                # The settings become a new file, as `out` and `off` make it. It can't read that one: it refuses, ends, and a new start reads it.
                new = self.state / "config.new"
                new.write_bytes((self.state / "config.json").read_bytes())
                os.replace(new, self.state / "config.json")
                out, errors = run.communicate(timeout=30)
                self.assertEqual((run.returncode, json.loads(out)), (3, {"result": "replaced"}))
            finally:
                run.kill()
        self.assertNotIn("Error", errors)

    def test_what_it_may_touch(self):
        """The settings and the till data to read, its own folder to write. Not the folder they are in, where the chats and the prepared changes are."""
        with mock.patch.object(confine, "shut_in", side_effect=confine.Unconfined(0, "x")) as asked, mock.patch("builtins.print"), mock.patch.dict(os.environ):
            console_server.main(["serve", "--host", self.host_json(free_port())])
        (read, write, _), state = asked.call_args[0], self.state.resolve()
        self.assertEqual([Path(p).resolve() for p in write], [state / "console"])
        inside = {Path(p).resolve() for p in read if Path(p).resolve().is_relative_to(state)}
        self.assertEqual(inside, {state / "config.json", state / "clover" / "cache.sqlite3"})
        for path in read:
            self.assertFalse(state.is_relative_to(Path(path).resolve()), path)

    def test_it_does_not_start_when_it_cannot_shut_itself_in(self):
        with mock.patch.object(confine, "shut_in", side_effect=confine.Unconfined(0, "x")), mock.patch.object(console_server, "Server") as server, mock.patch("builtins.print") as out:
            self.assertEqual(console_server.main(["serve", "--host", self.host_json(free_port())]), 2)
        self.assertEqual((json.loads(out.call_args[0][0]), server.called), ({"result": "unconfined", "why": "Unconfined"}, False))


if __name__ == "__main__":
    unittest.main()
