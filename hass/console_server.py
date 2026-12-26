#!/usr/bin/env python3
"""AGE-8149: the small server behind /admin, the owners' console. Built, off: no unit starts it, and without a `console` block in Hass's own
settings every page is the same fixed refusal.

    python3 -B -I hass/console_server.py serve --host host.json      python3 -B hass/console_server.py check --host host.json
    python3 -B -I hass/console_server.py hold --host host.json
    python3 -B hass/console_server.py off --host host.json        python3 -B hass/console_server.py out --name mike --host host.json

`off` switches the console off, `out` takes one person out of it. Both change the settings while they are alone with the sign-in file, so no sign-in
can be kept between the last look at the settings and the change, and both end every session, link, code and remembered device of those concerned.
That comes first. "failed" means: they may be signed out, but the settings may be the old ones; do it again. When it goes on failing, something holds the
sign-in file: stop the server, then do it again. A sign-in file that is damaged is set aside: then everybody is signed out and begins with a new link.
After a suspected break-in, take down the outside routes, stop the console and check that its cgroup is empty, then use `off --fresh`.
It switches off, sets the whole console folder aside without opening it, then checks the port. See docs/hass/OWNER-DASHBOARD.md.
Editing the file by hand also counts from the next look on, but it ends nothing and has no such lock: use the commands.

It listens on 127.0.0.1 only. `hold` keeps the port when the server is down, without listening. The website is plain files and can't check a sign-in, so one day the path /admin alone is passed on to here; that is
Graham's own step. What a visitor sees is decided by hass/owner_dashboard/signin.py; this file carries requests to it and texts to the outbox.
It can't write to the till: it reads a separate copy, not Hass's cache, and has no key. Before it listens, `serve` shuts itself in (hass/confine.py): it can
read the system, this code, Hass's settings and <state>/console-till; write only in <state>/console; answer on its one port, open no other connection of any
kind and run no program. So it could not read a key file or anybody's chat if somebody made it try. Its texts are files in that folder; Hass collects and sends them (console_words.collect).
Where the kernel can't do that, it doesn't start.

`settings.console` in <state>/config.json: {"on": true, "site": "https://shop.example", "port": 8471, "people": {"mike": "<his chat>"}}. A person's
chat must be one that Hass already knows as an owner's or as Graham's own. All but the port is read again for every request: switching off, or
taking a person out, works at once.

- Only for the site's own host name, only under /admin. A form is read only for a page that takes one, up to MAX_FORM bytes.
- At most VISITORS at a time; one more is hung up on. Each has SECONDS for everything: sending, waiting for his turn or for our files, the
  answer. After that nothing he asked for is done any more and his place is free (up to 5 seconds later when he waits for the saved till data, which is only read).
- Posted forms are handled one after the other. The store makes a code and has it texted in one step, so the last text he gets has the code that works.
- Passwords, which anybody can try, have a line of their own: TRIES_AT_ONCE of the places at most, and TRIES in TRIES_IN seconds from everybody together.
  Who comes on top of that sees the page a wrong password gives, and nothing was looked at. So a crowd at the password can't stop a link, a passkey or a code.
- The answer to a password comes at a full ANSWER second after its turn began. What we did in that time (no such name, a lock, wrong, right) can't be told from it.
- The settings count again when it is his turn and right before anything is kept or texted: a form that waited while the console was switched off, or
  while its person was taken out, does nothing.
- `tell` leaves the text as a file for Hass and returns; he puts it in his outbox and sends it. So no page waits for his files, and the console never
  opens the one with the chats. The text is not written to the transcript: the six digits in it are nothing for a chat history. They are worth nothing
  without the cookie of the browser that asked, and nothing at all after five minutes.
- The log has the method, the page and what came of it. Never a name, a query, a form, a cookie, an address or an error's text.
"""
import argparse
import collections
import errno
import json
import logging
import math
import os
import re
import signal
import socket
import sqlite3
import struct
import sys
import sysconfig
import threading
import time
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import TZPATH

import cryptography
from cryptography.hazmat.backends import default_backend

