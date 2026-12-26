"""AGE-8149: a process that shut itself in (hass/confine.py), and the console's server started for real. Invented files in a temporary folder.
Run: python3 -B -m unittest hass.tests.test_confine

Believable bugs caught: a console that can read the till's keys, send something out, or have a program started by the service manager; a rule that holds for one thread only; a server that goes on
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
ISOLATED = mock.patch.object(sys, "flags", mock.Mock(isolated=1))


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
            other = free_port()
            outside = socket.socket(socket.AF_UNIX)
            self.addCleanup(outside.close)
            outside.bind(str(base / "manager"))   # like the one of the service manager
            outside.listen()
            system = [path for path in {os.path.realpath(p) for p in (*console_server.SYSTEM, sys.prefix, sys.base_prefix)} if Path(path).exists()]   # else a refusal can be about a file of Python's own
            child = textwrap.dedent(f"""
                import ctypes, json, os, signal, socket, subprocess, sys, threading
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
                    tried("answer on the open port", answer)
                    tried("NOT write code", lambda: write("/code/file"))
                    tried("NOT list keys", lambda: os.listdir(base + "/keys"))
                    tried("NOT read keys by a link", lambda: open(base + "/mine/way-out").read())
                    tried("NOT move keys here", lambda: os.rename(base + "/keys/file", base + "/mine/key"))
                    reach()
                def by_file():
                    with socket.socket(socket.AF_UNIX) as one: one.connect(base + "/manager")
                def reach():
                    tried("NOT read keys", lambda: open(base + "/keys/file").read())
                    tried("NOT listen elsewhere", lambda: socket.create_server(("127.0.0.1", {other})).close())
                    tried("NOT connect", lambda: socket.create_connection(("127.0.0.1", {open_door.getsockname()[1]}), 5).close())
                    tried("NOT connect to a socket file", by_file)
                    tried("NOT open one for UDP", lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).close())
                    tried("NOT send by an old one", lambda: loose.sendto(b"x", ("127.0.0.1", 9)))
                    tried("NOT send by an old one, the long way", lambda: loose.sendmsg([b"x"], [], 0, ("127.0.0.1", 9)))
                    tried("NOT signal", lambda: os.kill(os.getppid(), 0))
                    tried("NOT run", lambda: subprocess.run(["/bin/true"]))
                    libc = ctypes.CDLL(None, use_errno=True)
                    ring = libc.syscall(425, 1, ctypes.create_string_buffer(120))
                    seen[threading.current_thread().name + " ring"] = ctypes.get_errno() if ring < 0 else "open"
                    if ring >= 0: os.close(ring)
                def answer():
                    away, _ = door.accept()
                    with away: away.sendall(b"hello")
                door, loose = socket.create_server(("127.0.0.1", 0)), socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                visitors = [socket.create_connection(door.getsockname(), 5) for _ in range(2)]
                before = threading.Thread(target=reach, name="before"); before.start(); before.join()
                confine.shut_in({system!r} + [base + "/code"], [base + "/mine"])
                all_of_it()
                late = threading.Thread(target=all_of_it, name="late"); late.start(); late.join()
                assert [one.recv(9) for one in visitors] == [b"hello"] * 2
                print(json.dumps(seen))
            """)
            ran = subprocess.run([sys.executable, "-B", "-"], input=child, capture_output=True, text=True, timeout=60)
            self.assertEqual(ran.returncode, 0, ran.stderr[-2000:])
            seen = json.loads(ran.stdout)
            self.assertEqual([seen.pop(f"{who} ring") for who in ("MainThread", "late")], [38, 38])   # "no such call"
            seen.pop("before ring")   # some machines have it switched off anyway
            before = {what: seen.pop(what) for what in list(seen) if what.startswith("before")}
            self.assertEqual((len(before), set(before.values())), (9, {"yes"}), before)   # it was the shutting in
            self.assertEqual(len(seen), 36)
            self.assertEqual({what for what, got in seen.items() if (got == "no") != ("NOT" in what)}, set(), seen)
            self.assertEqual((base / "keys" / "file").read_text(), "canary")

    def test_a_kernel_that_cannot(self):
        with mock.patch.object(confine, "_call", return_value=confine.VERSION - 1), self.assertRaises(confine.Unconfined):
            confine.shut_in([], [])
        with mock.patch.object(confine, "CREATE", 100_000), self.assertRaises(confine.Unconfined):   # no such call
            confine.shut_in([], [])
        with mock.patch("platform.machine", return_value="aarch64"), self.assertRaises(confine.Unconfined):   # there the numbers mean other calls
            confine.shut_in([], [])

    def test_a_thread_or_a_link_and_it_refuses(self):
        """In a process of its own: were it not to refuse, this one would be shut in."""
        with TemporaryDirectory() as made:
            base = Path(made).resolve()
            (base / "real" / "in").mkdir(parents=True)
            (base / "real" / "in" / "file").write_text("x")
            (base / "link").symlink_to(base / "real")
            links = [str(base / "link" / part) for part in ("", "in", "in/file")]   # as the last part, and as a folder on the way
            for read, write, wait in [([p], [], 0) for p in links] + [([], [p], 0) for p in links] + [([], [], 5)]:
                child = (f"import sys, threading, time; sys.path.insert(0, {str(ROOT)!r})\nfrom hass import confine\nthreading.Thread(target=time.sleep, args=({wait},), daemon=True).start()\n"
                         f"time.sleep(0.5)\ntry: confine.shut_in({read!r}, {write!r})\nexcept confine.Unconfined as exc: print(exc)")
                ran = subprocess.run([sys.executable, "-B", "-"], input=child, capture_output=True, text=True, timeout=60)
                self.assertIn("a link" if read or write else "a thread", ran.stdout, ran.stderr[-500:])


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
        start = self.state.parent / "start.py"   # -I leaves PYTHONPATH out, as it should; CI has the libraries there, so the test adds them itself
        start.write_text("import os, runpy, sys\nsys.path += [p for p in os.environ.get('PYTHONPATH', '').split(os.pathsep) if p]\n"
                         f"runpy.run_path({str(ROOT / 'hass' / 'console_server.py')!r}, run_name='__main__')\n")
        self.addCleanup(start.unlink)
        command = [sys.executable, "-I", "-B", str(start), "serve", "--host", self.host_json(port)]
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
                self.assertIn("Seccomp:\t2", status)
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
        with mock.patch.object(confine, "shut_in", side_effect=confine.Unconfined(0, "x")) as asked, mock.patch("builtins.print"), mock.patch.dict(os.environ), ISOLATED:
            console_server.main(["serve", "--host", self.host_json(free_port())])
        (read, write), state = asked.call_args[0], self.state.resolve()
        self.assertEqual([Path(p).resolve() for p in write], [state / "console"])
        inside = {Path(p).resolve() for p in read if Path(p).resolve().is_relative_to(state)}
        self.assertEqual(inside, {state / "config.json", state / "clover" / "cache.sqlite3"})
        for path in read:
            self.assertFalse(state.is_relative_to(Path(path).resolve()), path)
        self.assertFalse({"/etc", "/", str(Path.home())} & set(map(str, read)))

    def test_it_does_not_start_when_it_cannot_shut_itself_in(self):
        with mock.patch.object(confine, "shut_in", side_effect=confine.Unconfined(0, "x")), mock.patch.object(console_server, "Server") as server, mock.patch("builtins.print") as out, ISOLATED:
            self.assertEqual(console_server.main(["serve", "--host", self.host_json(free_port())]), 2)
        self.assertEqual(json.loads(out.call_args[0][0]), {"result": "unconfined", "why": "Unconfined"})
        self.assertEqual((server.return_value.serve_forever.called, server.return_value.server_close.called), (False, True))

    def test_only_python_alone(self):
        """Without -I a file in this user's own folders could be taken for one of Python's, and be read before the shutting in."""
        ran = subprocess.run([sys.executable, "-B", str(ROOT / "hass" / "console_server.py"), "serve", "--host", self.host_json(free_port())], capture_output=True, text=True, timeout=60)
        self.assertEqual((ran.returncode, json.loads(ran.stdout)["result"]), (2, "unconfined"), ran.stderr[-500:])


if __name__ == "__main__":
    unittest.main()
