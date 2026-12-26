"""A short-lived witness on the console port. No console data, no sign-in, one request per connection."""
import argparse
from base64 import b64encode
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import socket
import ssl
import stat
import termios
from threading import Lock
from time import monotonic, sleep, time
from urllib.parse import unquote_to_bytes, urlsplit

HEAD_LIMIT, FORM_LIMIT, VISITORS, SECONDS, WINDOW, BACK = 16 * 1024, 32 * 1024, 8, 3, 120, 4
FORM = b"application/x-www-form-urlencoded"
STATUS = re.compile(r"[1-5][0-9]{2}|000|cut|none")   # cut: we hung up on purpose. none: by hand, for a name that nobody answers for
PAIR, BURST = {"71", "72"}, {str(n) for n in range(801, 822)}   # tries that only count together
MARK = re.compile(rb"(?<![A-Za-z0-9])standin-[0-9a-f]{32}(?![A-Za-z0-9])")
TOKEN = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
STYLE = b"p { color: #234; }"
CSP = (f"default-src 'none'; style-src 'sha256-{b64encode(sha256(STYLE).digest()).decode()}'; "
       "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
COOKIES = tuple(("Set-Cookie", f"__Host-{name}=standin-answer-{name}; Path=/; Max-Age={age}; Secure; HttpOnly; SameSite=Lax")
                for name, age in (("console", 30 * 86_400), ("device", 365 * 86_400), ("code", 300)))
PAGES = {b"/admin/": (b"GET", b"HEAD"), b"/admin/sign-in": (b"POST",), b"/admin/code": (b"POST",), b"/admin/account": (b"POST", b"GET")}
PAGE = b"<!doctype html><title>Stand-in</title><style>" + STYLE + b"</style><p>standin-answer-fixed</p>\n"


def make_marks():
    tries = {}

    def add(n, count, status, path, method="GET", body: bytes | None = b"", cookie=True, extra=None):
        key, mark = str(n), "standin-" + token_hex(16)
        headers = {"host": "theavocadoman.com", **(extra or {})}
        if cookie:
            headers["cookie"] = headers.get("cookie", "") + "probe=" + mark
        if body is None:
            body = b"probe=" + mark.encode()
        if method == "POST":
            headers["content-type"] = FORM.decode()
        tries[key] = dict(mark=mark, count=count, status=status.split(), method=method, path=path, headers=headers,
                          size=len(body), hash=sha256(body).hexdigest())

    for n, count, status, path in ((31, 1, "200", "/admin/"), (32, 1, "404", "/admin"),
                                   (61, 2, "200", "/admin/"), (73, 0, "200 404", "/")):
        add(n, count, status, path)
    for n, path in enumerate(("/administrator", "/", "/admin?x", "/admin/other", "/admin/sign-in?x"), 33):
        add(n, 0, "200 404" if n <= 35 else "404" if n == 36 else "400", path)
    for n in (38, 39, 301, 302):   # http is sent on to https by the shop's site, and curl doesn't follow
        add(n, 0, "301 404" if n == 38 else "404 none", "/admin/")
    add(303, 0, "405", "/admin/", "PUT")
    add(304, {"404": 0, "200": 1}, "404 200", "/admin/")
    for n in range(41, 47):
        status = "400" if n < 44 else "400 303" + (" 408" if n == 45 else "")
        add(n, 0 if n < 44 else {"400": 0, "303": 1, "408": 0}, status,
            "/admin/sign-in", "POST", b"a=" + b"0" * 33000 if n == 43 else b"a=b")
    add(51, 0, "400 408", "/admin/sign-in", "POST", b"a=")
    add(53, 0, "cut", "/admin/sign-in", "POST", b"a=")
    add(52, 1, "503", "/admin/code", "POST", None, False)
    add(62, 1, "200", "/admin/account", extra={"origin": "https://theavocadoman.com", "sec-fetch-site": "same-origin",
                                        "cookie": "".join(value.split(";", 1)[0] + "; " for _, value in COOKIES)})
    add(72, 1, "303", "/admin/sign-in", "POST", None, False)
    add(71, 1, "303", "/admin/sign-in", "POST", b"probe=" + tries["72"]["mark"].encode())
    tries["72"]["headers"]["cookie"] = tries["71"]["headers"]["cookie"]
    for n in range(801, 822):
        add(n, {"303": 1, "429": 0} if n < 821 else 1, "303 429" if n < 821 else "303", "/admin/sign-in", "POST", None, False)
    return dict(run=token_hex(16), round=0, tries=tries)

def fill(sock, end, buf, size, cut):
    left = end - monotonic()
    if left <= 0:
        raise ValueError("time limit")
    sock.settimeout(left)
    try:
        part = sock.recv(size)
    except TimeoutError:
        raise ValueError("time limit") from None
    except OSError:
        part = b""   # a reset cuts off the request too
    if not part:
        raise ValueError(cut)
    buf.extend(part)


def through(sock, end, buf, delimiter, limit, section):
    while (at := buf.find(delimiter)) < 0 and len(buf) < limit:
        fill(sock, end, buf, min(4096, limit - len(buf)), section + " cut off")
    if at < 0 or at + len(delimiter) > limit:
        raise ValueError(section + " too large")
    out = bytes(buf[:at])
    del buf[:at + len(delimiter)]
    return out


def read_head(sock, end, wrong):
    buf = bytearray()
    try:
        lines, complete = through(sock, end, buf, b"\r\n\r\n", HEAD_LIMIT, "headers").split(b"\r\n"), True
    except ValueError as exc:
        wrong.append(str(exc))
        lines, complete = bytes(buf).split(b"\r\n")[:-1], False
    line, *lines = lines or [b""]
    method, target, version = (line.split(b" ") + [b"", b""])[:3]
    if (line.count(b" ") != 2 or not TOKEN.fullmatch(method) or not re.fullmatch(rb"/[!-~]*", target)
            or b"#" in target or version not in (b"HTTP/1.1", b"HTTP/1.0")):
        wrong.append("bad request line")
    headers = defaultdict(list)
    for line in lines:
        name, sep, value = line.partition(b":")
        if not sep or not TOKEN.fullmatch(name):
            wrong.append("bad header line")
            continue
        if re.search(rb"[\x00-\x08\x0a-\x1f\x7f]", value):
            wrong.append("bad header value")
        headers[name.lower()].append(value.lstrip(b" \t"))
    hosts = headers[b"host"]
    if complete and version == b"HTTP/1.1" and (len(hosts) != 1 or not hosts[0]):
        wrong.append("missing or duplicate host")
    return method, target, headers, buf, complete


def read_body(sock, end, method, headers, buf, wrong):
    body = bytearray()
    lengths, codings = headers[b"content-length"], headers[b"transfer-encoding"]
    # Handler._form's length, coding and size rules, with the Worker's exact type at this boundary.
    types = headers[b"content-type"]
    if (method == b"POST" or types) and [v.strip(b" \t") for v in types] != [FORM]:
        wrong.append("content-type")
    if headers[b"content-encoding"]:
        wrong.append("content-encoding")
    if len(lengths) > 1 or (method == b"POST" and not lengths):
        wrong.append("content-length count")
    if codings:
        wrong.append("transfer-encoding")
    valid = all(re.fullmatch(rb"[0-9]{1,6}", n) for n in lengths)
    if not valid:
        wrong.append("bad content-length")

    def copy(n):
        over = n > FORM_LIMIT - len(body)
        if over:
            wrong.append("body too large")
            n = FORM_LIMIT - len(body)
        while n:
            if not buf:
                fill(sock, end, buf, 4096, "body cut off")
            k = min(len(buf), n)
            body.extend(buf[:k])
            del buf[:k]
            n -= k
        return over

    try:
        if codings:   # decode only to find a mark; transfer-encoding is already wrong
            if [v.strip().lower() for v in codings] != [b"chunked"]:
                return body
            budget = HEAD_LIMIT
            while True:
                line = through(sock, end, buf, b"\r\n", budget, "chunk framing")
                budget -= len(line) + 4
                size = line.partition(b";")[0]
                if not re.fullmatch(rb"[0-9a-fA-F]+", size) or not (n := int(size, 16)) or copy(n):
                    return body
                through(sock, end, buf, b"\r\n", 2, "chunk ending")
        elif lengths and (not valid or copy(int(lengths[0]))):
            return body
        sock.setblocking(False)
        with suppress(OSError):   # look only at bytes already waiting; never serve a second request
            if buf or sock.recv(1, socket.MSG_PEEK):
                wrong.append("extra bytes seen")
    except ValueError as exc:
        wrong.append(str(exc))
    return body


def answer(sock, end, method, path, wrong, marked):
    status, extra = "404 Not Found", ()
    if wrong:
        status = "400 Bad Request"
    elif method in PAGES.get(path, ()):
        if path == b"/admin/code":
            return   # fully read and logged, then close without answering
        status, extra = {
            b"/admin/sign-in": ("303 See Other", (("Location", "./"),)),
            b"/admin/": ("200 OK", COOKIES if marked else ()), b"/admin/account": ("200 OK", ()),
        }[path]
    head = (f"HTTP/1.1 {status}\r\nConnection: close\r\nX-Stand-In: standin-answer-fixed\r\nContent-Type: text/html; charset=utf-8\r\n"
            f"Cache-Control: no-store, private, max-age=0\r\nContent-Security-Policy: {CSP}\r\nContent-Length: {len(PAGE)}\r\n"
            + "".join(f"{k}: {v}\r\n" for k, v in extra) + "\r\n")
    if (left := end - monotonic()) > 0:
        with suppress(OSError):
            sock.settimeout(left)
            sock.sendall(head.encode("ascii") + (b"" if method == b"HEAD" else PAGE))


def record(file, row):
    file.write(json.dumps(row) + "\n")
    file.flush()


def visit(sock, end, when, marks, log, lock):
    with sock:
        wrong = []
        method, target, headers, buf, complete = read_head(sock, end, wrong)
        body = read_body(sock, end, method, headers, buf, wrong) if complete else b""
        sources = [*headers[b"cookie"], unquote_to_bytes(bytes(body).replace(b"+", b" "))]
        found = {m for source in sources for m in MARK.findall(source) if m in marks}
        checks, fingerprint = {}, sha256(body).hexdigest() if found else None
        for mark in sorted(found):
            n, want = marks[mark]
            checks[n] = {"method": method == want["method"].encode(), "path": target == want["path"].encode(),
                         "form": (len(body), fingerprint) == (want["size"], want["hash"]),
                         **{key: [v.rstrip(b" \t") for v in headers[key.encode()]] == [value.encode()]
                            for key, value in want["headers"].items()}}
        with lock:
            record(log, dict(when=when, tries=checks, framing=wrong) if checks else dict(when=when, visit=True))
        answer(sock, end, method, target.partition(b"?")[0], wrong, bool(found))


def open_log(path, mode="r"):
    path = Path(path)
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor or ".", directory)
    try:
        for part in path.parent.parts[bool(path.anchor):]:
            child = os.open(part, directory, dir_fd=parent)
            os.close(parent)
            parent = child
        flags = {"w+": os.O_RDWR | os.O_EXCL | os.O_CREAT, "a+": os.O_RDWR | os.O_APPEND, "r": os.O_RDONLY}[mode]
        fd = os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError("not a private regular file")
            if mode == "w+":
                os.fchmod(fd, 0o600)
            return os.fdopen(fd, mode, encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
    finally:
        os.close(parent)


def marks_file(file):
    # Keep the lock across reading and claiming a try.
    fcntl.flock(file, fcntl.LOCK_EX)
    file.seek(0)
    manifest = json.loads(next(file, "null"))
    sent, got = {}, defaultdict(list)
    for row in map(json.loads, file):
        if "again" in row and row["round"] == manifest["round"] + 1:
            manifest["round"] = row["round"]
            manifest.setdefault("wrong", []).extend(row["wrong"].items())   # a failure isn't undone by a better round
            for n, want in row["again"].items():
                manifest["tries"][n] = dict(want, round=row["round"])
                sent.pop(n, None)
                got.pop(n, None)
        elif "sent" in row and row["sent"] not in sent:
            sent[row["sent"]] = row["when"]
        elif "got" in row and row["got"] in sent and row["request"] == len(got[row["got"]]) + 1:
            got[row["got"]].append((row["status"], row["when"]))
        else:
            raise ValueError("bad or duplicate marks row")
    return manifest, sent, got

def read_log(log, manifest):
    r, windows, seen, strangers = -1, {}, defaultdict(list), defaultdict(list)
    for i, row in enumerate(map(json.loads, log), 1):
        if "start" in row:
            r = row["round"]
            if row["run"] != manifest["run"] or not r == len(windows) <= manifest["round"] or (r and windows[r - 1][1] is None):
                raise ValueError("wrong log round")
            windows[r] = [row["start"], None]
        elif r < 0 or windows[r][1] is not None:
            raise ValueError("arrival outside a log round")
        elif "end" in row:
            windows[r][1] = row["end"]
        elif row.get("visit"):
            strangers[r].append(row["when"])
        else:
            for n, checks in row["tries"].items():
                seen[r, n].append((i, row["when"], set(row["framing"]) | {k for k, ok in checks.items() if not ok}))
    return windows, seen, strangers

def table(data, manifest, sent, got):
    windows, seen, strangers = data
    results = {}
    for n, want in sorted(manifest["tries"].items(), key=lambda pair: int(pair[0])):
        r, at, statuses = want.get("round", 0), sent.get(n), [status for status, _ in got[n]]
        last = None if at is None else max([at, *(when for _, when in got[n])])   # two requests, or a slow one: until the last answer
        visits, count = seen[r, n], want["count"]
        total, needed = len(visits), 2 if n == "61" else 1
        allowed = [count] if isinstance(count, int) else sorted(set(count[s] for s in want["status"]))
        if isinstance(count, dict) and statuses and statuses[0] in want["status"]:
            allowed = [count[statuses[0]]]
        wrong = {fault for _, _, faults in visits for fault in faults}
        if any(s not in (*want["status"], "000") for s in statuses):
            wrong.add("status")
        if total > max(allowed):
            wrong.add("count")
        if at is not None and any(not at <= when <= last + WINDOW for _, when, _ in visits):
            wrong.add("time")
        start, ended = windows.get(r, (None, None))
        quiet = at is not None and ended is not None and start <= at - WINDOW and last + WINDOW <= ended
        if len(statuses) != needed or at is None:
            result = "unclear"
        elif wrong:
            result = "wrong: " + ", ".join(sorted(wrong))
        elif "000" in statuses or not quiet or any(at - WINDOW <= t <= last + WINDOW for t in strangers[r]):
            result = "unclear"
        else:
            result = "right" if total in allowed else "wrong: count"
        results[n] = (total, " or ".join(map(str, allowed)), result)
    pair = {results[n][2] for n in PAIR}
    r = manifest["tries"]["71"].get("round", 0)
    if "right" in pair and ("unclear" in pair or pair == {"right"} and seen[r, "71"] != seen[r, "72"]):
        for n in PAIR:
            results[n] = (*results[n][:2], "unclear" if "unclear" in pair else "wrong: separate arrivals")
    burst = {results[n][2] for n in BURST}
    if burst == {"right"}:   # a new round needs all of them again, after a quiet minute and within one
        spoiled = got["801"][0][0] == "429" or got["820"][0][1] - sent["801"] > 60
        limited = any(got[n][0][0] == "429" for n in BURST)
        burst = {"unclear" if spoiled else "right" if limited else "wrong: no limit seen"}
        for n in BURST:
            results[n] = (*results[n][:2], *burst)
    elif "unclear" in burst:
        for n in BURST:
            results[n] = (*results[n][:2], "unclear" if results[n][2] == "right" else results[n][2])
    print("Try | Arrived | Expected | Result", *(f"{n} | {a} | {e} | {s}" for n, (a, e, s) in results.items()), sep="\n")
    before = manifest.get("wrong", [])
    print(*(f"Before it was sent again: {n} | {what}" for n, what in before), sep="\n", end="\n" if before else "")
    print(f"All right: {'yes' if not before and all(row[2] == 'right' for row in results.values()) else 'no'}")
    unclear = {n for n, row in results.items() if row[2] == "unclear"}
    for group in (PAIR, BURST):
        unclear |= group if group & unclear else set()
    return unclear, {n: row[2] for n, row in results.items() if row[2].startswith("wrong")}

def alone(port):
    # The door binds but does not listen.
    rows = [line.split() for line in Path("/proc/self/net/tcp").read_text(encoding="ascii").splitlines()[1:]]
    return sum(row[1].endswith(f":{port:04X}") and row[3] == "0A" for row in rows) == 1


def shut_out(listener, second):
    # The other address makes the kernel recheck port sharing, even for sockets already bound.
    second.bind(("127.0.0.2", listener.getsockname()[1]))
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 0)