if __package__ in (None, ""): sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hass import confine, console_passkeys, console_store, console_words, conversation, editor, host  # noqa: E402
from hass.clover import cache, console_copy  # noqa: E402
from hass.clover.config import from_settings  # noqa: E402
from hass.owner_dashboard import DashboardConfig, signin, views  # noqa: E402

LOG = logging.getLogger("hass.console")
MOUNT = "/admin"
ROOT, SYSTEM = Path(__file__).resolve().parents[1], ("/dev/urandom", "/etc/localtime")
MAX_FORM, MAX_FIELDS, VISITORS, SECONDS = 32 * 1024, 12, 8, 20
TRIES_AT_ONCE, TRIES, TRIES_IN, ANSWER = 3, 30, 300, 1.0   # ANSWER: many times what a check takes (0.07 seconds)
FORM = "application/x-www-form-urlencoded"
NAME = re.compile(r"[a-z][a-z'-]{0,19}")
TCP_TABLE = "/proc/self/net/tcp"
TCP_HEAD = "sl local_address rem_address st tx_queue rx_queue tr tm->when retrnsmt uid timeout inode".split()
TCP_ROW = re.compile(r" *[0-9]+: +([0-9A-F]{8}:[0-9A-F]{4}) +([0-9A-F]{8}:[0-9A-F]{4}) +[0-9A-F]{2} +[0-9A-F]{8}:[0-9A-F]{8}"
                     r" +[0-9A-F]{2}:[0-9A-F]{8} +[0-9A-F]{8} +([0-9]+) +[0-9]+ +([0-9]+)(?: +[ -~]*)?\n")
LOOPBACK = "127.0.0.1"
NETLINK_SOCK_DIAG, SOCK_DIAG_BY_FAMILY, TCP_BOUND_INACTIVE, TCP_CLOSE, TCP_LISTEN = 4, 20, 13, 7, 10
NL_HEADER = struct.Struct("=IHHII")
NL_REQUEST, NL_DUMP, NL_DUMP_INTR, NL_DONE = 1, 0x300, 0x10, 3


class Off(Exception):
    """The console is off, or its settings can't be used. The text is a field name, never a value."""


class Door(OSError):
    """The port cannot be shared with its holder, or a server already has it."""


def _port(port):
    if type(port) is not int or not 1024 <= port <= 65535:
        raise Off("port")
    return port


def _hold_port(state):
    try:
        data = conversation._config_bytes(state)
        return _port(json.loads(data)["settings"]["console"]["port"] if data is not None else None)
    except (conversation.ConfigError, OSError, ValueError, KeyError, TypeError, RecursionError):
        raise Off("port") from None


def _bound(port):
    door = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        door.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        door.bind((LOOPBACK, port))
    except OSError:
        door.close()
        raise
    return door


def _hold(port):
    try:
        door = _bound(port)
    except OSError as exc:
        raise Door("port taken" if exc.errno == errno.EADDRINUSE else "bind failed") from None
    with door:
        confine.close_extra(door.fileno())
        address = os.environ.get("NOTIFY_SOCKET", "")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) if address else nullcontext() as notice:
            if notice is not None:
                notice.connect("\0" + address[1:] if address.startswith("@") else address)
            confine.shut_in([], [])
            if notice is not None:
                notice.sendall(b"READY=1")
        signal.pause()   # SIGTERM ends the process; nothing to read or poll


