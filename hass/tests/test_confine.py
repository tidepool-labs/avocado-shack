"""AGE-8149: a process that shut itself in (hass/confine.py), and the console's server started for real. Invented files in a temporary folder.
Run: python3 -B -m unittest hass.tests.test_confine

Believable bugs caught: a console that can read the till's keys, send something out, or have a program started by the service manager; a rule that holds for one thread only; a server that goes on
when the kernel can't shut it in; one that inherits a file, can change its metadata, get a descriptor from a Unix stream, or start a process;
one that is shut in so well that it can't sign anybody in, or that opens the peer table before closing what it inherited.
A holder that gives up its port on an edit or can read the state folder after it shuts in; a server that starts without a holder or shares visitors with another server.
A server that can still read Hass's live till cache, can write its copy, or needs a restart on the first copy or its replacement.
"""
import array
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import textwrap
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError as StillWaiting
from contextlib import ExitStack, closing, contextmanager, nullcontext, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlencode
import http.client

from hass import confine, console_server, console_store
from hass.clover import cache, console_copy
from hass.owner_dashboard import display, signin, views
from hass.tests.owner_dashboard_fixtures import IDENTITY, OTHER_STORE, item
from hass.tests import test_console_server as fixture

ROOT = Path(__file__).resolve().parents[2]
ISOLATED = mock.patch.object(sys, "flags", SimpleNamespace(**{n: getattr(sys.flags, n) for n in dir(sys.flags) if not n.startswith("_")} | {"isolated": 1}))


def free_port():
    with closing(socket.create_server(("127.0.0.1", 0))) as one:
        return one.getsockname()[1]


def script(path, source):
    path.write_text(f"import sys\nsys.path.insert(0, {str(ROOT)!r})\n" + textwrap.dedent(source))
    return str(path)