def serve(port, minutes, log, manifest):
    lock, jobs = Lock(), set()
    r = manifest["round"]
    marks = {want["mark"].encode(): (n, want) for n, want in manifest["tries"].items() if want.get("round", 0) == r}
    with socket.socket() as listener, socket.socket() as second, ThreadPoolExecutor(max_workers=VISITORS) as workers:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)   # shares the port with the door; for another user's program it is taken
        listener.bind(("127.0.0.1", port))
        listener.listen(VISITORS)
        shut_out(listener, second)
        if not alone(listener.getsockname()[1]):   # the console itself, or another stand-in, was there before: the kernel would share the visitors out
            raise ValueError("another server is there")
        end = monotonic() + minutes * 60
        record(log, dict(run=manifest["run"], round=r, start=time()))
        print(f"Listening on 127.0.0.1:{listener.getsockname()[1]}", flush=True)
        while (left := end - monotonic()) > 0:
            if len(jobs) == VISITORS:
                wait(jobs, timeout=left, return_when=FIRST_COMPLETED)
            else:
                listener.settimeout(min(left, 0.1))
                with suppress(TimeoutError):
                    sock, _ = listener.accept()
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)   # else what is left of it keeps the console off the port for a minute
                    jobs.add(workers.submit(visit, sock, min(end, monotonic() + SECONDS), time(), marks, log, lock))
            for job in {job for job in jobs if job.done()}:
                jobs.remove(job)
                job.result()
        stopped = time()
        listener.shutdown(socket.SHUT_RDWR)   # listens no more, still has the port
        for job in jobs:
            job.result()
        record(log, dict(end=stopped))
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sleep(min(BACK, minutes * 60))   # a door that died beside it couldn't come back until now