def _at_the_port(sock):
    """(whether a holder of ours is there, whether another server listens there), beside `sock`. The kernel is asked for the sockets bound to this port;
    the uid and inode are his, not a file or a message from a local user. No lock file for the second: Hass's editor and his backup lock the state folder itself."""
    port = sock.getsockname()[1]
    uid, own_inode = os.geteuid(), os.fstat(sock.fileno()).st_ino & 0xffffffff
    ends = struct.pack("!HH", port, 0) + socket.inet_aton(LOOPBACK) + bytes(28)
    # inet_diag_req_v2: family, protocol, extensions, pad, states, and the socket id (ends, interface, any cookie).
    query = struct.pack("=BBBBI", socket.AF_INET, socket.IPPROTO_TCP, 0, 0, 1 << TCP_BOUND_INACTIVE | 1 << TCP_LISTEN) + ends + bytes(4) + b"\xff" * 8
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_SOCK_DIAG) as diag:
        diag.settimeout(2)
        diag.sendto(NL_HEADER.pack(NL_HEADER.size + len(query), SOCK_DIAG_BY_FAMILY, NL_REQUEST | NL_DUMP, 1, 0) + query, (0, 0))
        holder = server = False
        while True:
            data, source = diag.recvfrom(65536)
            if source != (0, 0):
                raise Door("can't check holder")
            while len(data) >= NL_HEADER.size:
                size, kind, flags, sequence, _ = NL_HEADER.unpack_from(data)
                if not NL_HEADER.size <= size <= len(data) or flags & NL_DUMP_INTR or sequence != 1:
                    raise Door("can't check holder")
                msg, data = data[NL_HEADER.size:size], data[(size + 3) & ~3:]
                if kind == NL_DONE and not data and msg == bytes(4):
                    return holder, server
                if kind != SOCK_DIAG_BY_FAMILY or len(msg) < 72:
                    raise Door("can't check holder")
                owner, inode = struct.unpack_from("=II", msg, 64)   # inet_diag_msg ends with uid and inode, before any attributes
                if msg[0] == socket.AF_INET and msg[4:40] == ends and owner == uid and inode not in (0, own_inode):
                    holder, server = holder or msg[1] == TCP_CLOSE, server or msg[1] == TCP_LISTEN
            if data:
                raise Door("can't check holder")


def settings(state):
    """(site, port, {name: chat}, passwords) from the settings as they are now, or Off."""
    try:
        known = conversation.load_settings(state)
        block = json.loads(conversation._config_bytes(state).decode("utf-8"))["settings"].get("console")
    except (conversation.ConfigError, OSError, ValueError, KeyError, AttributeError):
        raise Off("settings") from None
    if not isinstance(block, dict) or block.get("on") is not True:
        raise Off("off")
    site, port, people = block.get("site"), block.get("port"), block.get("people")
    if set(block) - {"passwords"} != {"on", "site", "port", "people"}:
        raise Off("console")
    passwords = block.get("passwords", False)
    if type(passwords) is not bool:
        raise Off("passwords")
    try:
        console_passkeys.Passkeys(state, site)
    except (ValueError, TypeError, AttributeError):
        raise Off("site") from None
    _port(port)
    chats = {known["ownerChat"], *known.get("ownerChats", ()), *((known["gChat"],) if "gChat" in known else ())}
    if not isinstance(people, dict) or not people or not all(NAME.fullmatch(n) and isinstance(c, str) and c in chats and ";-;" in c for n, c in people.items()) \
            or len(set(people.values())) != len(people):
        raise Off("people")
    return site, port, people, passwords


def shut(state, name=None):
    """Off for everybody, or the person `name` taken out, after everything of theirs has ended. Returns how many phones were signed in, or Off."""
    path = Path(state) / "config.json"
    chat = settings(state)[2].get(name) if name else None
    if name and chat is None:
        raise Off("people")

    def change():
        try:
            doc = json.loads(conversation._config_bytes(state).decode("utf-8"))
            block = doc["settings"]["console"]
            if name is None:
                block["on"] = False
            elif block["people"].pop(name) != chat or not block["people"]:   # the last one: that is `off`
                raise Off("people")
        except (conversation.ConfigError, AttributeError, KeyError, TypeError, ValueError):
            raise Off("settings") from None
        return lambda: editor._write_json(path, doc)
    store = console_store.Store(state)
    try:
        return store.shut(change, chat)
    except (console_store.StoreUnsafe, sqlite3.Error) as exc:   # of the sign-in file only. When the settings can't be written, that file is healthy and stays
        if console_store.passes(exc):   # somebody is using it: do it again
            raise
        store.set_aside()   # the file can't be used. This has to work without it
        return store.shut(change, chat)


def _taken(port):
    """Whether a process here still listens on the console's port or has a visitor on it. From the kernel's own list: trying to bind it would also fail for a
    minute after a stop, because of connections that are over. Those are in the list too, but no process has them any more: their inode is 0."""
    with open("/proc/net/tcp", encoding="ascii") as fh:
        rows = [line.split() for line in fh][1:]
    return any(row[1].endswith(f":{port:04X}") and row[9] != "0" for row in rows)


