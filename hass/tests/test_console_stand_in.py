"""Count what reached the actual socket and never keep the request itself."""
from base64 import b64encode
from collections import defaultdict
from contextlib import ExitStack, redirect_stdout, suppress
import fcntl
from hashlib import sha256
from http.server import HTTPServer
from io import StringIO
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
import select
import shlex
import socket
import ssl
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from types import SimpleNamespace
import unittest

from hass.console_server import Handler, MAX_FORM
from hass.console_store import SESSION_DAYS
from hass.owner_dashboard import signin, views

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy/console-worker/stand_in.py"
GUIDE = SCRIPT.with_name("STAND-IN.md")
CLI = [sys.executable, "-B", "-I", str(SCRIPT)]
FORM = b"Content-Type: application/x-www-form-urlencoded"
NUMBERS = [*range(31, 40), *range(41, 47), 51, 52, 53, 61, 62, 71, 72, 73, *range(301, 305), *range(801, 822)]
ACCOUNT = (b"Cookie: __Host-console=standin-answer-console; __Host-device=standin-answer-device; __Host-code=standin-answer-code; probe=",
           b"oRiGiN:\t https://theavocadoman.com ", b"Sec-Fetch-Site: same-origin")


def cookie(mark):
    return b"Cookie: probe=" + mark


def request(path=b"/admin/", method=b"GET", headers=(), body=b"", host=b"theavocadoman.com"):
    return b"\r\n".join((method + b" " + path + b" HTTP/1.1", b"Host: " + host, *headers, b"", body))


def post(path, body, framing=None, headers=(), kind=(FORM,)):
    if framing is None:
        framing = (b"Content-Length: " + str(len(body)).encode(),)
    return request(path, b"POST", (*kind, *headers, *framing), body)


class Patient(HTTPServer):
    def close_request(self, request):
        """Reads what is still coming before it hangs up. Handler answers a form that is too long without reading it, and to close then would reset the connection,
        now and then before the other side has sent all or read the answer."""
        with suppress(OSError):
            request.settimeout(2)
            while request.recv(65536):
                pass
        request.close()


def reply(sock):
    parts = []
    try:
        while part := sock.recv(4096):
            parts.append(part)
    except ConnectionResetError:
        pass   # the witness may close with unread surplus bytes
    return b"".join(parts)


