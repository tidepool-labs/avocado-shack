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
import stat
from threading import Lock
from time import monotonic, time
from urllib.parse import unquote_to_bytes

HEAD_LIMIT, FORM_LIMIT, VISITORS, SECONDS, WINDOW = 16 * 1024, 32 * 1024, 8, 3, 120
FORM = b"application/x-www-form-urlencoded"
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

    def add(n, count, path, method="GET", body: bytes | None = b"", cookie=True, extra=None):
        key, mark = str(n), "standin-" + token_hex(16)
        headers = {"host": "theavocadoman.com", **(extra or {})}
        if cookie:
            headers["cookie"] = headers.get("cookie", "") + "probe=" + mark
        if body is None:
            body = b"probe=" + mark.encode()
        if method == "POST":
            headers["content-type"] = FORM.decode()
        tries[key] = dict(mark=mark, count=count, method=method, path=path, headers=headers,
                          size=len(body), hash=sha256(body).hexdigest())

    for n, count, path in ((31, 1, "/admin/"), (32, 1, "/admin"), (61, 2, "/admin/"), (73, 0, "/")):
        add(n, count, path)
    for n, path in enumerate(("/administrator", "/", "/admin?x", "/admin/other", "/admin/sign-in?x"), 33):
        add(n, 0, path)
    for n in (38, 39, 301, 302):
        add(n, 0, "/admin/")   # if seen at the origin at all, its host should be the console's
    add(303, 0, "/admin/", "PUT")
    add(304, [0, 1], "/admin/")
    for n in range(41, 47):
        add(n, 0 if n < 44 else [0, 1], "/admin/sign-in", "POST", b"a=" + b"0" * 33000 if n == 43 else b"a=b")
    add(51, 0, "/admin/sign-in", "POST", b"a=")
    add(52, 1, "/admin/code", "POST", None, False)
    add(62, 1, "/admin/account", extra={"origin": "https://theavocadoman.com", "sec-fetch-site": "same-origin",
                                        "cookie": "".join(value.split(";", 1)[0] + "; " for _, value in COOKIES)})
    add(72, 1, "/admin/sign-in", "POST", None, False)
    add(71, 1, "/admin/sign-in", "POST", b"probe=" + tries["72"]["mark"].encode())
    tries["72"]["headers"]["cookie"] = tries["71"]["headers"]["cookie"]
    for n in range(801, 822):
        add(n, {"303": 1, "429": 0} if n < 821 else 1, "/admin/sign-in", "POST", None, False)
    return dict(run=token_hex(16), tries=tries)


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
                wrong.append("bytes after request")
    except ValueError as exc:
        wrong.append(str(exc))
    return body


def answer(sock, end, method, path, wrong):
    status, extra = "404 Not Found", ()
    if wrong:
        status = "400 Bad Request"
    elif method in PAGES.get(path, ()):
        if path == b"/admin/code":
            return   # fully read and logged, then close without answering
        status, extra = {
            b"/admin/sign-in": ("303 See Other", (("Location", "./"),)),
            b"/admin/": ("200 OK", COOKIES), b"/admin/account": ("200 OK", ()),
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
        answer(sock, end, method, target.partition(b"?")[0], wrong)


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
    """What is in it. The file stays locked until it is closed or let go, so between a look and the line that follows from it nobody else adds one."""
    fcntl.flock(file, fcntl.LOCK_EX)
    file.seek(0)
    manifest = json.loads(next(file, "null"))
    rows = list(map(json.loads, file))
    sent = {row["sent"]: row["when"] for row in rows if "sent" in row}
    rates = {row["rate"]: row["count"] for row in rows if "rate" in row}
    if len(sent) + len(rates) != len(rows):   # two for one try, or something else: no table is made of that
        raise ValueError("a try is there twice")
    return manifest, sent, rates


def table(log, manifest, sent, rates):
    start = json.loads(next(log, "null"))
    if start["run"] != manifest["run"]:
        raise ValueError("wrong marks file")
    ended, seen, strangers = None, defaultdict(list), []
    for row in map(json.loads, log):
        if "end" in row:
            ended = row["end"]
        elif row.get("visit"):
            strangers.append(row["when"])
        else:
            for n, checks in row["tries"].items():
                seen[n].append((row["when"], set(row["framing"]) | {k for k, ok in checks.items() if not ok}))
    all_right = True
    print("Try | Arrived | Expected | Result")
    for n, want in sorted(manifest["tries"].items(), key=lambda pair: int(pair[0])):
        count, total, at = rates.get(n, want["count"]), len(seen[n]), sent.get(n)
        allowed = count if isinstance(count, list) else [count] if isinstance(count, int) else []
        wrong = {fault for _, faults in seen[n] for fault in faults}
        if allowed and total > max(allowed):
            wrong.add("count")
        if at is not None and any(not at <= when <= at + WINDOW for when, _ in seen[n]):
            wrong.add("time")
        timed = at is not None and ended is not None and start["start"] <= at <= ended
        quiet = at is not None and ended is not None and start["start"] <= at - WINDOW <= at + WINDOW <= ended \
            and not any(abs(at - t) <= WINDOW for t in strangers)
        if wrong:
            result = "wrong: " + ", ".join(sorted(wrong))
        elif not allowed or not timed or ((not total or total < min(allowed)) and not quiet):
            result = "unclear, send it again"
        else:
            result = "right" if total in allowed else "wrong: count"
        all_right &= result == "right"
        print(f"{n} | {total} | {' or '.join(map(str, allowed)) or 'needs status'} | {result}")
    print(f"All right: {'yes' if all_right else 'no'}")


def alone(port):
    """Whether only one socket listens on this port. The door (STAND-IN.md) has it too, but doesn't listen, so it isn't in the kernel's list."""
    rows = [line.split() for line in Path("/proc/self/net/tcp").read_text(encoding="ascii").splitlines()[1:]]
    return sum(row[1].endswith(f":{port:04X}") and row[3] == "0A" for row in rows) == 1


def shut_out(listener, second):
    """From here on the kernel lets nobody else bind or listen on this port, not even another program of ours, also not one that was bound before.
    `second`: a socket at another address that doesn't share the port. Without one the kernel goes by what it remembers and doesn't ask the listener."""
    second.bind(("127.0.0.2", listener.getsockname()[1]))
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 0)