def shut_fresh(state):
    """Off, for when somebody may have been inside: without the sign-in file, which he could have changed or could be holding. The settings, then the whole
    folder, then a look at the port. Returns the step that is left, or None."""
    try:
        data = conversation._config_bytes(state)
        if data is None:
            return "settings"
        doc = json.loads(data.decode("utf-8"))
        block = doc["settings"].get("console")
        if isinstance(block, dict) and block.get("on") is not False:
            block["on"] = False
            editor._write_json(Path(state) / "config.json", doc)
    except (conversation.ConfigError, OSError, ValueError, AttributeError, KeyError, TypeError, RecursionError):
        return "settings"
    try:
        console_store.Store(state).set_aside()
    except FileNotFoundError:   # already gone
        pass
    except OSError:
        return "folder"
    port = block.get("port") if isinstance(block, dict) else None
    if type(port) is not int or not 1024 <= port <= 65535:
        return "port"
    try:
        return "port" if _taken(port) else None
    except (OSError, ValueError, IndexError):   # can't be told: then it is not "ok"
        return "port"


def _made(paths):
    """{path: which file that is now, or None}. Looking is allowed from inside, also when reading isn't."""
    found = {}
    for path in paths:
        try:
            st = os.stat(path)
            found[path] = st.st_dev, st.st_ino
        except OSError:
            found[path] = None
    return found


class Console:
    """One request in, one views.Response out."""

    def __init__(self, state, identity, tell, clock=lambda: datetime.now(timezone.utc)):
        self.state, self.tell, self.clock = Path(state), tell, clock
        self.identity, self._forms, self._passwords = identity, threading.Lock(), threading.Lock()
        self._at_once, self._tries, self._counting = threading.BoundedSemaphore(TRIES_AT_ONCE), collections.deque(), threading.Lock()

    def _may_try(self):
        """Whether one more password is looked at. Counted for all visitors together: who somebody is, or which name he typed, plays no part."""
        with self._counting:
            now = time.monotonic()
            while self._tries and self._tries[0] <= now - TRIES_IN:
                self._tries.popleft()
            if len(self._tries) >= TRIES:
                return False
            self._tries.append(now)
            return True

    def answer(self, method, target, headers, body, until):
        """`body` reads the posted form (bytes), or raises ValueError; it is called only for a page that takes one. At `until` (time.monotonic) his
        time is up: TimeoutError, and nothing is kept or texted after it."""
        try:
            site, _, people, passwords = asked = settings(self.state)
        except Off:
            return views.DENIED
        if [v.casefold() for n, v in headers if n.lower() == "host"] != [urlsplit(site).netloc.casefold()]:
            return views.DENIED
        path, _, query = target.partition("?")
        if path == MOUNT:   # its links are relative
            return views.Response(308, b"", "shown", views.PRIVATE_HEADERS + (("Location", MOUNT + "/"),))
        if not path.startswith(MOUNT + "/"):
            return views.NOT_FOUND
        path, form = path.removeprefix(MOUNT), ()
        if not passwords and path in signin.PASSWORD_PAGES:
            return views.NOT_FOUND
        try:
            query = _pairs(query)
            if method == "POST" and signin.PAGES.get(path, (None, None))[1] is not None:
                form = _pairs(body().decode("ascii"))
        except ValueError:
            return views.BAD_REQUEST
        config = DashboardConfig(enabled=True, owners=frozenset(people.values()))

        def left():
            """The seconds he has left. Raises when there are none, or when the settings are not the ones he was let in with."""
            seconds = until - time.monotonic()
            if seconds <= 0:
                raise TimeoutError
            if settings(self.state) != asked:
                raise Off("changed")
            return seconds

        def tell(*text, **more):
            left()
            self.tell(*text, **more)

        def page():
            left()
            sources = {"till": views.ConsoleTillSource(self.state, self.identity, history=path in ("/item", "/sells"))}
            got = signin.front(views.Request(method, path, query, headers), form, now=self.clock(), config=config,
                               store=console_passkeys.Passkeys(self.state, site, left, config.owners), sources=sources, people=people, tell=tell, passwords=passwords)
            left()   # signin makes a page of every error, also of these two
            return got
        try:
            if method != "POST":
                return page()
            if path != "/password":
                with _turn(self._forms, until):   # the form is read by now, so nobody waits for a slow visitor here
                    return page()
            if not self._at_once.acquire(blocking=False):
                return signin.not_checked()
            try:
                if not self._may_try():
                    return signin.not_checked()
                with _turn(self._passwords, until):
                    began = time.monotonic()
                    got = page()
                if ANSWER:   # not in his turn: the next one needn't wait for it
                    took = time.monotonic() - began
                    time.sleep(max(0, min(ANSWER * math.ceil(took / ANSWER) - took, until - time.monotonic())))
                    left()
                return got
            finally:
                self._at_once.release()
        except Off:
            return views.DENIED