def cut_off(url, mark):
    """Sends 2 of a form's 30 bytes. `cut` only when the other end took them and gave not one byte back in 5 seconds."""
    to = urlsplit(url)
    head = (f"POST /admin/sign-in HTTP/1.1\r\nHost: {to.netloc}\r\nContent-Type: application/x-www-form-urlencoded\r\n"
            f"Cookie: probe={mark}\r\nContent-Length: 30\r\n\r\na=").encode()
    try:
        sock = socket.create_connection((to.hostname, to.port or {"https": 443, "http": 80}[to.scheme]), 10)
        if to.scheme == "https":
            tls = ssl.create_default_context()
            tls.set_alpn_protocols(["http/1.1"])
            sock = tls.wrap_socket(sock, server_hostname=to.hostname)
        with sock:
            sock.sendall(head)
            sock.settimeout(5)
            try:
                sock.recv(1)   # a byte, or the other end hung up
            except TimeoutError:
                waiting = fcntl.ioctl(sock, termios.TIOCOUTQ, bytes(4))
                return "cut" if waiting == bytes(4) else "000"   # nothing of ours is still on its way
    except OSError:
        pass
    return "000"


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--port", type=int)
    cli.add_argument("--minutes", type=float)
    cli.add_argument("--marks")
    modes = cli.add_mutually_exclusive_group(required=True)
    for flag in ("--log", "--read", "--make"):
        modes.add_argument(flag)
    modes.add_argument("--sent", metavar="NUMBER")
    modes.add_argument("--got", nargs=2, metavar=("NUMBER", "STATUS"))
    modes.add_argument("--cut", nargs=2, metavar=("URL", "MARK"))
    cli.add_argument("--again", nargs="+", metavar="NUMBER")
    args = cli.parse_args()
    if args.log is not None and (args.port is None or not 0 <= args.port <= 65535 or not 0 < (args.minutes or 0) <= 180):
        cli.error("need --port, --log and 0 < --minutes <= 180")
    if args.log is None and (args.port is not None or args.minutes is not None):
        cli.error("only serving uses --port and --minutes")
    if (args.make is None and args.cut is None) == (args.marks is None):
        cli.error("use --make or --cut on its own, otherwise supply --marks")
    if args.again and not args.read:
        cli.error("--again needs --read LOG")
    if args.cut:
        return print(cut_off(*args.cut))
    try:
        if args.make is not None:
            with open_log(args.make, "w+") as file:
                record(file, make_marks())
            return
        with open_log(args.marks, "a+" if args.sent or args.got or args.again else "r") as file:
            manifest, sent, got = marks_file(file)
            r = manifest["round"]
            if args.sent is not None:
                want = manifest["tries"][args.sent]
                if args.sent in sent or want.get("round", 0) != r:
                    cli.error("try already sent or not in this round")
                record(file, dict(sent=args.sent, when=time()))
                print(want["mark"])
            elif args.got:
                n, status = args.got
                if (n not in sent or manifest["tries"][n].get("round", 0) != r
                        or not STATUS.fullmatch(status) or len(got[n]) >= (2 if n == "61" else 1)):
                    cli.error("--got needs a sent try and one status per request")
                record(file, dict(got=n, status=status, request=len(got[n]) + 1, when=time()))
            elif args.log is not None:
                with open_log(args.log, "a+" if r else "w+") as log:
                    fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    log.seek(0)
                    windows, _, _ = read_log(log, manifest)
                    if len(windows) != r or (r and windows[r - 1][1] is None):
                        raise ValueError("log not ready for this round")
                    fcntl.flock(file, fcntl.LOCK_UN)
                    serve(args.port, args.minutes, log, manifest)
                    log.seek(0)
                    manifest, sent, got = marks_file(file)
                    table(read_log(log, manifest), manifest, sent, got)
            else:
                with open_log(args.read) as log:
                    data = read_log(log, manifest)
                unclear, wrong = table(data, manifest, sent, got)
                if args.again:
                    windows, _, _ = data
                    names = set(args.again)
                    if (windows.get(r, (None, None))[1] is None or names - unclear
                            or len(names) != len(args.again) or any(names & group and not group <= names for group in (PAIR, BURST))):
                        cli.error("repeat only unclear tries after the witness ends; 71 and 72 go together, and so do 801 to 821")
                    fresh = make_marks()["tries"]
                    record(file, dict(again={n: fresh[n] for n in args.again}, round=r + 1, wrong={n: wrong[n] for n in args.again if n in wrong}))
    except (OSError, ValueError, KeyError, TypeError):
        cli.exit(1, "stand-in: could not open files, listen or read the table\n")


if __name__ == "__main__":
    main()
