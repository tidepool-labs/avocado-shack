"""The witness must count what reached its socket, not what a client library decided to send, and keep nothing about strangers."""
from contextlib import ExitStack
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import re
import select
import socket
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
import unittest

from hass.console_store import SESSION_DAYS
from hass.owner_dashboard import signin

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy/console-worker/stand_in.py"
CLI = [sys.executable, "-B", "-I", str(SCRIPT)]
FORM = b"Content-Type: application/x-www-form-urlencoded"
MARK = b"standin-0000000000000001"
OTHER = b"standin-0000000000000002"
MISSING = b"standin-0000000000000003"
COOKIE = b"Cookie: test=" + MARK


def request(path=b"/admin/", method=b"GET", headers=(), body=b""):
    return b"\r\n".join((method + b" " + path + b" HTTP/1.1", b"Host: theavocadoman.com", *headers, b"", body))


def post(path, body, framing=None, headers=()):
    if framing is None:
        framing = (b"Content-Length: " + str(len(body)).encode("ascii"),)
    return request(path, b"POST", (FORM, *headers, *framing), body)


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
        self.log = Path(tmp.name).resolve() / "witness.jsonl"   # the stand-in takes no path with a link in it

    def start(self, minutes="0.15", *args):
        self.child = subprocess.Popen([*CLI, "--port", "0", "--log", str(self.log), "--minutes", minutes, *args],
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
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_fixed_pages_and_clean_form(self):
        self.start()
        home = self.ask(request(b"/admin/?probe=" + MARK))
        self.assertIn(b"HTTP/1.1 200 OK\r\n", home)
        self.assertIn(b"Cache-Control: no-store, private, max-age=0\r\n", home)
        self.assertIn(b"standin-answer-fixed", home)
        cookies = re.findall(rb"^Set-Cookie: (.*)\r$", home, re.M)
        self.assertEqual([value.decode("ascii") for value in cookies], [signin._set(name, "standin-answer-" + ending, age)[1]
                         for name, ending, age in ((signin.COOKIE, "console", SESSION_DAYS * 86_400), (signin.DEVICE, "device", signin.DEVICE_SECONDS),
                                                   (signin.WAITING, "code", signin.CODE_SECONDS))])
        csp = dict(signin.HEADERS[None])["Content-Security-Policy"]
        def shape(policy):   # the fingerprint changes with every style of the dashboard; the way through Cloudflare doesn't depend on it
            return re.sub(r"'sha256-[A-Za-z0-9+/]{43}='", "'sha256-'", policy)
        sent = re.search(rb"^Content-Security-Policy: (.*)\r$", home, re.M)
        assert sent is not None
        self.assertEqual(shape(sent[1].decode("ascii")), shape(csp))
        self.assertIn("'sha256-'", shape(csp))
        body = b"probe=standin-%30%30%30%30%30%30%30%30%30%30%30%30%30%30%30%32"
        response = self.ask(post(b"/admin/sign-in", body, headers=(b"oRiGiN:\t https://theavocadoman.com ", b"X-Extra: never-kept")))
        self.assertIn(b"HTTP/1.1 303 See Other\r\n", response)
        self.assertIn(b"Location: ./\r\n", response)
        home_row, form = self.rows()
        self.assertEqual((home_row["marks"], home_row["path"], home_row["wrong"]), ([MARK.decode()], "/admin/", []))
        self.assertEqual((form["marks"], form["method"], form["path"], form["wrong"]), ([OTHER.decode()], "POST", "/admin/sign-in", []))
        self.assertEqual((form["form_bytes"], form["form_sha256"]), (len(body), sha256(body).hexdigest()))
        self.assertEqual(form["headers"], [["Host", " theavocadoman.com"], ["Content-Type", " application/x-www-form-urlencoded"],
                         ["oRiGiN", "\t https://theavocadoman.com "], ["X-Extra"], ["Content-Length", f" {len(body)}"]])
        back = b"Cookie: " + b"; ".join(cookie.split(b";", 1)[0] for cookie in cookies) + b"; probe=" + MARK
        site = b"Sec-Fetch-Site: same-origin"
        get = self.ask(request(b"/admin/account", headers=(back, site)))
        self.assertEqual(get, self.ask(post(b"/admin/account", b"a=b", headers=(back, site))))
        for row in self.rows()[-2:]:
            self.assertIn(["Cookie", back[7:].decode()], row["headers"])
            self.assertIn(["Sec-Fetch-Site", " same-origin"], row["headers"])
        self.assertIn(b"404 Not Found", self.ask(request(b"/admin", headers=(COOKIE,))))

    def test_duplicate_lengths_and_length_with_transfer_encoding(self):
        self.start()
        body = b"probe=" + MARK
        length = str(len(body)).encode()
        self.ask(post(b"/admin/sign-in", body, (b"Content-Length: " + length, b"cONTENT-LENGTH:\t" + length)))
        chunked = (b"%x\r\n" % len(body)) + body + b"\r\n0\r\n\r\n"
        self.ask(post(b"/admin/sign-in", chunked, (b"Content-Length: " + length, b"Transfer-Encoding: chunked")))
        self.ask(post(b"/admin/sign-in", chunked, (b"Transfer-Encoding: chunked",)))
        first, mixed, clean = self.rows()
        self.assertEqual(first["headers"][-2:], [["Content-Length", " " + length.decode()], ["cONTENT-LENGTH", "\t" + length.decode()]])
        self.assertEqual(first["wrong"], ["duplicate content-length"])
        self.assertEqual(mixed["wrong"], ["content-length with transfer-encoding"])
        self.assertEqual(clean["wrong"], [])
        for row in (first, mixed, clean):
            self.assertEqual((row["marks"], row["form_bytes"], row["form_sha256"]), ([MARK.decode()], len(body), sha256(body).hexdigest()))

    def test_cut_form_and_deliberate_hangup(self):
        self.start()
        body = b"probe=" + MARK
        self.ask(post(b"/admin/code", body, (b"Content-Length: 500",)), cut=True)
        self.assertEqual(self.ask(post(b"/admin/code", body)), b"")
        cut, clean = self.rows()
        self.assertEqual((cut["wrong"], clean["wrong"]), (["body cut off"], []))
        for row in (cut, clean):
            self.assertEqual((row["marks"], row["form_bytes"], row["form_sha256"]), ([MARK.decode()], len(body), sha256(body).hexdigest()))

    def test_two_requests_in_one_write(self):
        self.start()
        self.ask(request(headers=(COOKIE,)) + request(b"/admin/?probe=" + OTHER))
        row, = self.rows()
        self.assertEqual((row["marks"], row["wrong"]), ([MARK.decode()], ["bytes after request"]))

    def test_slow_visitor_does_not_block_a_quick_one_and_times_out(self):
        self.start()
        with self.connect() as slow:
            slow.sendall(post(b"/admin/code", b"", (b"Content-Length: 8",), (b"Origin: https://" + OTHER + b".example",)))
            self.assertIn(b"200 OK", self.ask(request(headers=(COOKIE,))))
            self.assertEqual(len(self.rows()), 1)
            begin = monotonic()
            with self.assertRaises(TimeoutError):
                slow.settimeout(0.3)
                slow.recv(4096)
            slow.settimeout(3.5)
            self.assertEqual(reply(slow), b"")
            self.assertLess(monotonic() - begin, 3.7)
        self.assertEqual(self.rows()[-1]["wrong"], ["time limit"])
        self.assertEqual(self.rows()[-1]["marks"], [OTHER.decode()])

    def test_visitor_limit(self):
        self.start()
        with ExitStack() as close:
            slow = [close.enter_context(self.connect()) for _ in range(8)]
            for sock in slow:
                sock.sendall(b"GET / HTTP/1.1\r\n")
            quick = close.enter_context(self.connect())
            quick.sendall(request(headers=(COOKIE,)))
            quick.settimeout(0.2)
            with self.assertRaises(TimeoutError):
                quick.recv(4096)
            slow[0].shutdown(socket.SHUT_WR)
            quick.settimeout(2)
            self.assertIn(b"200 OK", reply(quick))

    def test_header_limit(self):
        self.start()
        self.ask(request(headers=(COOKIE, b"X-Large: " + b"x" * (16 * 1024))))
        row, = self.rows()
        self.assertIn("headers too large", row["wrong"])

    def test_form_limit(self):
        self.start()
        body = b"probe=" + MARK + b"&x=" + b"x" * (32 * 1024)
        self.ask(post(b"/admin/sign-in", body))
        row, = self.rows()
        self.assertEqual((row["wrong"], row["form_bytes"], row["form_sha256"]),
                         (["body too large"], 32 * 1024, sha256(body[:32 * 1024]).hexdigest()))

    def test_stranger_is_only_a_visit(self):
        self.start()
        words = b"path-canary-1243", b"header-canary-4739", b"form-canary-9062"
        raw = post(b"/admin/" + words[0], b"a=" + words[2], headers=(b"Origin: https://" + words[1] + b".example", b"X-Ignored: " + MARK))
        response = self.ask(raw)
        self.assertIn(b"404 Not Found", response)
        self.assertIn(b"standin-answer-fixed", response)
        row, = self.rows()
        self.assertEqual(set(row), {"when", "visit"})
        self.assertIs(row["visit"], True)
        for word in words + (MARK,):
            self.assertNotIn(word, self.log.read_bytes())
            self.assertNotIn(word, response)

    def test_end_and_table(self):
        self.start("0.025", "--expect", MISSING.decode())
        self.ask(request(headers=(COOKIE,)))
        self.ask(request(b"/admin/?probe=" + MARK))
        self.ask(post(b"/admin/sign-in", b"x", (b"Content-Length: 2",), (b"Cookie: test=" + OTHER,)), cut=True)
        with self.connect() as slow:
            slow.sendall(b"GET / HTTP/1.1\r\n")   # lifetime wins over a request's own clock
            ended, err = self.child.communicate(timeout=2.7)
            self.assertEqual(reply(slow), b"")
        self.assertEqual((self.child.returncode, err), (0, ""))
        self.assertIn(f'{MARK.decode()} | 2 | "/admin/" | 2 | clean', ended)
        self.assertIn(f'{OTHER.decode()} | 1 (exactly once) | "/admin/sign-in" | 1 | body cut off', ended)
        self.assertIn(f"{MISSING.decode()} | 0 (never) | - | 0 | -", ended)
        self.assertIn("Unmarked visits: 1", ended)
        read = subprocess.run([*CLI, "--read", str(self.log), "--expect", MISSING.decode()], capture_output=True, text=True, check=True, timeout=2)
        self.assertEqual(read.stdout, ended)
        self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)
        with self.assertRaises(ConnectionRefusedError):
            self.connect()

    def test_refuses_existing_and_linked_logs(self):
        self.log.write_text("keep me", encoding="utf-8")
        link, linkdir = self.log.with_name("link"), self.log.with_name("linkdir")
        link.symlink_to(self.log.with_name("absent"))
        linkdir.symlink_to(self.log.parent, target_is_directory=True)
        for path in (self.log, link, linkdir / "absent"):
            ran = subprocess.run([*CLI, "--port", "0", "--minutes", "0.01", "--log", str(path)], capture_output=True, timeout=3)
            self.assertNotEqual(ran.returncode, 0)
            self.assertEqual(ran.stdout, b"")
        self.assertEqual(self.log.read_text(encoding="utf-8"), "keep me")
        self.assertFalse(link.exists())   # no target was created

    def test_no_more_than_180_minutes(self):
        ran = subprocess.run([*CLI, "--port", "0", "--minutes", "181", "--log", str(self.log)], capture_output=True, timeout=2)
        self.assertEqual(ran.returncode, 2)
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
        self.assertEqual({n.decode() for n in stand_in.KEEP}, set(named["HANDED_ON"]) | {"content-type", "host", "content-encoding", "content-length", "transfer-encoding"})
        self.assertIn(f'const FORM = "{stand_in.FORM.decode()}"', source)


if __name__ == "__main__":
    unittest.main()