@contextmanager
def _turn(line, until):
    if not line.acquire(timeout=max(0, until - time.monotonic())):
        raise TimeoutError
    try:
        yield
    finally:
        line.release()


def _pairs(text):
    return tuple(parse_qsl(text, keep_blank_values=True, errors="strict", max_num_fields=MAX_FIELDS)) if text else ()


class Handler(BaseHTTPRequestHandler):
    timeout = 10   # for one read or write; SECONDS is for all of them
    server_version, sys_version = "hass", ""

    def setup(self):
        super().setup()
        self._until = time.monotonic() + SECONDS
        self._deadline = threading.Timer(SECONDS, self._hang_up)
        self._deadline.daemon = True
        self._deadline.start()

    def finish(self):
        try:
            super().finish()
        finally:
            self._deadline.cancel()

    def _hang_up(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)   # what reads or writes there ends now
        except OSError:
            pass   # he is gone already

    def log_message(self, *args): pass

    def send_error(self, code, message=None, explain=None):   # the usual page repeats what was asked
        self._send(views.BAD_REQUEST)

    def _send(self, got):
        self.close_connection = True
        self.send_response(got.status)
        for pair in got.headers:
            self.send_header(*pair)
        if self.command == "HEAD":
            return self.end_headers()
        self.send_header("Content-Length", str(len(got.body)))
        self.end_headers()
        self.wfile.write(got.body)

    def _form(self):
        length, kind, coded = (self.headers.get_all(name) or [] for name in ("Content-Length", "Content-Type", "Content-Encoding"))
        if self.headers.get_all("Transfer-Encoding") or coded or len(kind) != 1 or len(length) != 1 or not re.fullmatch(r"[0-9]{1,6}", length[0]) or int(length[0]) > MAX_FORM \
                or self.headers.get_content_type() != FORM:
            raise ValueError("form")
        form = self.rfile.read(int(length[0]))
        if len(form) != int(length[0]):   # hung up half way
            raise ValueError("form")
        return form

    def _answer(self):
        try:
            got = self.server.console.answer(self.command, self.path, tuple(self.headers.items()), self._form, self._until)
        except TimeoutError:
            raise   # http.server hangs up
        except Exception as exc:  # noqa: BLE001 - class name only
            LOG.error("request failed: %s", type(exc).__name__)
            got = views.FAILED
        page = self.path.partition("?")[0].removeprefix(MOUNT)
        LOG.info("%s %s %s %s", self.command, page if page in signin.PAGES or page in views.ROUTES else "-", got.status, got.outcome)
        self._send(got)

    do_GET = do_HEAD = do_POST = _answer


def _own_peer(table, peer, local, uid):
    """Look for the client's socket, not the one we accepted. The kernel prints the IPv4 bytes as a native integer, and the port as a number."""
    def endpoint(address):
        ip, port = address
        return f"{int.from_bytes(socket.inet_aton(ip), sys.byteorder):08X}:{port:04X}"

    if next(table, "").split() != TCP_HEAD:
        return False
    ends, found = (endpoint(peer), endpoint(local)), None
    for line in table:
        row = TCP_ROW.fullmatch(line)
        if row is None:
            return False
        client, server, owner, inode = row.groups()
        if (client, server) == ends:
            if found is not None:
                return False
            found = int(owner) == uid and int(inode) != 0   # a socket with no inode has no owner to check
    return found is True