class ShutIn(unittest.TestCase):
    def test_what_it_can_still_do(self):
        """In a process of its own, because it is for good. Tried in the thread that asked for it and in one that came later."""
        with TemporaryDirectory() as made, closing(socket.create_server(("127.0.0.1", 0))) as open_door, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sink:
            sink.bind(("127.0.0.1", 0))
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
            child = textwrap.dedent(f"""
                import ctypes, json, os, socket, subprocess, threading, time
                from hass import confine
                base, seen = {str(base)!r}, {{}}
                parent = os.getppid()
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
                    tried("NOT send by an old one", lambda: loose.sendto(b"x", {sink.getsockname()!r}))
                    tried("NOT send by an old one, the long way", lambda: loose.sendmsg([b"x"], [], 0, {sink.getsockname()!r}))
                    tried("NOT signal", lambda: os.kill(parent, 0))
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
                deadline = time.monotonic() + 5
                while len(os.listdir('/proc/self/task')) != 1 and time.monotonic() < deadline: time.sleep(0.01)
                confine.shut_in([base + "/code"], [base + "/mine"])
                all_of_it()
                late = threading.Thread(target=all_of_it, name="late"); late.start(); late.join()
                assert [one.recv(9) for one in visitors] == [b"hello"] * 2
                print(json.dumps(seen))
            """)
            ran = subprocess.run([sys.executable, "-B", script(base / "child.py", child)], capture_output=True, text=True, timeout=60)
            self.assertEqual(ran.returncode, 0, ran.stderr[-2000:])
            seen = json.loads(ran.stdout)
            self.assertEqual([seen.pop(f"{who} ring") for who in ("MainThread", "late")], [38, 38])   # "no such call"
            seen.pop("before ring")   # some machines have it switched off anyway
            before = {what: seen.pop(what) for what in list(seen) if what.startswith("before")}
            self.assertEqual((len(before), set(before.values())), (9, {"yes"}), before)   # it was the shutting in
            self.assertEqual(len(seen), 36)
            self.assertEqual({what for what, got in seen.items() if (got == "no") != ("NOT" in what)}, set(), seen)
            self.assertEqual((base / "keys" / "file").read_text(), "canary")

    def test_calls_left_out_of_the_old_filter(self):
        with TemporaryDirectory() as made:
            path = Path(made) / "outside"
            path.write_text("canary")
            child = f"""
                import ctypes, errno, fcntl, mmap, os, socket, struct, threading
                from hass import confine

                libc = ctypes.CDLL(None, use_errno=True)
                libc.syscall.restype = ctypes.c_long
                path = {str(path)!r}
                q = str(os.getpid()).encode() + b'-hass-confine'
                uid, gid = os.getuid(), os.getgid()
                a, b = socket.socketpair()
                a.setblocking(False)
                fields = struct.pack('i', b.fileno())

                def call(n, *args):
                    got = libc.syscall(n, *args)
                    if got < 0: raise OSError(ctypes.get_errno(), 'syscall ' + str(n))
                    return got

                def child(n, *args):
                    pid = call(n, *args)
                    if not pid: os._exit(0)
                    try: os.waitpid(pid, 0x40000000)
                    except PermissionError: raise AssertionError('a process started') from None

                def recv_rights():
                    _, rights, _, _ = a.recvmsg(1, socket.CMSG_SPACE(len(fields)))
                    [(level, kind, data)] = rights
                    assert (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS)
                    os.close(struct.unpack('i', data)[0])

                def exec_map():
                    mmap.mmap(-1, 4096, prot=mmap.PROT_READ | mmap.PROT_EXEC).close()

                def protect():
                    with mmap.mmap(-1, 4096) as page:
                        at = ctypes.c_void_p(ctypes.addressof(ctypes.c_char.from_buffer(page)))
                        call(10, at, ctypes.c_size_t(4096), mmap.PROT_READ | mmap.PROT_EXEC)

                def ipc(create, remove, *args):
                    ident = call(create, *args)
                    call(remove, ident, 0, 0, 0)   # command 0 is IPC_RMID

                def mq():
                    os.close(call(240, q, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600, 0))
                    call(241, q)

                def probe(refused):
                    for label, act in (
                        ('mode', lambda: os.chmod(path, 0o600)), ('owner', lambda: os.chown(path, uid, gid)),
                        ('times', lambda: os.utime(path, (123, 123))), ('attribute', lambda: os.setxattr(path, 'user.canary', b'x')),
                        ('shared memory', lambda: ipc(29, 31, 0, 4096, 0o600)), ('semaphore', lambda: ipc(64, 66, 0, 1, 0o600)),
                        ('message', lambda: ipc(68, 71, 0, 0o600)), ('queue', mq), ('fork', lambda: child(57)),
                        ('clone without THREAD', lambda: child(56, ctypes.c_ulong(0), 0, 0, 0, 0)),
                        ('sendmsg', lambda: b.sendmsg([b'x'], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, fields)])), ('recvmsg', recv_rights),
                        ('fcntl', lambda: os.close(fcntl.fcntl(a, fcntl.F_DUPFD, 0))), ('ioctl', lambda: fcntl.ioctl(a, 0x541b, bytes(4))),
                        ('prctl', lambda: call(157, 3, 0, 0, 0, 0)), ('mmap executable', exec_map), ('mprotect executable', protect),
                    ):
                        try: act()
                        except OSError as exc:
                            assert refused and exc.errno == errno.EPERM, (label, refused, exc)
                        else:
                            assert not refused, label

                probe(False)
                confine.shut_in([], [])
                probe(True)
                # No CLONE_SIGHAND, so even without the filter this can't start a thread. The obsolete bit must be refused by the filter.
                try: call(56, ctypes.c_ulong(0x10000 | 0x400000), 0, 0, 0, 0)
                except OSError as exc: assert exc.errno == errno.EPERM, exc
                else: raise AssertionError('clone with CLONE_DETACHED')
                # A thread assertion must fail this process, not just print a warning.
                threading.excepthook = lambda _: os._exit(1)
                late = threading.Thread(target=probe, args=(True,)); late.start(); late.join()
            """
            ran = subprocess.run([sys.executable, "-B", script(Path(made) / "child.py", child)], capture_output=True, text=True, timeout=60)
            self.assertEqual(ran.returncode, 0, ran.stderr)

    def test_a_kernel_that_cannot(self):
        with mock.patch.object(confine, "_call", return_value=confine.VERSION - 1), self.assertRaises(confine.Unconfined):
            confine.shut_in([], [])
        with mock.patch.object(confine, "CREATE", 100_000), self.assertRaises(confine.Unconfined):   # no such call
            confine.shut_in([], [])
        with mock.patch("platform.machine", return_value="aarch64"), self.assertRaises(confine.Unconfined):   # there the numbers mean other calls
            confine.shut_in([], [])
        fake = mock.mock_open(read_data="00400000\n")   # the kernel would give read mappings execute rights
        with mock.patch.object(confine, "_call", side_effect=[confine.VERSION, AssertionError("got past the check")]), mock.patch("builtins.open", fake), \
                self.assertRaisesRegex(confine.Unconfined, "reads would also be executable"):
            confine.shut_in([], [])
        fake.assert_called_once_with("/proc/self/personality")

    def test_a_thread_or_a_link_and_it_refuses(self):
        """In a process of its own: were it not to refuse, this one would be shut in."""
        with TemporaryDirectory() as made:
            base = Path(made).resolve()
            (base / "real" / "in").mkdir(parents=True)
            (base / "real" / "in" / "file").write_text("x")
            (base / "link").symlink_to(base / "real")
            links = [str(base / "link" / part) for part in ("", "in", "in/file")]   # as the last part, and as a folder on the way
            for read, write, wait in [([p], [], 0) for p in links] + [([], [p], 0) for p in links] + [([], [], 5)]:
                child = (f"import threading, time\nfrom hass import confine\nthreading.Thread(target=time.sleep, args=({wait},), daemon=True).start()\n"
                         f"time.sleep(0.5)\ntry: confine.shut_in({read!r}, {write!r})\nexcept confine.Unconfined as exc: print(exc)")
                ran = subprocess.run([sys.executable, "-B", script(base / "child.py", child)], capture_output=True, text=True, timeout=60)
                self.assertIn("a link" if read or write else "a thread", ran.stdout, ran.stderr[-500:])