class StandIn(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="stand-in-test-")
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name).resolve() / "witness.jsonl"
        self.marks = self.log.with_name("marks.jsonl")
        self.cli("--make", self.marks, marks=False)
        self.tries = self.lines(self.marks)[0]["tries"]

    @staticmethod
    def lines(path):
        return [json.loads(line) for line in path.read_text().splitlines()]

    def cli(self, *args, marks=True, check=True):
        return subprocess.run([*CLI, *map(str, args), *(["--marks", str(self.marks)] if marks else [])],
                              capture_output=True, text=True, check=check, timeout=3)

    def mark(self, number):
        return self.tries[str(number)]["mark"].encode()

    def sent(self, number):
        mark = self.cli("--sent", number).stdout.strip().encode()
        self.assertEqual(mark, self.mark(number))
        return mark

    def got(self, number, status):
        self.cli("--got", number, status)

    def start(self, minutes="0.15"):
        self.child = subprocess.Popen([*CLI, "--port", "0", "--log", str(self.log), "--minutes", minutes, "--marks", str(self.marks)],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop)
        out = self.child.stdout
        assert out is not None
        self.assertTrue(select.select([out], [], [], 4)[0], "stand-in did not start")
        start = out.readline()
        self.assertRegex(start, r"^Listening on 127\.0\.0\.1:\d+$")
        self.port = int(start.rsplit(":", 1)[1])

    def stop(self):
        if self.child.poll() is None:
            self.child.terminate()
        self.child.communicate(timeout=4)

    def connect(self):
        return socket.create_connection(("127.0.0.1", self.port), timeout=4)

    def ask(self, raw, cut=False):
        with self.connect() as sock:
            sock.sendall(raw)
            if cut:
                sock.shutdown(socket.SHUT_WR)
            return reply(sock)

    def rows(self):
        return [row for row in self.lines(self.log) if "when" in row]

    def finish(self, timeout=9):
        ended, err = self.child.communicate(timeout=timeout)
        self.assertEqual((self.child.returncode, err), (0, ""))
        return ended

    def cover_window(self, far=False, coverage=True):
        # Keep actual sent/received stamps; simulate two minutes of listening at each end.
        rows = self.lines(self.log)
        if coverage:
            for row in rows:
                if "start" in row:
                    row["start"] -= 300
                if "end" in row:
                    row["end"] += 300
        if far:
            for row in rows:
                if row.get("visit"):
                    row["when"] -= 180
        self.write_rows(self.log, rows)

    @staticmethod
    def write_rows(path, rows):
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def test_make_sent_and_private_files(self):
        self.assertEqual(stat.S_IMODE(self.marks.stat().st_mode), 0o600)
        self.assertEqual(sorted(map(int, self.tries)), NUMBERS)
        other = self.marks.with_name("fresh")
        self.cli("--make", other, marks=False)
        a = {t["mark"] for t in self.tries.values()}
        b = {t["mark"] for t in self.lines(other)[0]["tries"].values()}
        self.assertEqual(len(a | b), 2 * len(NUMBERS))
        self.assertTrue(all(re.fullmatch(r"standin-[0-9a-f]{32}", mark) for mark in a | b))
        form = b"probe=" + self.mark(72)
        self.assertEqual((self.tries["71"]["size"], self.tries["71"]["hash"]), (len(form), sha256(form).hexdigest()))
        self.assertEqual(self.tries["61"]["count"], 2)
        self.assertEqual(self.tries["801"]["count"], {"303": 1, "429": 0})
        self.sent(31)
        self.assertEqual(len(self.lines(self.marks)), 2)
        self.assertIsInstance(self.lines(self.marks)[1]["when"], (float, int))
        self.assertEqual(self.lines(self.marks)[1]["sent"], "31")
        for args in (("--sent", 31), ("--sent", 999), ("--got", 31, "oops"), ("--got", 801, 303)):
            self.assertNotEqual(self.cli(*args, check=False).returncode, 0)
        link, linkdir, hard, readlink = [self.log.with_name(name) for name in ("link", "linkdir", "hard", "readlink")]
        link.symlink_to(self.log.with_name("absent"))
        linkdir.symlink_to(self.log.parent, target_is_directory=True)
        readlink.symlink_to(self.marks)
        os.link(other, hard)
        for path in (self.marks, link, linkdir / "absent", hard):
            self.assertNotEqual(self.cli("--make", path, marks=False, check=False).returncode, 0)
        for path in (link, hard, readlink):
            self.assertNotEqual(self.cli("--sent", 32, "--marks", path, marks=False, check=False).returncode, 0)
        self.assertFalse(link.exists())
        for args in (("--log", self.log, "--port", 0, "--minutes", 1), ("--read", other)):
            self.assertEqual(self.cli(*args, marks=False, check=False).returncode, 2)
        self.assertFalse(self.log.exists())

    def test_fixed_pages_and_clean_form(self):
        self.start()
        home = self.ask(request(headers=(cookie(self.mark(31)),)))
        self.assertIn(b"HTTP/1.1 200 OK\r\n", home)
        self.assertIn(b"Cache-Control: no-store, private, max-age=0\r\n", home)
        self.assertIn(b"standin-answer-fixed", home)
        cookies = re.findall(rb"^Set-Cookie: (.*)\r$", home, re.M)
        self.assertEqual([value.decode("ascii") for value in cookies], [signin._set(name, "standin-answer-" + ending, age)[1]
                         for name, ending, age in ((signin.COOKIE, "console", SESSION_DAYS * 86_400), (signin.DEVICE, "device", signin.DEVICE_SECONDS),
                                                   (signin.WAITING, "code", signin.CODE_SECONDS))])
        csp = dict(signin.HEADERS[None])["Content-Security-Policy"]
        def shape(policy):   # the fingerprint changes with the dashboard style, not with the way through Cloudflare
            return re.sub(r"'sha256-[A-Za-z0-9+/]{43}='", "'sha256-'", policy)
        sent = re.search(rb"^Content-Security-Policy: (.*)\r$", home, re.M)
        assert sent is not None
        self.assertEqual(shape(sent[1].decode("ascii")), shape(csp))
        self.assertIn("'sha256-'", shape(csp))
        style = re.search(rb"<style>([^<]+)</style>", home)
        assert style is not None
        self.assertIn(b"'sha256-" + b64encode(sha256(style[1]).digest()) + b"'", sent[1])

        response = self.ask(post(b"/admin/sign-in", b"probe=" + self.mark(72), headers=(cookie(self.mark(71)),)))
        self.assertIn(b"HTTP/1.1 303 See Other\r\n", response)
        self.assertIn(b"Location: ./\r\n", response)
        home_row, paired = self.rows()
        self.assertEqual(set(home_row), {"when", "tries", "framing"})
        basics = dict(method=True, path=True, form=True, host=True, cookie=True)
        self.assertEqual(home_row["tries"], {"31": basics})
        self.assertEqual(paired["tries"], {n: {**basics, "content-type": True} for n in ("71", "72")})
        back = (ACCOUNT[0] + self.mark(62), *ACCOUNT[1:])
        get = self.ask(request(b"/admin/account", headers=back))
        self.assertEqual(self.rows()[-1]["tries"]["62"], {**basics, "origin": True, "sec-fetch-site": True})
        self.assertEqual(get, self.ask(post(b"/admin/account", b"a=b", headers=back)))
        self.assertIn(b"404 Not Found", self.ask(request(b"/admin", headers=(cookie(self.mark(32)),))))
        for headers in ((), (cookie(b"standin-" + b"f" * 32),)):
            page = self.ask(request(headers=headers))
            self.assertIn(b"200 OK", page)
            self.assertNotIn(b"Set-Cookie:", page)

    def test_form_rules_on_the_same_bytes_as_handler(self):
        # Real Handler and HTTP parser; no settings, store or sign-in.
        def form_only(method, target, headers, read, until):
            try:
                read()
            except ValueError:
                return views.BAD_REQUEST
            return SimpleNamespace(status=200, headers=(), body=b"accepted", outcome="-")

        origin = Patient(("127.0.0.1", 0), Handler)
        setattr(origin, "console", SimpleNamespace(answer=form_only))
        thread = Thread(target=origin.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(origin.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(origin.shutdown)
        self.start()
        path, length, coding = b"/admin/sign-in", b"Content-Length: 3", b"Transfer-Encoding: chunked"
        cases = (
            (b"a=b", None, (FORM,), (), 200, None),
            (b"a=b", (length, b"cONTENT-LENGTH:\t3"), (FORM,), (), 400, "content-length count"),
            (b"3\r\na=b\r\n0\r\n\r\n", (coding,), (FORM,), (), 400, "transfer-encoding"),
            (b"3\r\na=b\r\n0\r\n\r\n", (length, coding), (FORM,), (), 400, "transfer-encoding"),
            (b"a=b", (b"Content-Length: 0000003",), (FORM,), (), 400, "bad content-length"),
            (b"a=b", (b"Content-Length: 3 ",), (FORM,), (), 400, "bad content-length"),
            (b"", (), (FORM,), (), 400, "content-length count"),
            (b"a=b", (b"Content-Length: 4",), (FORM,), (), 400, "body cut off"),
            (b"a=b", None, (), (), 400, "content-type"),
            (b"a=b", None, (FORM, FORM), (), 400, "content-type"),
            (b"a=b", None, (b"Content-Type: text/plain",), (), 400, "content-type"),
            (b"a=b", None, (FORM + b"; charset=utf-8",), (), 200, "content-type"),  # Worker is stricter than Handler here
            (b"a=b", None, (FORM,), (b"Content-Encoding: gzip",), 400, "content-encoding"),
            (b"x" * MAX_FORM, None, (FORM,), (), 200, None),
            (b"x" * (MAX_FORM + 1), None, (FORM,), (), 400, "body too large"),
        )
        for body, framing, kind, extra, status, fault in cases:
            with self.subTest(fault=fault, framing=framing, kind=kind, size=len(body)):
                raw = post(path, body, framing, (cookie(self.mark(44)), *extra), kind)
                with socket.create_connection(("127.0.0.1", origin.server_port), timeout=4) as sock:
                    sock.sendall(raw)
                    sock.shutdown(socket.SHUT_WR)
                    self.assertEqual(int(reply(sock).split(b" ")[1]), status)
                self.assertIn(b"400 Bad Request" if fault else b"303 See Other", self.ask(raw, cut=True))
                row = self.rows()[-1]
                self.assertIn("44", row["tries"])
                if fault:
                    self.assertIn(fault, row["framing"])
                else:
                    self.assertEqual(row["framing"], [])
        # A mark in the form only is still found across the refused chunks.
        form = b"probe=" + self.mark(52)
        chunks = b"".join(b"%x\r\n%s\r\n" % (len(part), part) for part in (form[:14], form[14:])) + b"0\r\n\r\n"
        self.ask(post(b"/admin/code", chunks, (coding,)))
        row = self.rows()[-1]
        self.assertTrue(row["tries"]["52"]["form"])
        self.assertIn("transfer-encoding", row["framing"])

        encoded = b"probe=%73" + self.mark(52)[1:]
        self.ask(post(b"/admin/code", encoded))
        self.assertFalse(self.rows()[-1]["tries"]["52"]["form"])  # recognize the mark but compare the exact bytes

    def test_cut_form_and_deliberate_hangup(self):
        self.start()
        body = b"probe=" + self.mark(52)
        self.ask(post(b"/admin/code", body, (b"Content-Length: 500",)), cut=True)
        self.assertEqual(self.ask(post(b"/admin/code", body)), b"")
        cut, clean = self.rows()
        self.assertEqual((cut["framing"], clean["framing"]), (["body cut off"], []))
        for row in (cut, clean):
            self.assertTrue(row["tries"]["52"]["form"])

    def test_two_requests_in_one_write(self):
        self.start()
        self.ask(request(headers=(cookie(self.mark(31)),)) + request(headers=(cookie(self.mark(32)),)))
        row, = self.rows()
        self.assertEqual((set(row["tries"]), row["framing"]), ({"31"}, ["extra bytes seen"]))

    def test_slow_visitor_does_not_block_a_quick_one_and_times_out(self):
        self.start()
        with self.connect() as slow:
            slow.sendall(post(b"/admin/code", b"", (b"Content-Length: 8",), (cookie(self.mark(52)),)))
            self.assertIn(b"200 OK", self.ask(request(headers=(cookie(self.mark(31)),))))
            self.assertEqual(len(self.rows()), 1)
            begin = monotonic()
            with self.assertRaises(TimeoutError):
                slow.settimeout(0.3)
                slow.recv(4096)
            slow.settimeout(3.5)
            self.assertEqual(reply(slow), b"")
            self.assertLess(monotonic() - begin, 3.7)
        self.assertEqual(self.rows()[-1]["framing"], ["time limit"])
        self.assertIn("52", self.rows()[-1]["tries"])

    def test_visitor_limit(self):
        self.start()
        with ExitStack() as close:
            slow = [close.enter_context(self.connect()) for _ in range(8)]
            for sock in slow:
                sock.sendall(b"GET / HTTP/1.1\r\n")
            quick = close.enter_context(self.connect())
            quick.sendall(request(headers=(cookie(self.mark(31)),)))
            quick.settimeout(0.2)
            with self.assertRaises(TimeoutError):
                quick.recv(4096)
            slow[0].shutdown(socket.SHUT_WR)
            quick.settimeout(2)
            self.assertIn(b"200 OK", reply(quick))

    def test_header_limit(self):
        self.start()
        self.ask(request(headers=(cookie(self.mark(31)), b"X-Large: " + b"x" * (16 * 1024))))
        row, = self.rows()
        self.assertIn("headers too large", row["framing"])

    def test_one_try_is_claimed_once_however_many_ask_at_the_same_moment(self):
        for args in (("--sent", "801"), ("--got", "801", "303")):
            with self.marks.open("a") as held:   # nobody gets past the lock before all of them wait at it
                fcntl.flock(held, fcntl.LOCK_EX)
                asking = [subprocess.Popen([*CLI, *args, "--marks", str(self.marks)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) for _ in range(5)]
                sleep(0.5)
                self.assertEqual([one.poll() for one in asking], [None] * 5)
            out = [one.communicate(timeout=10)[0] for one in asking]
            self.assertEqual(sorted(one.returncode == 0 for one in asking), [False] * 4 + [True])
            self.assertEqual(sum(b"standin-" in text for text in out), args[0] == "--sent")
        self.assertEqual(len(self.lines(self.marks)), 3)

    def test_nobody_can_listen_beside_it_for_as_long_as_it_does(self):
        """Not only seen: refused by the kernel, so there is no moment in which a visitor could go elsewhere."""
        def ours(port):
            sock = self.enterContext(socket.socket())
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.bind(("127.0.0.1", port))
            return sock
        door = ours(0)
        port = door.getsockname()[1]
        early = ours(port)   # the console, just before it listens
        run = subprocess.Popen([*CLI, "--port", str(port), "--minutes", "0.05", "--log", str(self.log), "--marks", str(self.marks)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(run.kill)
        assert run.stdout is not None
        self.assertIn("Listening", run.stdout.readline())
        self.assertRaises(OSError, early.listen)
        self.assertRaises(OSError, ours, port)
        early.close()
        with socket.create_connection(("127.0.0.1", port), 3) as sock:
            sock.sendall(request())
            self.assertIn(b"200 OK", reply(sock))
        self.assertEqual(run.wait(timeout=10), 0)
        run.stdout.close()
        ours(port).listen()   # and right after it the console can start, though the witness hung up first

    def test_it_shares_the_port_with_the_door_and_with_nobody_else(self):
        stand_in = self.module()
        with socket.socket() as door:
            door.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            door.bind(("127.0.0.1", 0))
            port = door.getsockname()[1]
            manifest = stand_in.make_marks()
            log = StringIO()
            stand_in.serve(port, 0.001, log, manifest)   # beside the door
            self.assertIn("end", log.getvalue())
            with socket.socket() as console:
                console.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                console.bind(("127.0.0.1", port))
                console.listen()
                with self.assertRaisesRegex(ValueError, "another server"):
                    stand_in.serve(port, 0.001, StringIO(), manifest)

    def test_retain_only_comparisons_or_a_visit(self):
        self.start("0.025")
        guessed = b"standin-" + b"f" * 32
        words = b"path-canary-1243", b"header-canary-4739", b"cookie-canary-1579", b"form-canary-9062"
        for mark in (guessed, self.sent(62)):
            headers = (cookie(mark) + b"; c=" + words[2], b"Origin: " + words[1], b"Sec-Fetch-Site: cross-site", b"X-" + words[1] + b": x", FORM)
            raw = request(b"/admin/" + words[0], b"POST", (*headers, b"Content-Length: 16"), words[3], host=b"wrong.example")
            response = self.ask(raw)
            self.assertIn(b"404 Not Found", response)
            for word in (*words, mark):
                self.assertNotIn(word, response)
        stranger, marked = self.rows()
        self.assertEqual(set(stranger), {"when", "visit"})
        self.assertIs(stranger["visit"], True)
        self.assertEqual(marked["tries"]["62"], dict.fromkeys(("method", "path", "form", "host", "cookie", "origin", "sec-fetch-site"), False))
        for value in (*words, guessed, self.mark(62), sha256(words[3]).hexdigest().encode()):
            self.assertNotIn(value, self.log.read_bytes())
        self.got(62, 404)
        table = self.finish()
        self.assertIn("62 | 1 | 1 | wrong: cookie, form, host, method, origin, path, sec-fetch-site, status", table)
        for word in (*words, guessed, self.mark(62)):
            self.assertNotIn(word.decode(), table)

    def test_end_and_lost_mark(self):
        self.start("0.025")
        mark = self.sent(31)
        self.ask(request(headers=(cookie(mark),)))
        self.ask(request(b"/admin/?changed", headers=(cookie(mark),)))
        self.ask(request(b"/admin", headers=(cookie(self.mark(32)),)))
        self.sent(32)
        self.sent(33)
        self.ask(request(b"/administrator"))  # reached the witness without its cookie
        self.ask(post(b"/admin/sign-in", b"a=c", (b"Content-Length: 4",), (cookie(self.sent(44)),)), cut=True)
        for n, status in ((31, 200), (32, 404), (33, 404), (44, 400)):
            self.got(n, status)
        with self.connect() as slow:
            slow.sendall(b"GET / HTTP/1.1\r\n")   # lifetime wins over a request's own clock
            ended = self.finish()
            self.assertEqual(reply(slow), b"")
        self.assertIn("31 | 2 | 1 | wrong: count, path", ended)
        self.assertIn("32 | 1 | 1 | wrong: time", ended)
        self.assertIn("44 | 1 | 0 | wrong: body cut off, count, form", ended)
        self.assertEqual(self.cli("--read", self.log).stdout, ended)
        self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)
        with self.assertRaises(ConnectionRefusedError):
            self.connect()
        self.cover_window()
        table = self.cli("--read", self.log).stdout
        self.assertIn("33 | 0 | 0 | unclear", table)
        self.assertIn("34 | 0 | 0 | unclear", table)  # never stamped
        self.assertTrue(table.endswith("All right: no\n"))

    def test_all_right_including_quiet_absences_and_observed_rates(self):
        self.start("0.18")
        self.ask(request(b"/not-a-try"))   # outside the window in the simulated clock below
        outcomes = {33: "200", 34: "404", 35: "200", 36: "404", 38: "404", 39: "404", 301: "404", 302: "404",
                    303: "405", 51: "400", 52: "503", 53: "cut", 62: "200", 71: "303", 72: "303", 73: "200"}
        for n in NUMBERS:
            mark = self.sent(n)
            status = outcomes.get(n, "400")
            if n in (31, 32, 61, 304):
                status = "404" if n == 32 else "200"
                for _ in range(2 if n == 61 else 1):
                    self.ask(request(b"/admin" if n == 32 else b"/admin/", headers=(cookie(mark),)))
                if n == 61:
                    self.got(n, status)
            elif n == 62:
                self.ask(request(b"/admin/account", headers=(ACCOUNT[0] + mark, *ACCOUNT[1:])))
            elif n == 52:
                self.ask(post(b"/admin/code", b"probe=" + mark))
            elif n == 72:
                self.ask(post(b"/admin/sign-in", b"probe=" + mark, headers=(cookie(self.mark(71)),)))
            elif 801 <= n <= 821:
                if n < 817 or n == 821:
                    self.ask(post(b"/admin/sign-in", b"probe=" + mark))
                status = "303" if n < 817 or n == 821 else "429"
            if n not in (31, 61, 820):
                self.got(n, status)
        self.finish(12)
        self.cover_window(far=True, coverage=False)
        self.assertIn("33 | 0 | 0 | unclear", self.cli("--read", self.log).stdout)
        self.cover_window()
        table = self.cli("--read", self.log).stdout
        self.assertIn("31 | 1 | 1 | unclear", table)
        self.assertIn("61 | 2 | 2 | unclear", table)
        self.assertIn("820 | 0 | 0 or 1 | unclear", table)
        self.got(31, 200)
        self.got(61, 200)
        self.got(820, 429)
        table = self.cli("--read", self.log).stdout
        self.assertIn("33 | 0 | 0 | right", table)
        self.assertIn("61 | 2 | 2 | right", table)
        self.assertIn("801 | 1 | 1 | right", table)
        self.assertIn("820 | 0 | 0 | right", table)
        self.assertTrue(table.endswith("All right: yes\n"))
        for n in (61, 820):
            self.assertNotEqual(self.cli("--got", n, 303, check=False).returncode, 0)
        rows = self.lines(self.marks)
        for more in (dict(rows[-1], status="303"), rows[-1], next(row for row in rows if "sent" in row)):
            self.write_rows(self.marks, [*rows, more])
            self.assertNotEqual(self.cli("--read", self.log, check=False).returncode, 0, more)   # twice: no table at all
        self.write_rows(self.marks, [*rows[:-1], dict(rows[-1], status="303")])
        self.assertIn("820 | 0 | 1 | wrong: count", self.cli("--read", self.log).stdout)
        self.write_rows(self.marks, rows)
        other = self.log.with_name("other")
        self.cli("--make", other, marks=False)
        self.assertNotEqual(self.cli("--read", self.log, "--marks", other, marks=False, check=False).returncode, 0)

        # Put the actual unmarked arrival exactly two minutes before 31, and outside all other windows.
        origin = self.lines(self.log)
        sent31 = next(row["when"] for row in rows if row.get("sent") == "31")
        stranger = next(row for row in origin if row.get("visit"))
        stranger["when"] = sent31 - 120
        self.write_rows(self.log, origin)
        table = self.cli("--read", self.log).stdout
        self.assertIn("31 | 1 | 1 | unclear", table)
        self.assertEqual(table.count("unclear"), 1)
        self.assertNotEqual(self.cli("--again", 32, "--read", self.log, check=False).returncode, 0)
        self.cli("--again", 31, "--read", self.log)
        self.assertIn("31 | 0 | 1 | unclear", self.cli("--read", self.log).stdout)
        self.assertNotEqual(self.cli("--again", 31, "--read", self.log, check=False).returncode, 0)
        fresh = self.lines(self.marks)[-1]["again"]["31"]["mark"].encode()
        self.assertNotEqual(fresh, self.mark(31))
        self.assertNotEqual(self.cli("--sent", 32, check=False).returncode, 0)
        self.start("0.035")
        self.assertEqual(self.cli("--sent", 31).stdout.strip().encode(), fresh)
        self.assertIn(b"Set-Cookie:", self.ask(request(headers=(cookie(fresh),))))
        self.got(31, 200)
        self.finish()
        self.assertEqual(self.lines(self.log)[:len(origin)], origin)
        self.cover_window()
        self.assertTrue(self.cli("--read", self.log).stdout.endswith("All right: yes\n"))

    def test_visitor_status_must_match_the_count_and_be_a_real_outcome(self):
        self.start("0.045")
        for n, status in ((33, 200), (34, "000"), (35, 503), (44, 303), (45, "408"), (51, "400"), (73, 404)):
            self.sent(n)
            self.got(n, status)
        self.finish()
        self.cover_window()
        table = self.cli("--read", self.log).stdout
        for row in ("33 | 0 | 0 | right", "34 | 0 | 0 | unclear", "35 | 0 | 0 | wrong: status",
                    "44 | 0 | 1 | wrong: count", "45 | 0 | 0 | right", "51 | 0 | 0 | right", "73 | 0 | 0 | right"):
            self.assertIn(row, table)

    def test_the_quiet_minutes_count_from_the_last_answer_of_a_try(self):
        """61 is two requests under one stamp. A stranger near the second one, or a witness that ended too soon after it, was "right" before."""
        run = json.loads(self.marks.read_text().splitlines()[0])["run"]
        manifest = self.lines(self.marks)[0]
        checks = {key: True for key in ("method", "path", "form", "host", "cookie")}
        self.write_rows(self.marks, [manifest, {"sent": "61", "when": 1000}, {"got": "61", "status": "200", "request": 1, "when": 1001},
                                     {"got": "61", "status": "200", "request": 2, "when": 1101}])
        for stranger, end, result in ((None, 1221, "right"), (None, 1200, "unclear"), (1150, 1300, "unclear"), (1221, 1300, "unclear"), (1222, 1300, "right"),
                                      (1050, 1300, "unclear"), (880, 1300, "unclear"), (879, 1300, "right")):
            with self.subTest(stranger=stranger, end=end):
                self.write_rows(self.log, [{"run": run, "round": 0, "start": 800}, *({"when": when, "tries": {"61": checks}, "framing": []} for when in (1000, 1100)),
                                           *([] if stranger is None else [{"when": stranger, "visit": True}]), {"end": end}])
                self.log.chmod(0o600)
                self.assertIn(f"61 | 2 | 2 | {result}\n", self.cli("--read", self.log).stdout)

    def test_pair_needs_both_outcomes_and_the_same_arrival(self):
        self.start("0.04")
        m, f = self.sent(71), self.sent(72)
        self.ask(post(b"/admin/sign-in", b"probe=" + f, headers=(cookie(m),)))
        self.got(71, 303)
        self.finish()
        self.cover_window()
        before = self.cli("--read", self.log).stdout
        self.assertIn("71 | 1 | 1 | unclear", before)
        self.assertIn("72 | 1 | 1 | unclear", before)
        self.assertNotEqual(self.cli("--again", 71, "--read", self.log, check=False).returncode, 0)
        self.got(72, 303)
        start, both, end = self.lines(self.log)
        self.write_rows(self.log, [start, *(dict(both, tries={n: both["tries"][n]}) for n in ("71", "72")), end])
        self.assertIn("71 | 1 | 1 | wrong: separate arrivals", self.cli("--read", self.log).stdout)

    def test_guide_shell_against_the_witness(self):
        guide = GUIDE.read_text()
        self.assertIn("not bytes that might have come later", guide)
        blocks = re.findall(r"```sh\n(.*?)```", guide, re.S)
        raw = self.log.with_name("tcp.py")
        raw.write_text("""import socket, sys
with socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=4) as peer:
    peer.sendall(sys.stdin.buffer.read())
    peer.shutdown(socket.SHUT_WR)
    while part := peer.recv(4096):
        sys.stdout.buffer.write(part)
""")
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))  # curl connects to a port where nobody listens
            self.start("0.6")
            script = self.log.with_name("guide.sh")
            helpers = blocks[1].replace("curl -q", "curl -q --noproxy '*' -H 'Host: theavocadoman.com'")
            doors = blocks[2].splitlines()
            door_lines = "\n".join([*doors[:2], doors[-1]])
            relay = f'raw() {{ python3 -B {shlex.quote(str(raw))} {self.port}; }}'
            raw_lines = "\n".join([relay, *blocks[4].splitlines()[1:]])
            local = f"u=http://127.0.0.1:{self.port}"
            fail = f'get 38 "http://127.0.0.1:{unused.getsockname()[1]}/admin/"'
            script.write_text("\n".join([
                'marks=$1', blocks[0].splitlines()[0], helpers, local, door_lines, blocks[3], raw_lines,
                *blocks[5:8], 'second_iface=lo', blocks[8], fail,
            ]))
            ran = subprocess.run(["sh", str(script), str(self.marks)], cwd=ROOT, capture_output=True, text=True, timeout=33)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(ran.stdout.count("Set-Cookie:"), 9)  # 31 and both copies of 61
        self.assertIn("Cache-Control: no-store, private, max-age=0", ran.stdout)
        self.assertIn("Content-Security-Policy:", ran.stdout)
        self.assertIn("Location: ./", ran.stdout)
        got = [(int(row["got"]), row["status"]) for row in self.lines(self.marks) if "got" in row]
        oversized = dict(got)[43]
        self.assertIn(oversized, ("400", "000"))  # closing with unread bytes can reset before curl sees 400
        self.assertEqual(got, [(31, "200"), *[(i, "404") for i in range(32, 38)],
                               (303, "404"), (304, "404"), (41, "400"), (42, "400"), (43, oversized),
                               *[(i, "400") for i in (44, 45, 46, 51)], (53, "000"), (52, "000"),  # the witness hangs up before our 5 seconds are over
                              
                               (61, "200"), (61, "200"), (62, "200"), (71, "303"), (72, "303"),
                               (73, "404"), *[(i, "303") for i in range(801, 822)], (38, "000")])
        paired = [row for row in self.rows() if "71" in row.get("tries", {})]
        self.assertEqual(set(paired[0]["tries"]), {"71", "72"})

    def test_guide_raw_status_needs_all_the_headers(self):
        """An answer that breaks off, or none, was noted as if somebody had seen it."""
        blocks = re.findall(r"```sh\n(.*?)```", GUIDE.read_text(), re.S)
        lines = blocks[4].splitlines()
        self.assertIn("timeout 40", lines[0])   # longer than the Worker waits for a form
        self.assertIn("SECONDS = 25", (ROOT / "deploy/console-worker/worker.mjs").read_text())
        script = self.log.with_name("raw.sh")
        # In the place of the TLS client. No network here.
        script.write_text("\n".join([
            'marks=$1', blocks[0].splitlines()[0], blocks[1], *lines[1:4], 'for n in 44 45 46 51; do sent $n; done',
            "raw() { printf 'HTTP/1.1 400'; return 1; }; rawgot 44 </dev/null",
            "raw() { return 124; }; rawgot 45 </dev/null",
            "raw() { printf 'HTTP/1.1 400 Bad Request\\r\\nServer: x\\r\\n'; }; rawgot 46 </dev/null",
            "raw() { printf 'HTTP/1.1 400 Bad Request\\r\\nServer: x\\r\\n\\r\\nNo.'; return 1; }; rawgot 51 </dev/null",
        ]))
        subprocess.run(["sh", "-e", str(script), str(self.marks)], cwd=ROOT, capture_output=True, check=True, timeout=5)
        got = [(row["got"], row["status"]) for row in self.lines(self.marks) if "got" in row]
        self.assertEqual(got, [("44", "000"), ("45", "000"), ("46", "000"), ("51", "400")])

    def test_a_form_we_cut_off_and_a_name_nobody_answers_for(self):
        """`cut` only when our two bytes went out and not one byte came back until we hung up. `none` only for the names that are switched off."""
        blocks = re.findall(r"```sh\n(.*?)```", GUIDE.read_text(), re.S)
        cut = blocks[5].splitlines()[1]
        self.assertIn(' got 53 "$(stand --cut "$u" ', cut)
        key, cert = self.log.with_name("key.pem"), self.log.with_name("cert.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "1", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost", "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True, timeout=10)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        heard = {}

        def origin(number, answer=b"", hang_up=False, secure=False):
            """A server that notes what came, answers so and stays, or hangs up."""
            server = self.enterContext(socket.create_server(("127.0.0.1", 0)))

            def serve():
                sock, _ = server.accept()
                sock.settimeout(9)
                with suppress(ssl.SSLError, ConnectionError), tls.wrap_socket(sock, server_side=True) if secure else sock as sock:
                    data = b""
                    while not data.endswith(b"\r\n\r\na=") and (more := sock.recv(4096)):
                        data += more
                    heard[number] = data
                    sock.sendall(answer)
                    while not hang_up and sock.recv(4096):
                        pass
            thread = Thread(target=serve, daemon=True)   # one that nobody came to must not hold up the run
            thread.start()
            self.addCleanup(thread.join, 1)
            return f"{'https' if secure else 'http'}://localhost:{server.getsockname()[1]}"
        nobody = self.enterContext(socket.socket())
        nobody.bind(("127.0.0.1", 0))
        places = {"53": origin("53", secure=True), "31": origin("31"), "41": origin("41", hang_up=True), "42": f"http://localhost:{nobody.getsockname()[1]}",
                  "43": origin("43", b"HTTP/1.1 400 Bad Request\r\nContent-Length: 9\r\n\r\n"), "44": origin("44", b"HTTP/1.1 4"), "45": origin("45", b"H"),
                  "46": origin("46", b"H", secure=True)}
        script = self.log.with_name("cut.sh")
        script.write_text("\n".join([
            "marks=$1", blocks[0].splitlines()[0], blocks[1], *(f"u={u}; {cut.replace('53', n)}" for n, u in places.items()),
            f"u={origin('51', secure=True)}; SSL_CERT_FILE=/dev/null; {cut.replace('53', '51')}",   # a certificate nobody vouches for
            "for n in 301 303; do sent $n; got $n none; done",
        ]))
        subprocess.run(["sh", "-e", str(script), str(self.marks)], cwd=ROOT, env=dict(os.environ, SSL_CERT_FILE=str(cert)), capture_output=True, check=True, timeout=30)
        for number in ("53", "31"):
            self.assertTrue(heard[number].startswith(b"POST /admin/sign-in HTTP/1.1\r\n") and b"Content-Length: 30\r\n" in heard[number]
                            and b"Cookie: probe=" + self.mark(number) + b"\r\n" in heard[number] and heard[number].endswith(b"\r\n\r\na="), heard[number])
        self.assertFalse(heard.get("51"))
        rows = self.lines(self.marks)
        self.assertEqual([(row["got"], row["status"]) for row in rows if "got" in row],
                         [("53", "cut"), ("31", "cut"), *((n, "000") for n in ("41", "42", "43", "44", "45", "46", "51")), ("301", "none"), ("303", "none")])
        self.write_rows(self.log, [{"run": rows[0]["run"], "round": 0, "start": 0}, {"end": rows[-1]["when"] + 500}])
        self.log.chmod(0o600)
        table = self.cli("--read", self.log).stdout
        for row in ("53 | 0 | 0 | right", "41 | 0 | 0 | unclear", "301 | 0 | 0 | right", "303 | 0 | 0 | wrong: status"):
            self.assertIn(row + "\n", table)

    def test_the_limit_is_right_only_when_it_was_seen_and_is_tried_again_as_a_whole(self):
        manifest = self.lines(self.marks)[0]
        burst = [str(n) for n in range(801, 822)]

        def table(statuses, strangers=(), pace=1):
            marks, arrivals = [manifest], []
            for i, (n, status) in enumerate(zip(burst, statuses)):
                at = 1000 + i * pace if n != "821" else 2000
                marks += [{"sent": n, "when": at}, {"got": n, "status": status, "request": 1, "when": at}]
                if status == "303":
                    arrivals.append({"when": at, "tries": {n: {"path": True}}, "framing": []})
            self.write_rows(self.marks, marks)
            self.write_rows(self.log, [{"run": manifest["run"], "round": 0, "start": 500}, *arrivals, *({"when": when, "visit": True} for when in strangers), {"end": 3000}])
            self.log.chmod(0o600)
            return [line.split(" | ")[-1] for line in self.cli("--read", self.log).stdout.splitlines() if line.startswith("8")]
        self.assertEqual(table(["303"] * 21), ["wrong: no limit seen"] * 21)
        seen = ["303"] * 15 + ["429"] * 5 + ["303"]
        self.assertEqual(table(seen, [2100]), ["unclear"] * 21)   # near the last one only
        for some in (["821"], burst[:-1]):
            self.assertNotEqual(self.cli("--again", *some, "--read", self.log, check=False).returncode, 0)
        before = self.marks.read_text()
        self.cli("--again", *burst, "--read", self.log)
        self.marks.write_text(before)
        self.assertEqual(table(seen), ["right"] * 21)
        self.assertEqual(table(["429", *seen[1:]]), ["unclear"] * 21)   # no quiet minute before it
        self.assertEqual(table(seen, pace=4), ["unclear"] * 21)   # 76 seconds
        self.assertEqual(table(["303"] * 21, pace=4), ["unclear"] * 21)
        self.assertEqual(table(seen, pace=3), ["right"] * 21)
        # One without an answer: all again, and all can still be right. One that failed: all again too, but it is not forgotten.
        for first, later in (("000", "yes"), ("500", "no")):
            got = table([first, *seen[1:]], [2100])
            self.assertEqual((got[0], set(got[1:])), ("unclear" if first == "000" else "wrong: status", {"unclear"}))
            self.assertNotEqual(self.cli("--again", *burst[1:], "--read", self.log, check=False).returncode, 0)
            self.cli("--again", *burst, "--read", self.log)
            stand_in = self.module()
            with self.marks.open("r+") as file:
                manifest_now, sent, noted = stand_in.marks_file(file)
            self.assertEqual((sent, dict(noted), manifest_now["round"]), ({}, {}, 1))
            manifest_now["tries"] = {n: want for n, want in manifest_now["tries"].items() if n in burst}
            manifest_now["tries"].update({n: dict(manifest["tries"][n], count=0, status=["200"]) for n in ("71", "72")})
            arrivals = {(1, n): [(i, 9000, set())] for i, (n, status) in enumerate(zip(burst, seen)) if status == "303"}
            data = {0: (0, 5000), 1: (6000, 12000)}, defaultdict(list, arrivals), defaultdict(list)
            at = {**dict.fromkeys(burst, 9000), "71": 1000, "72": 1000}
            noted = defaultdict(list, {n: [(status, at[n])] for n, status in zip(at, (*seen, "200", "200"))})
            out = StringIO()
            with redirect_stdout(out):
                stand_in.table(data, manifest_now, at, noted)
            self.assertIn(f"All right: {later}\n", out.getvalue())
            self.assertEqual("Before it was sent again: 801 | wrong: status\n" in out.getvalue(), later == "no")
        self.assertEqual(table([*seen[:-1], "429"])[-1], "wrong: status")

    @staticmethod
    def module():
        spec = spec_from_file_location("stand_in", SCRIPT)
        assert spec is not None and spec.loader is not None
        stand_in = module_from_spec(spec)
        spec.loader.exec_module(stand_in)
        return stand_in

    def test_a_door_that_died_comes_back_when_the_witness_ends(self):
        """Until then the kernel keeps it out like everybody else. The port is never free in between, and nobody is answered any more."""
        def door(port):
            sock = self.enterContext(socket.socket())
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.bind(("127.0.0.1", port))
            return sock
        first = door(0)
        port = first.getsockname()[1]
        run = subprocess.Popen([*CLI, "--port", str(port), "--minutes", "0.05", "--log", str(self.log), "--marks", str(self.marks)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(run.kill)
        assert run.stdout is not None
        self.assertIn("Listening", run.stdout.readline())
        first.close()
        self.assertRaises(OSError, door, port)
        while "end" not in self.lines(self.log)[-1]:
            with socket.socket() as other:   # somebody else: without the door's option
                self.assertRaises(OSError, other.bind, ("127.0.0.1", port))
            sleep(0.02)
        sleep(0.1)
        self.assertIsNone(run.poll())
        self.assertRaises(ConnectionRefusedError, socket.create_connection, ("127.0.0.1", port), 3)
        with socket.socket() as other:
            self.assertRaises(OSError, other.bind, ("127.0.0.1", port))
        door(port)
        self.assertEqual(run.wait(timeout=10), 0)
        run.stdout.close()
        with socket.socket() as other:
            self.assertRaises(OSError, other.bind, ("127.0.0.1", port))

    def test_refuses_existing_and_linked_logs(self):
        self.log.write_text("keep me", encoding="utf-8")
        link, linkdir = self.log.with_name("link"), self.log.with_name("linkdir")
        link.symlink_to(self.log.with_name("absent"))
        linkdir.symlink_to(self.log.parent, target_is_directory=True)
        for path in (self.log, link, linkdir / "absent"):
            ran = self.cli("--port", 0, "--minutes", "0.01", "--log", path, check=False)
            self.assertNotEqual(ran.returncode, 0)
            self.assertEqual(ran.stdout, "")
        self.assertEqual(self.log.read_text(), "keep me")
        self.assertFalse(link.exists())

    def test_no_more_than_180_minutes(self):
        self.assertEqual(self.cli("--port", 0, "--minutes", 181, "--log", self.log, check=False).returncode, 2)
        self.assertFalse(self.log.exists())

    def test_script_uses_the_workers_names(self):
        spec = spec_from_file_location("stand_in", SCRIPT)
        assert spec is not None and spec.loader is not None
        stand_in = module_from_spec(spec)
        spec.loader.exec_module(stand_in)
        source = SCRIPT.with_name("worker.mjs").read_text(encoding="utf-8")
        named = {k: json.loads(v) for k, v in re.findall(r"^const (NUMBERS|SEND|GO|HANDED_ON) = (\[.*?\]);", source, re.M)}
        looks = re.search(r"^const LOOK = (\[.*?\]);", source, re.M)
        assert looks is not None
        look = json.loads(looks[1].replace("...NUMBERS, ", "")) + named["NUMBERS"]
        for path, methods in stand_in.PAGES.items():
            tail = path.decode().removeprefix("/admin")
            for method in methods:
                if (path, method) == (b"/admin/account", b"POST"):
                    self.assertIn(tail, look)  # local round trip only; the Worker rejects POST /account
                    self.assertNotIn(tail, named["SEND"])
                else:
                    self.assertIn(tail, named["SEND"] if method == b"POST" else look)
        self.assertIn("./", named["GO"])
        self.assertEqual(set(self.tries["62"]["headers"]) - {"host"}, set(named["HANDED_ON"]))
        self.assertIn(f'const FORM = "{stand_in.FORM.decode()}"', source)


if __name__ == "__main__":
    unittest.main()