class Server(ThreadingHTTPServer):
    daemon_threads, request_queue_size, allow_reuse_port = True, 16, True

    def __init__(self, port, console, reads=None, *, defer_peer_table=False):
        """`reads`: the files of Hass this process may read, as _made() saw them before. The right is for that very file: when another one took its place, the server ends
        (`replaced`) and is started again. Until then it can't read the new one, so it refuses."""
        self.console, self._places = console, threading.BoundedSemaphore(VISITORS)
        self._reads, self.replaced = reads or {}, False
        self._peer_table, self._uid, self._peer_warning = None, os.geteuid(), -float("inf")
        super().__init__((LOOPBACK, port), Handler, bind_and_activate=False)
        try:
            self.server_bind()
            self.server_activate()   # listen first, then look: of two that start at once, at least one sees the other
            holder, server = _at_the_port(self.socket)
            if server:
                raise Door("server already running")
            if not holder:
                raise Door("holder missing")
        except OSError as exc:
            self.server_close()
            if isinstance(exc, Door):
                raise
            why = "port taken" if exc.errno == errno.EADDRINUSE else "cannot start"
            raise Door(why) from None
        try:
            if not defer_peer_table:
                self.open_peer_table()
        except OSError:
            self.server_close()
            raise

    def open_peer_table(self):
        self._peer_table = os.open(TCP_TABLE, os.O_RDONLY | os.O_CLOEXEC)

    def server_close(self):
        super().server_close()
        if self._peer_table is not None:
            os.close(self._peer_table)
            self._peer_table = None

    def verify_request(self, request, client_address):
        # Only the accept thread reads this fd, before a visitor gets a place. The table can move during a scan; try one fresh scan if it did not let him in.
        # The socket is bound to one IPv4 address, so server_address is the local end of every accepted socket.
        for _ in range(2):
            if self._peer_table is None:
                break
            try:
                with open(self._peer_table, encoding="ascii", closefd=False, newline="\n") as table:
                    table.seek(0)
                    if _own_peer(table, client_address, self.server_address, self._uid):
                        return True
            except (OSError, ValueError):
                pass
        now = time.monotonic()
        if now - self._peer_warning >= 60:
            self._peer_warning = now
            LOG.warning("local connection refused")
        return False

    def service_actions(self):   # twice a second
        if not self.replaced and _made(self._reads) != self._reads:
            self.replaced = True
            threading.Thread(target=self.shutdown).start()

    def process_request(self, request, client_address):
        if not self._places.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:   # no thread was started, so none gives the place back
            self._places.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._places.release()

    def handle_error(self, request, client_address):
        LOG.warning("request failed: %s", sys.exc_info()[0].__name__)


def _runtime_reads():
    """Only the parts of this Python install we use, not its prefixes or import search path."""
    default_backend()   # passkey validation can load the OpenSSL backend and its provider on first use
    stdlib = Path(sysconfig.get_path("stdlib"))
    files = [p for p in stdlib.iterdir() if p.name in sys.stdlib_module_names or p.suffix == ".py" and p.stem in sys.stdlib_module_names]
    files.append(stdlib / "lib-dynload")   # DESTSHARED can still name the build prefix in a relocated Python
    if dynload := sysconfig.get_config_var("DESTSHARED"):
        files.append(Path(dynload))
    files.extend(Path(p) for p in SYSTEM)
    files.extend(Path(p) / "America/Los_Angeles" for p in TZPATH)
    files.append(Path(cryptography.__file__).parent)
    with open("/proc/self/maps") as maps:
        for line in maps:
            parts = line.rstrip("\n").split(maxsplit=5)
            if len(parts) == 6 and "x" in parts[1] and parts[5].startswith("/") and not parts[5].endswith(" (deleted)"):
                path = Path(parts[5])
                if path.suffix == ".so" or ".so." in path.name:
                    files.append(path)
    # System packages can live behind distro aliases such as /lib. shut_in still opens each resolved path with no links.
    return sorted({p.resolve() for p in files if p.exists()}) + [ROOT / "hass"]   # the pages' templates, CSS and scripts are here too