class TheRealServer(fixture.Case):
    def host_json(self, port):
        self.set({**fixture.BLOCK, "port": port})
        path = self.state.parent / "host-console.json"
        clover = {"environment": IDENTITY.environment, "merchantId": IDENTITY.merchant_id, "tokenFile": "/nonexistent/token", "writeMode": "dry-run"}
        path.write_text(json.dumps({"state": str(self.state), "secretFile": "/nonexistent/secret", "approvals": "hold", "runtimeCommit": "0" * 40, "listen": "127.0.0.1:8080",
                                    "allowedPeers": [], "interpreter": {"url": "http://127.0.0.1:11434", "model": "m"}, "clover": clover}))
        path.chmod(0o600)
        self.addCleanup(path.unlink, missing_ok=True)
        return str(path)

    def starter(self, name, before=""):
        """A file that runs console_server.py's main. -I leaves PYTHONPATH out. CI's library path is added explicitly, without making it a read rule."""
        source = "import os\nsys.path += [p for p in os.environ.get('PYTHONPATH', '').split(os.pathsep) if p]\n"
        return script(self.state.parent / name, source + textwrap.dedent(before) + "\nfrom hass import console_server\nsys.exit(console_server.main())\n")

    @contextmanager
    def running(self, port, *, before="", stderr=subprocess.PIPE, pass_fds=(), holder=True):
        start = self.starter("start.py", before)
        with console_server._bound(port) if holder else nullcontext(), \
                subprocess.Popen([sys.executable, "-I", "-B", start, "serve", "--host", self.host_json(port)], stdout=subprocess.PIPE, stderr=stderr, text=True, pass_fds=pass_fds) as run:
            try:
                yield run
            finally:
                run.kill()

    @staticmethod
    def ask(port, method, path, headers=(), **form):
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=20)) as conn:
            conn.request(method, path, urlencode(form) or None, {"Host": fixture.HOST, **(fixture.FORM if form else {}), **dict(headers)})
            got = conn.getresponse()
            return got.status, got.msg, got.read()

    def ready(self, run, port):
        deadline = time.monotonic() + 15
        while run.poll() is None and time.monotonic() < deadline:
            try:
                self.assertEqual(self.ask(port, "GET", "/admin/sign-in")[0], 200)
                status = Path(f"/proc/{run.pid}/status").read_text()
                self.assertIn("NoNewPrivs:\t1", status)
                self.assertIn("Seccomp:\t2", status)
                return
            except ConnectionError:
                time.sleep(0.05)
        if run.poll() is None:
            run.kill()
        self.fail(run.communicate(timeout=10))

    def test_missing_door_and_taken_port_are_reported(self):
        port = free_port()
        with self.running(port, holder=False) as run:
            out, errors = run.communicate(timeout=10)
            self.assertEqual((run.returncode, json.loads(out)), (1, {"result": "door", "why": "holder missing"}), errors)
        with socket.socket() as other:
            other.bind(("127.0.0.1", port))
            with self.running(port, holder=False) as run:
                out, errors = run.communicate(timeout=10)
                self.assertEqual((run.returncode, json.loads(out)), (1, {"result": "door", "why": "port taken"}), errors)
            run = subprocess.run(self.hold_command(self.host_json(port)), capture_output=True, text=True, timeout=10)
            self.assertEqual((run.returncode, json.loads(run.stdout)), (1, {"result": "door", "why": "port taken"}), run.stderr)

    def hold_command(self, host):
        return [sys.executable, "-I", "-B", self.starter("door.py"), "hold", "--host", host]

    def test_holder_notifies_only_after_shutting_itself_in(self):
        order = mock.Mock()
        for why in (None, confine.Unconfined(0, "canary")):
            with self.subTest(why=why), console_server._bound(0) as door, mock.patch.object(console_server, "_bound", return_value=door), \
                    mock.patch.dict(os.environ, NOTIFY_SOCKET="@canary"), mock.patch.object(socket, "socket") as make, \
                    mock.patch.object(confine, "close_extra"), mock.patch.object(confine, "shut_in", side_effect=why) as shut, \
                    mock.patch.object(signal, "pause") as wait:
                notice = make.return_value.__enter__.return_value
                order.reset_mock()
                for name, action in (("connect", notice.connect), ("shut_in", shut), ("send", notice.sendall), ("wait", wait)):
                    order.attach_mock(action, name)
                if why is None:
                    console_server._hold(12346)
                else:
                    with self.assertRaises(confine.Unconfined):
                        console_server._hold(12346)
                calls = [mock.call.connect("\0canary"), mock.call.shut_in([], [])]
                if why is None:
                    calls.extend((mock.call.send(b"READY=1"), mock.call.wait()))
                self.assertEqual(order.mock_calls, calls)

    @contextmanager
    def holding(self, path, port, *, pass_fds=()):
        with subprocess.Popen(self.hold_command(path), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, pass_fds=pass_fds) as door:
            try:
                deadline = time.monotonic() + 10
                while door.poll() is None and time.monotonic() < deadline:
                    with console_server._bound(port) as trying:
                        if console_server._at_the_port(trying)[0]:
                            status = Path(f"/proc/{door.pid}/status").read_text()
                            if "NoNewPrivs:\t1" in status and "Seccomp:\t2" in status:
                                break
                    time.sleep(0.05)
                else:
                    door.kill()
                    self.fail(door.communicate(timeout=5))
                yield door
            finally:
                door.kill()

    def test_holder_needs_only_the_port_and_keeps_it_when_settings_are_replaced(self):
        port, new_port = free_port(), free_port()
        while port == new_port:
            new_port = free_port()
        path = self.state.parent / "minimal-host.json"
        path.write_text(json.dumps({"state": str(self.state)}))
        path.chmod(0o600)
        canary = self.state.parent / "inherited-holder"
        canary.touch()
        self.set({"on": False, "port": port, "site": 1, "people": None}, ownerChats=None)
        with canary.open() as inherited, self.holding(str(path), port, pass_fds=(inherited.fileno(),)) as door:
            self.assertNotEqual(Path(f"/proc/{door.pid}/fd/{inherited.fileno()}").resolve(), canary)
            # off writes with replacement, not in place. Same port, still held by the same process.
            replace = console_server.editor._write_json
            replace(self.state / "config.json", {"settings": {"console": {"port": port, "on": False}}})
            time.sleep(0.65)
            self.assertIsNone(door.poll())
            with self.assertRaises(OSError), socket.socket() as other:
                other.bind(("127.0.0.1", port))
            replace(self.state / "config.json", {"settings": {"console": {"port": new_port, "on": False}}})
            time.sleep(0.65)
            self.assertIsNone(door.poll())
            with self.assertRaises(OSError), socket.socket() as other:
                other.bind(("127.0.0.1", port))
            with self.assertRaises(ConnectionRefusedError):
                socket.create_connection(("127.0.0.1", port), 2).close()
            with socket.socket() as other:
                other.bind(("127.0.0.1", new_port))
            door.terminate()
            self.assertEqual(door.wait(timeout=5), -signal.SIGTERM)
        with socket.socket() as other:
            other.bind(("127.0.0.1", port))
        with self.holding(str(path), new_port):
            pass

    def test_second_server_is_refused_and_a_running_server_outlasts_the_holder(self):
        port = free_port()
        with self.holding(self.host_json(port), port) as door, self.running(port, holder=False) as first:
            self.ready(first, port)
            with self.running(port, holder=False) as second:
                out, errors = second.communicate(timeout=10)
                self.assertEqual((second.returncode, json.loads(out)), (1, {"result": "door", "why": "server already running"}), errors)
            door.terminate()
            self.assertEqual(door.wait(timeout=5), -signal.SIGTERM)
            self.assertEqual(self.ask(port, "GET", "/admin/sign-in")[0], 200)

    def test_it_signs_in_shows_the_till_and_texts_from_inside(self):
        port = free_port()
        with self.running(port) as run:
            self.ready(run, port)
            now = datetime.now(timezone.utc)
            link = console_store.Store(self.state).new_link(fixture.MIKE, now)
            ask = lambda method, path, headers=(), **form: self.ask(port, method, "/admin" + path, headers, **form)
            cookies = fixture.OverTheSocket.cookies
            invited = ask("POST", "/sign-in", t=link)
            self.assertEqual((invited[0], invited[1]["Location"]), (303, "account"))
            session = cookies(invited)
            home = ask("GET", "/", session)
            self.assertEqual(home[0], 200)
            self.assertIn(b"last good read", home[2])
            stock = ask("GET", "/inventory", session)
            self.assertEqual(stock[0], 200)
            self.assertIn(b"Fixture Zero", stock[2])
            for path in ("/sells", "/account"):
                self.assertEqual(ask("GET", path, session)[0], 200, path)
            saved = ask("POST", "/new-password", session, password=fixture.PASSWORD)
            self.assertEqual((saved[0], saved[1]["Location"]), (303, "account"))
            paid = ask("POST", "/password", name="Mike", password=fixture.PASSWORD)
            self.assertEqual((paid[0], paid[1]["Location"]), (303, "code"))
            texts = [json.loads(p.read_text()) for p in (self.state / "console").glob("text-*.json")]
            self.assertIn(signin.PASSWORD_TEXT, [text["words"] for text in texts])
            [code] = [m[1] for text in texts if (m := re.search(r"Your code .* is ([0-9]{6})\.", text["words"])) and text["chat"] == fixture.MIKE]
            signed = ask("POST", "/code", cookies(paid), code=code)
            self.assertEqual((signed[0], signed[1]["Location"]), (303, "./"))
            session = cookies(signed)
            phone = fixture.Phone()

            def challenge(page):
                found = re.search(rb'data-challenge="([^"]+)"', page[2])
                assert found is not None
                return signin._unb64(found[1].decode())

            add = phone.make(challenge(ask("GET", "/account", session)))
            enroll = ask("POST", "/new-passkey", session, **dict(zip(("client", "data"), map(signin._b64, add))))
            self.assertEqual((enroll[0], enroll[1]["Location"]), (303, "account"))
            answer = phone.answer(challenge(ask("GET", "/sign-in")))
            passed = ask("POST", "/passkey", session, **dict(zip(("id", "client", "data", "signature"), map(signin._b64, answer))))
            self.assertEqual((passed[0], passed[1]["Location"]), (303, "./"))
            self.assertEqual(ask("GET", "/inventory", cookies(passed))[0], 200)

            with ThreadPoolExecutor(max_workers=1) as pool, closing(sqlite3.connect(console_store.path_for(self.state))) as db:
                db.execute("BEGIN EXCLUSIVE")
                waiting = pool.submit(ask, "GET", "/account", session)
                try:
                    with self.assertRaises(StillWaiting):
                        waiting.result(timeout=0.25)
                finally:
                    db.rollback()
                self.assertEqual(waiting.result(timeout=10)[0], 200)

            # New connections, made after ready checked that the server shut itself in. All places have working threads at once.
            with ExitStack() as crowd:
                held = []
                for _ in range(console_server.VISITORS):
                    one = crowd.enter_context(socket.create_connection(("127.0.0.1", port), 5))
                    one.sendall(b"GET /admin/sign-in HTTP/1.0\r\n")   # waiting for the rest of the headers
                    held.append(one)
                deadline = time.monotonic() + 10
                tasks = Path(f"/proc/{run.pid}/task")
                while len(list(tasks.iterdir())) < 1 + 2 * console_server.VISITORS and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertGreaterEqual(len(list(tasks.iterdir())), 1 + 2 * console_server.VISITORS)
                with self.assertRaises(ConnectionError):
                    ask("GET", "/sign-in")
                for one in held:
                    one.sendall(f"Host: {fixture.HOST}\r\n\r\n".encode())
                for one in held:
                    with closing(http.client.HTTPResponse(one)) as response:
                        response.begin()
                        self.assertEqual(response.status, 200)
                        response.read()
            self.ready(run, port)

            new = self.state / "config.new"
            new.write_text("{}")
            os.replace(new, self.state / "config.json")
            out, errors = run.communicate(timeout=30)
            self.assertEqual((run.returncode, json.loads(out)), (3, {"result": "replaced"}))
            self.assertNotIn("Error", errors)

    def test_first_copy_and_replacement_are_seen_without_live_cache_access(self):
        port = free_port()
        path = cache.console_path(self.state)
        path.unlink()
        path.parent.rmdir()   # no folder or copy when serve starts
        source = f"""
            from hass import console_server
            live, folder = {str(cache.path_for(self.state))!r}, {str(path.parent)!r}
            with open(live, 'rb') as fh: assert fh.read(1)
            serve = console_server.Server.serve_forever
            def check(self):
                for file, mode in ((live, 'rb'), (os.path.join(folder, 'canary'), 'wb')):
                    try: open(file, mode).close()
                    except PermissionError: pass
                    else: raise AssertionError((file, mode))
                return serve(self)
            console_server.Server.serve_forever = check
        """
        with self.running(port, before=source) as run:
            self.ready(run, port)
            now = datetime.now(timezone.utc).replace(microsecond=0)
            link = console_store.Store(self.state).new_link(fixture.MIKE, now)
            cookies = fixture.OverTheSocket.cookies(self.ask(port, "POST", "/admin/sign-in", t=link))

            def page(uri="/"):
                status, _, body = self.ask(port, "GET", "/admin" + uri, cookies)
                self.assertEqual(status, 200)
                return body

            def empty():
                self.assertIn(b"Till snapshot: none read yet.", page())
                for name in (b"First copy", b"New copy", b"Another till"):
                    self.assertNotIn(name, page("/inventory"))

            empty()
            first = item("FX-SWAP", "First copy", "9", unit_name="each")
            cache.write_items(self.state, [first], now - timedelta(minutes=60), IDENTITY)
            console_copy.refresh(self.state, wrote=True)
            self.assertIn(b"First copy", page("/inventory"))
            cache.write_items(self.state, [{**first, "name": "New copy", "stock": "1"}], now - timedelta(minutes=45), IDENTITY)
            self.assertIn(b"First copy", page("/inventory"))   # the live pull alone changes nothing for a visitor
            console_copy.refresh(self.state, wrote=True)
            time.sleep(0.6)   # let the check for replaced settings run
            shown = page("/inventory")
            self.assertIn(b"New copy", shown)
            self.assertNotIn(b"First copy", shown)
            sells = page("/sells?period=all")
            self.assertIn(b"New copy", sells)
            self.assertIn(b'<td class="num">8 each</td>', sells)
            cache.record_failure(self.state, "unreachable", now, identity=IDENTITY)
            console_copy.refresh(self.state, wrote=True)
            failed = page()
            self.assertIn(b"the till could not be reached on the last try", failed)
            self.assertIn(display.when(now - timedelta(minutes=45)).encode(), failed)
            cache.write_items(self.state, [item("FX-OTHER", "Another till")], now, OTHER_STORE)
            console_copy.refresh(self.state, wrote=True)
            empty()
            cache.write_items(self.state, [first], now, IDENTITY)
            console_copy.refresh(self.state, wrote=True)
            path.chmod(0o644)
            empty()
            self.assertIsNone(run.poll())

    def test_check_reports_the_copy_not_the_live_file(self):
        host, path = self.host_json(free_port()), cache.console_path(self.state)

        def check(word):
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(console_server.main(["check", "--host", host]), 0)
            self.assertEqual(json.loads(out.getvalue()), {"result": "ok", "people": 2, "copy": word})

        check("ok")
        path.chmod(0o644)
        check("none")
        path.unlink()
        path.symlink_to(cache.path_for(self.state))
        check("none")
        path.unlink()
        check("none")
        path.write_bytes(b"not a database")
        path.chmod(0o600)
        check("none")

    def test_it_closes_inherited_files_and_reads_only_its_parts_of_the_release_and_system(self):
        port, canary = free_port(), self.state.parent / "inherited"
        canary.write_text("canary")
        paths = ("/usr/bin/true", str(ROOT / "docs" / "hass" / "LIMITS.md"), str(canary))
        with canary.open() as fh:
            source = f"""
                import errno, resource
                import cryptography, sysconfig
                from pathlib import Path
                from zoneinfo import TZPATH
                from hass import console_server
                fd = {fh.fileno()}
                os.dup2(fd, 120)
                os.dup2(fd, 3)
                soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
                resource.setrlimit(resource.RLIMIT_NOFILE, (min(64, soft), hard))
                sys.path.append({str(canary.parent)!r})
                paths = {paths!r}
                local = [Path(os.__file__), Path(cryptography.__file__), Path(console_server.__file__)]
                extensions = Path(sysconfig.get_path('stdlib')) / 'lib-dynload'
                extensions = extensions if extensions.is_dir() else sysconfig.get_config_var('DESTSHARED')
                local += [Path(p) / 'America/Los_Angeles' for p in TZPATH if (Path(p) / 'America/Los_Angeles').is_file()]
                with open('/proc/self/maps') as maps:
                    [libc] = {{Path(line.split(maxsplit=5)[-1].strip()) for line in maps if '/libc.so.' in line}}
                local.append(libc)
                for path in paths:
                    with open(path, 'rb') as check: assert check.read(1)
                serve = console_server.Server.serve_forever
                def check(self):
                    for path in local:
                        with open(path, 'rb') as check: assert check.read(1)
                    if extensions and os.path.isdir(extensions): assert os.listdir(extensions)
                    for fd in (3, 120):
                        try: entry = os.fstat(fd)
                        except OSError as exc: assert exc.errno == errno.EBADF
                        else:
                            assert fd == self._peer_table and os.path.samestat(entry, os.stat(console_server.TCP_TABLE)), ('inherited fd', fd)
                    for path in paths:
                        try: open(path, 'rb').close()
                        except PermissionError: pass
                        else: raise AssertionError(path)
                    return serve(self)
                console_server.Server.serve_forever = check
            """
            with self.running(port, before=source, pass_fds=(fh.fileno(),)) as run:
                self.ready(run, port)

    def test_sqlite_can_spill_to_disk_and_handle_full(self):
        port = free_port()
        path = self.state / "console" / "sort.sqlite3"
        path.parent.mkdir(mode=0o700)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE lots(n, body)")
            db.executemany("INSERT INTO lots VALUES (?, zeroblob(1024))", ((n,) for n in range(12000)))
            db.commit()
        path.chmod(0o640)   # SQLite may try to give a new journal this mode despite the umask
        source = f"""
            import sqlite3
            from contextlib import closing
            from hass import console_server
            os.umask(0o077)
            serve = console_server.Server.serve_forever
            def check(self):
                with closing(sqlite3.connect({str(path)!r})) as db:
                    db.execute('PRAGMA temp_store=FILE')
                    db.execute('PRAGMA cache_size=64')
                    with closing(db.execute('SELECT n, body FROM lots ORDER BY n DESC')) as rows:
                        assert next(rows) == (11999, bytes(1024))
                        assert sum(len(body) for _, body in rows) == 11999 * 1024
                    db.execute('UPDATE lots SET n=-1 WHERE n=0')
                    db.commit()
                    pages = db.execute('PRAGMA page_count').fetchone()[0]
                    db.execute(f'PRAGMA max_page_count={{pages}}')
                    try: db.execute('INSERT INTO lots VALUES (0, zeroblob(1000000))')
                    except sqlite3.OperationalError as exc: assert exc.sqlite_errorcode == sqlite3.SQLITE_FULL
                    else: raise AssertionError('not full')
                    assert db.execute('SELECT count(*) FROM lots').fetchone() == (12000,)
                return serve(self)
            console_server.Server.serve_forever = check
        """
        with self.running(port, before=source) as run:
            self.ready(run, port)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT min(n) FROM lots").fetchone(), (-1,))

    def test_sigterm_and_the_journal_stream(self):
        port = free_port()
        source = """
            import errno, fcntl, socket
            from hass import console_server
            stream = socket.socket(fileno=2)
            serve = console_server.Server.serve_forever
            def check(self):
                try:
                    for transfer in (lambda: stream.recvmsg(1, 32), lambda: stream.sendmsg([b'x'])):
                        try: transfer()
                        except PermissionError as exc: assert exc.errno == errno.EPERM
                        else: raise AssertionError('journal ancillary data')
                    assert os.read(2, 1) == b'j'
                    try: fcntl.fcntl(max(self.fileno(), self._peer_table) + 1, fcntl.F_GETFD)
                    except OSError as exc: assert exc.errno == errno.EBADF
                    else: raise AssertionError('journal received a descriptor')
                finally:
                    stream.detach()
                return serve(self)
            console_server.Server.serve_forever = check
        """
        with ExitStack() as both, open(os.devnull, "rb") as canary:
            peer, stderr = [both.enter_context(p) for p in socket.socketpair()]
            peer.settimeout(10)
            peer.sendmsg([b"j"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [canary.fileno()]))])
            with self.running(port, before=source, stderr=stderr.fileno()) as run:
                stderr.close()
                try:
                    self.ready(run, port)
                except AssertionError as exc:
                    self.fail((exc, peer.recv(4096)))
                broken = console_store.path_for(self.state)
                broken.write_bytes(b"not sqlite")
                broken.chmod(0o600)
                got = self.ask(port, "POST", "/admin/password", name="Mike", password="not in the log")
                self.assertEqual((got[0], got[2]), (500, views.FAILED.body))
                run.send_signal(signal.SIGTERM)
                out, _ = run.communicate(timeout=10)
                self.assertEqual((run.returncode, json.loads(out)), (0, {"result": "ok", "people": 2}))
                log = bytearray()
                while True:
                    part, rights, _, _ = peer.recvmsg(4096, 32)
                    self.assertEqual(rights, [])
                    if not part:
                        break
                    log.extend(part)
                self.assertIn(b"hass.console GET /sign-in 200 shown", log)
                self.assertIn(b"hass.console POST /password 500 error", log)
                self.assertNotIn(b"not in the log", log)

    def test_what_it_may_touch(self):
        """Read the settings and the copy folder only; write only to the sign-in folder."""
        order = mock.Mock()
        with console_server._bound(0) as door, mock.patch.object(confine, "shut_in", side_effect=confine.Unconfined(0, "x")) as asked, mock.patch.object(confine, "close_extra") as close, \
                mock.patch.object(console_server.Server, "open_peer_table") as table, mock.patch("builtins.print"), mock.patch.dict(os.environ), ISOLATED:
            for name, action in (("close_extra", close), ("open_peer_table", table), ("shut_in", asked)):
                order.attach_mock(action, name)
            console_server.main(["serve", "--host", self.host_json(door.getsockname()[1])])
        self.assertEqual([call[0] for call in order.mock_calls], ["close_extra", "open_peer_table", "shut_in"])
        (read, write), state = asked.call_args[0], self.state.resolve()
        self.assertEqual([Path(p).resolve() for p in write], [state / "console"])
        inside = {Path(p).resolve() for p in read if Path(p).resolve().is_relative_to(state)}
        self.assertEqual(inside, {state / "config.json", cache.console_path(state).parent})
        for path in read:
            self.assertFalse(state.is_relative_to(Path(path).resolve()), path)
        self.assertNotIn(Path(console_server.TCP_TABLE).resolve(), {Path(p).resolve() for p in read})
        self.assertFalse({"/etc", "/", str(Path.home())} & set(map(str, read)))

    def test_it_stops_if_the_peer_table_cannot_be_opened(self):
        port = free_port()
        real, order = os.open, []

        def open_file(path, flags, *args, **kw):
            if path == console_server.TCP_TABLE:
                self.assertEqual(flags, os.O_RDONLY | os.O_CLOEXEC)
                order.append("open table")
                raise PermissionError("canary")
            return real(path, flags, *args, **kw)

        with console_server._bound(port), mock.patch.object(os, "open", open_file), mock.patch.object(confine, "close_extra", side_effect=lambda *_: order.append("close extra")), \
                mock.patch.object(confine, "shut_in") as shut, mock.patch.object(console_server.Server, "serve_forever") as serve, \
                mock.patch("builtins.print") as out, mock.patch.dict(os.environ), ISOLATED:
            self.assertEqual(console_server.main(["serve", "--host", self.host_json(port)]), 2)
        self.assertEqual((order, json.loads(out.call_args[0][0])), (["close extra", "open table"], {"result": "unconfined", "why": "PermissionError"}))
        shut.assert_not_called()
        serve.assert_not_called()
        with socket.create_server(("127.0.0.1", port)):
            pass   # the failed start closed its listener

    def test_it_does_not_start_when_it_cannot_shut_itself_in(self):
        with mock.patch.object(confine, "shut_in", side_effect=confine.Unconfined(0, "x")), mock.patch.object(confine, "close_extra"), mock.patch.object(console_server, "Server") as server, mock.patch("builtins.print") as out, mock.patch.dict(os.environ), ISOLATED:
            self.assertEqual(console_server.main(["serve", "--host", self.host_json(free_port())]), 2)
        self.assertEqual(json.loads(out.call_args[0][0]), {"result": "unconfined", "why": "Unconfined"})
        self.assertEqual((server.return_value.serve_forever.called, server.return_value.server_close.called), (False, True))

    def test_only_python_alone(self):
        """Without -I a file in this user's own folders could be taken for one of Python's, and be read before the shutting in."""
        ran = subprocess.run([sys.executable, "-B", str(ROOT / "hass" / "console_server.py"), "serve", "--host", self.host_json(free_port())], capture_output=True, text=True, timeout=60)
        self.assertEqual((ran.returncode, json.loads(ran.stdout)["result"]), (2, "unconfined"), ran.stderr[-500:])


if __name__ == "__main__":
    unittest.main()
