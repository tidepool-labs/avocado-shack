"""A short-lived witness on the console port. No console data, no sign-in, one request per connection."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
import stat
from threading import Lock
from time import monotonic
from urllib.parse import unquote_to_bytes

HEAD_LIMIT, FORM_LIMIT, VISITORS, SECONDS = 16 * 1024, 32 * 1024, 8, 3
FORM = b"application/x-www-form-urlencoded"
MARK = re.compile(rb"(?<![A-Za-z0-9])standin-[A-Za-z0-9]{16}(?![A-Za-z0-9])")
TOKEN = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
KEEP = {b"host", b"origin", b"sec-fetch-site", b"cookie", b"content-type", b"content-encoding", b"content-length", b"transfer-encoding"}
CSP = "default-src 'none'; style-src 'sha256-F3xa8jOZOTDEo34pEHtUm5HWd6sZjcP+oWCDa7YUOgE='; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
COOKIES = tuple(("Set-Cookie", f"__Host-{name}=standin-answer-{name}; Path=/; Max-Age={age}; Secure; HttpOnly; SameSite=Lax")
                for name, age in (("console", 30 * 86_400), ("device", 365 * 86_400), ("code", 300)))
PAGES = {b"/admin/": (b"GET", b"HEAD"), b"/admin/sign-in": (b"POST",), b"/admin/code": (b"POST",), b"/admin/account": (b"POST", b"GET")}
PAGE = b"<!doctype html><title>Stand-in</title><p>standin-answer-fixed</p>\n"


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
    while (at := buf.find(delimiter)) < 0:
        if len(buf) >= limit:
            break
        fill(sock, end, buf, min(4096, limit - len(buf)), section + " cut off")
    if at < 0 or at + len(delimiter) > limit:
        raise ValueError(section + " too large")
    out = bytes(buf[:at])
    del buf[:at + len(delimiter)]
    return out


def read_head(sock, end, wrong):
    buf = bytearray()
    try:
        lines = through(sock, end, buf, b"\r\n\r\n", HEAD_LIMIT, "headers").split(b"\r\n")
        complete = True
    except ValueError as exc:
        wrong.append(str(exc))
        lines, complete = bytes(buf).split(b"\r\n")[:-1], False
    line, *lines = lines or [b""]
    method, target, version = (line.split(b" ") + [b"", b""])[:3]
    if (line.count(b" ") != 2 or not TOKEN.fullmatch(method) or not re.fullmatch(rb"/[!-~]*", target)
            or b"#" in target or version not in (b"HTTP/1.1", b"HTTP/1.0")):
        wrong.append("bad request line")
    headers = []
    for line in lines:
        name, sep, value = line.partition(b":")
        if not sep or not TOKEN.fullmatch(name):
            wrong.append("bad header line")
            continue
        if re.search(rb"[\x00-\x08\x0a-\x1f\x7f]", value):
            wrong.append("bad header value")
        headers.append((name, value))
    if complete and version == b"HTTP/1.1":
        hosts = [value.strip() for name, value in headers if name.lower() == b"host"]
        if len(hosts) != 1 or not hosts[0]:
            wrong.append("missing or duplicate host")
    return method, target, headers, buf, complete


def read_body(sock, end, values, buf, wrong):
    body = bytearray()
    lengths, codings = values(b"content-length"), values(b"transfer-encoding")
    if len(lengths) > 1 or any(b"," in n for n in lengths):
        wrong.append("duplicate content-length")
    if lengths and codings:
        wrong.append("content-length with transfer-encoding")
    if any(not re.fullmatch(rb"[0-9]+", n) for n in lengths):
        wrong.append("bad content-length")

    def copy(n):
        limit = FORM_LIMIT - len(body)
        over = n > limit
        if over:
            wrong.append("body too large")
            n = limit
        while n:
            if not buf:
                fill(sock, end, buf, 4096, "body cut off")
            k = min(len(buf), n)
            body.extend(buf[:k])
            del buf[:k]
            n -= k
        return over

    budget = HEAD_LIMIT

    def chunk_line():
        nonlocal budget
        line = through(sock, end, buf, b"\r\n", budget, "chunk framing")
        budget -= len(line) + 2
        return line

    try:
        if codings:
            if [v.lower() for v in codings] != [b"chunked"]:
                raise ValueError("unsupported transfer-encoding")
            # Use chunks for inspection even if a length also arrived. Never serve an ambiguous request.
            while True:
                size = chunk_line().partition(b";")[0]
                if not re.fullmatch(rb"[0-9a-fA-F]+", size):
                    raise ValueError("bad chunk size")
                size = int(size, 16)
                if not size:
                    if chunk_line():
                        wrong.append("unexpected trailers")
                        while chunk_line():
                            pass
                    break
                if copy(size):
                    return body
                if chunk_line():
                    raise ValueError("bad chunk ending")
        elif lengths:
            first = lengths[0].split(b",")[0].strip().lstrip(b"0")
            if re.fullmatch(rb"[0-9]*", first):
                if copy(int(first or b"0") if len(first) <= 5 else FORM_LIMIT + 1):
                    return body
            else:
                return body   # no usable boundary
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


def visit(sock, end, log, lock):
    with sock:
        row: dict[str, object] = {"when": datetime.now(timezone.utc).isoformat()}
        wrong = []
        method, target, headers, buf, complete = read_head(sock, end, wrong)

        def values(key):
            return [value.strip(b" \t") for name, value in headers if name.lower() == key]

        types = values(b"content-type")
        if len(types) > 1 or any(b"," in value for value in types):
            wrong.append("duplicate content-type")
        if values(b"content-encoding"):
            wrong.append("content-encoding present")
        body = read_body(sock, end, values, buf, wrong) if complete else b""
        path, _, query = target.partition(b"?")
        sources = [unquote_to_bytes(query.replace(b"+", b" ")), *values(b"cookie"), *values(b"origin")]
        if any(v.strip().lower() == FORM for line in types for v in line.split(b",")):
            sources.append(unquote_to_bytes(bytes(body).replace(b"+", b" ")))
        marks = list(dict.fromkeys(m.decode("ascii") for source in sources for m in MARK.findall(source)))
        if marks:
            row.update(marks=marks, method=method.decode("latin1"), path=path.decode("latin1"),
                       headers=[[n.decode("latin1"), v.decode("latin1")] if n.lower() in KEEP else [n.decode("latin1")] for n, v in headers],
                       form_bytes=len(body), form_sha256=sha256(body).hexdigest(), wrong=list(dict.fromkeys(wrong)))
        else:
            row["visit"] = True
        with lock:
            log.write(json.dumps(row) + "\n")
            log.flush()
        answer(sock, end, method, path, wrong)


def open_log(path, new=False):
    path = Path(path)
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor or ".", directory)
    try:
        for part in path.parent.parts[bool(path.anchor):]:
            child = os.open(part, directory, dir_fd=parent)
            os.close(parent)
            parent = child
        flags = (os.O_RDWR | os.O_EXCL | os.O_CREAT) if new else (os.O_RDONLY | os.O_NONBLOCK)
        fd = os.open(path.name, flags | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("not a regular log")
            if new:
                os.fchmod(fd, 0o600)
            return os.fdopen(fd, "w+" if new else "r", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
    finally:
        os.close(parent)


def table(log, expected):
    counts, strangers = defaultdict(Counter, {mark: Counter() for mark in expected}), 0
    for line in log:
        row = json.loads(line)
        if row.get("visit"):
            strangers += 1
        for mark in row.get("marks", ()):
            counts[mark][row["path"], tuple(row["wrong"])] += 1
    print("Mark | Total | Path | Count | Framing")
    for mark, rows in sorted(counts.items()):
        total = rows.total()
        if not total:
            print(f"{mark} | 0 (never) | - | 0 | -")
        for (path, wrong), n in sorted(rows.items()):
            once = " (exactly once)" if total == 1 else ""
            print(f"{mark} | {total}{once} | {json.dumps(path)} | {n} | {', '.join(wrong) or 'clean'}")
    print(f"Unmarked visits: {strangers}")


def serve(port, minutes, log):
    lock, jobs = Lock(), set()
    with socket.socket() as listener, ThreadPoolExecutor(max_workers=VISITORS) as workers:
        listener.bind(("127.0.0.1", port))
        listener.listen(VISITORS)
        end = monotonic() + minutes * 60
        print(f"Listening on 127.0.0.1:{listener.getsockname()[1]}", flush=True)
        while (left := end - monotonic()) > 0:
            if len(jobs) == VISITORS:
                wait(jobs, timeout=left, return_when=FIRST_COMPLETED)
            else:
                listener.settimeout(min(left, 0.1))
                try:
                    sock, _ = listener.accept()
                except TimeoutError:
                    pass
                else:
                    jobs.add(workers.submit(visit, sock, min(end, monotonic() + SECONDS), log, lock))
            for job in {job for job in jobs if job.done()}:
                jobs.remove(job)
                job.result()
        listener.close()
        for job in jobs:
            job.result()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--port", type=int)
    cli.add_argument("--minutes", type=float)
    cli.add_argument("--log")
    cli.add_argument("--read")
    cli.add_argument("--expect", action="append", default=[], metavar="MARK")
    args = cli.parse_args()
    if any(not MARK.fullmatch(mark.encode("utf-8")) for mark in args.expect):
        cli.error("--expect needs standin- and 16 ASCII letters or digits")
    if args.read is not None:
        if any(v is not None for v in (args.port, args.minutes, args.log)):
            cli.error("--read cannot be used with --port, --log or --minutes")
    elif args.port is None or not 0 <= args.port <= 65535 or not args.log or args.minutes is None or not 0 < args.minutes <= 180:
        cli.error("need --port, --log and 0 < --minutes <= 180")
    try:
        with open_log(args.read if args.read is not None else args.log, new=args.read is None) as log:
            if args.read is None:
                serve(args.port, args.minutes, log)
                log.seek(0)
            table(log, args.expect)
    except (OSError, ValueError, KeyError, TypeError):
        cli.exit(1, "stand-in: could not listen, create a new log or read the table\n")


if __name__ == "__main__":
    main()