def main(argv=None):
    ap = argparse.ArgumentParser(prog="hass/console_server.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("serve", "hold", "check", "off", "out"))
    ap.add_argument("--name")
    ap.add_argument("--host", required=True)
    ap.add_argument("--fresh", action="store_true")
    args = ap.parse_args(argv)
    if args.fresh and args.cmd != "off":
        ap.error("--fresh is only for off")
    try:
        if args.cmd == "hold":
            if args.name:
                raise Off("name")
            state = host._private_json(args.host).get("state")
            if not isinstance(state, str) or not state or "\0" in state:
                raise host.HostConfigError(["state"])
            if not sys.flags.isolated:
                raise confine.Unconfined(0, "not isolated")
            _hold(_hold_port(state))
            return 0
        cfg = host.load_host(args.host)
        if (args.cmd == "out") != bool(args.name):
            raise Off("name")
        if args.fresh:
            left = shut_fresh(cfg["state"])
            print(json.dumps({"result": "failed", "why": left} if left else {"result": "ok"}))
            return 1 if left else 0
        if args.cmd in ("off", "out"):
            print(json.dumps({"result": "ok", "signedOut": shut(cfg["state"], args.name)}))
            return 0
        if cfg.get("clover") is None:
            raise Off("clover")
        _, port, people, _ = settings(cfg["state"])
    except host.HostConfigError as exc:
        if args.fresh:
            print(json.dumps({"result": "failed", "why": "settings"}))
            return 1
        print(json.dumps({"result": "config", "fields": exc.fields}))
        return 2
    except Off as exc:
        print(json.dumps({"result": "off", "why": str(exc)}))
        return 2
    except Door as exc:
        print(json.dumps({"result": "door", "why": str(exc)}))
        return 1
    except confine.Unconfined as exc:
        print(json.dumps({"result": "unconfined", "why": type(exc).__name__}))
        return 2
    except (OSError, sqlite3.Error) as exc:
        print(json.dumps({"result": "failed", "why": type(exc).__name__}))
        return 1
    state = Path(cfg["state"])
    identity = cache.identity_of(from_settings(cfg["clover"]))
    if args.cmd == "check":
        pull = cache.read_console(state, identity)
        print(json.dumps({"result": "ok", "people": len(people), "copy": "ok" if pull and pull[0] is not None else "none"}))
        return 0
    if args.cmd == "serve":
        logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
        own, reads = console_store.path_for(state).parent, _made((state / "config.json",))
        console = Console(state, identity, partial(console_words.drop, state))
        try:
            if not sys.flags.isolated:   # python3 -I: else a file in this user's own folders could be taken for one of Python's
                raise confine.Unconfined(0, "not isolated")
            server = Server(port, console, reads, defer_peer_table=True)   # nobody is answered before serve_forever
        except Door as exc:
            print(json.dumps({"result": "door", "why": str(exc)}))
            return 1
        except OSError as exc:
            print(json.dumps({"result": "unconfined", "why": type(exc).__name__}))
            return 2
        try:
            own.mkdir(mode=0o700, exist_ok=True)
            try:
                till = [console_copy.prepare(state)]
            except (OSError, cache.CacheUnsafe):
                till = []   # an unusable copy must not stop the sign-in pages
            os.environ["SQLITE_TMPDIR"] = str(own)
            # SQLite can remember the starter's temp directory from its first open. Set its own choice before any visitor threads.
            with closing(sqlite3.connect(":memory:")) as db:
                db.execute("PRAGMA temp_store_directory = '" + str(own).replace("'", "''") + "'")
            system = _runtime_reads()
            confine.close_extra(server.fileno())
            server.open_peer_table()
            confine.shut_in([*system, *till, *(p for p in reads if p.exists())], [own])
        except (OSError, sqlite3.Error) as exc:   # better no console than one that could read the till's keys
            server.server_close()
            print(json.dumps({"result": "unconfined", "why": type(exc).__name__}))
            return 2
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
        with server:
            server.serve_forever()
        if server.replaced:
            print(json.dumps({"result": "replaced"}))
            return 3
    print(json.dumps({"result": "ok", "people": len(people)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