def serve(port, minutes, log, manifest):
    lock, jobs = Lock(), set()
    marks = {want["mark"].encode(): (n, want) for n, want in manifest["tries"].items()}
    with socket.socket() as listener, socket.socket() as second, ThreadPoolExecutor(max_workers=VISITORS) as workers:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)   # shares the port with the door; for another user's program it is taken
        listener.bind(("127.0.0.1", port))
        listener.listen(VISITORS)
        shut_out(listener, second)
        if not alone(listener.getsockname()[1]):   # the console itself, or another stand-in, was there before: the kernel would share the visitors out
            raise ValueError("another server is there")
        end = monotonic() + minutes * 60
        record(log, dict(run=manifest["run"], start=time()))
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
        listener.close()
        for job in jobs:
            job.result()
        record(log, dict(end=stopped))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--port", type=int)
    cli.add_argument("--minutes", type=float)
    cli.add_argument("--marks")
    modes = cli.add_mutually_exclusive_group(required=True)
    modes.add_argument("--log")
    modes.add_argument("--read")
    modes.add_argument("--make")
    modes.add_argument("--sent", metavar="NUMBER")
    modes.add_argument("--rate", nargs=2, metavar=("NUMBER", "STATUS"))
    args = cli.parse_args()
    if args.log is not None and (args.port is None or not 0 <= args.port <= 65535 or not 0 < (args.minutes or 0) <= 180):
        cli.error("need --port, --log and 0 < --minutes <= 180")
    if args.log is None and (args.port is not None or args.minutes is not None):
        cli.error("only serving uses --port and --minutes")
    if (args.make is None) == (args.marks is None):
        cli.error("use --make on its own, otherwise supply --marks")
    try:
        if args.make is not None:
            with open_log(args.make, "w+") as file:
                record(file, make_marks())
            return
        with open_log(args.marks, "a+" if args.sent is not None or args.rate else "r") as file:
            manifest, sent, rates = marks_file(file)
            if args.sent is not None:
                want = manifest["tries"][args.sent]
                if args.sent in sent:
                    cli.error("try already sent; use a fresh marks file and log to repeat")
                record(file, dict(sent=args.sent, when=time()))
                print(want["mark"])
            elif args.rate:
                n, status = args.rate
                counts = manifest["tries"][n]["count"]
                if n not in sent or n in rates or not isinstance(counts, dict) or status not in counts:
                    cli.error("--rate needs a sent try from 801 to 820 and status 303 or 429, once")
                record(file, dict(rate=n, count=counts[status]))
            else:
                with open_log(args.log if args.log is not None else args.read, "w+" if args.log is not None else "r") as log:
                    if args.log is not None:
                        fcntl.flock(file, fcntl.LOCK_UN)   # --sent needs it while this listens
                        serve(args.port, args.minutes, log, manifest)
                        log.seek(0)
                        manifest, sent, rates = marks_file(file)
                    table(log, manifest, sent, rates)
    except (OSError, ValueError, KeyError, TypeError):
        cli.exit(1, "stand-in: could not open files, listen or read the table\n")


if __name__ == "__main__":
    main()
