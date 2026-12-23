"""CL2a-3: the foreground supervisor owns the veto; only its released child owns till authority."""
import ctypes
import json
import os
import queue
import secrets
import select
import signal
import socket
import struct
import threading
import time
from contextlib import ExitStack

from hass.clover import admission, drafts as d

HANDOFF_SECONDS = 20
DEATH_SECONDS = 5
POLL = 0.1
SCHEMA = ("CREATE TABLE IF NOT EXISTS handoffs(code TEXT PRIMARY KEY, text TEXT NOT NULL, sender TEXT NOT NULL,"
          " chat TEXT NOT NULL, started REAL NOT NULL, state TEXT NOT NULL, result TEXT);")
NOT_TAKEN = "The till desk did not take that change in time, so nothing was changed. Ask for a fresh draft."


def socket_name(journal):
    return "\0hass-clover-sender-%d-%s" % (os.getuid(), admission.sha(str(journal.path))[:16])


def hand_off(journal, db, text, sender, chat, code, started):
    """Under the caller's lock: one handoff per approval code."""
    db.executescript(SCHEMA)
    if db.execute("SELECT 1 FROM handoffs WHERE code=?", (code,)).fetchone():
        raise d.DraftRefused("That is not a current till approval code.")
    db.execute("INSERT INTO handoffs VALUES(?,?,?,?,?,'requested',NULL)", (code, text, sender, chat, started))


def wait_result(journal, code, started):
    with journal.locked() as db:
        draft = db.execute("SELECT draft FROM changes WHERE code=?", (code,)).fetchone()
    limit = started + HANDOFF_SECONDS + admission.seconds(json.loads(draft["draft"]) if draft else {}) + DEATH_SECONDS
    while True:
        with journal.locked() as db:
            row = db.execute("SELECT state, result FROM handoffs WHERE code=?", (code,)).fetchone()
            now = time.monotonic()
            if row["state"] == "done":
                out = json.loads(row["result"])
                if "refused" in out:
                    raise d.DraftRefused(out["refused"])
                return out["status"]
            if row["state"] == "requested" and now >= started + HANDOFF_SECONDS:
                db.execute("UPDATE handoffs SET state='abandoned' WHERE code=?", (code,))
                row = {"state": "abandoned"}
            if row["state"] == "abandoned":
                db.execute("UPDATE changes SET status='failed' WHERE code=? AND status='draft'", (code,))
                raise d.DraftRefused(NOT_TAKEN)
            if row["state"] == "dead" or now >= limit:
                change = db.execute("SELECT status FROM changes WHERE code=?", (code,)).fetchone()
                return change["status"] if change and change["status"] in ("applied", "failed") else "uncertain"
        time.sleep(POLL)


def take(journal):
    with journal.locked() as db:
        db.executescript(SCHEMA)
        row = db.execute("SELECT * FROM handoffs WHERE state='requested' ORDER BY rowid LIMIT 1").fetchone()
        if row is None:
            return None
        late = not time.monotonic() < row["started"] + HANDOFF_SECONDS
        db.execute("UPDATE handoffs SET state=? WHERE code=?", ("abandoned" if late else "taken", row["code"]))
        return None if late else dict(row)


def finish(journal, code, out):
    with journal.locked() as db:
        db.execute("UPDATE handoffs SET state='done', result=? WHERE code=? AND state='taken'", (json.dumps(out), code))


def serve(journal, engine, config, minutes, clock, report):
    out = admission.open_session(journal, config, minutes, clock)
    report({"event": "open", **out})
    if out["result"] != "ok":
        return 2
    try:   # AGE-2237: deletes an earlier session left uncertain are read back once (never resent)
        settled = getattr(engine, "settle_deletes", lambda: 0)()
    except Exception:  # noqa: BLE001 - the till can't be read now: those rows stay uncertain
        settled = "unread"
    if settled:
        report({"event": "settled-deletes", "rows": settled})
    while True:
        with journal.locked() as db:
            if not admission.authorized(admission.session(db)):
                report({"event": "session-ended"})
                return 0
        job = take(journal)
        if job is None:
            time.sleep(POLL)
            continue
        engine.owners = {(job["sender"], job["chat"])}  # the offer row must also match this pair
        try:
            result = {"status": engine.handle(job["text"], sender=job["sender"], chat=job["chat"], started=job["started"])}
        except d.DraftRefused as exc:
            result = {"refused": str(exc)}
        except Exception:  # noqa: BLE001 - read back by hand, never resend
            result = {"status": "uncertain"}
        finish(journal, job["code"], result)
        report({"event": "handled", **({"status": result["status"]} if "status" in result else {"refused": True})})


def _pdeathsig():
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        raise OSError(ctypes.get_errno(), "prctl")


def _reconcile(journal):
    with journal.locked() as db:
        db.executescript(SCHEMA)
        db.execute("UPDATE changes SET status='uncertain' WHERE status='intent'")
        db.execute("UPDATE handoffs SET state='abandoned' WHERE state='requested'")
        db.execute("UPDATE handoffs SET state='dead' WHERE state='taken'")


class Supervisor:
    def __init__(self, journal, minutes, child, clock, *, seconds=None, on_event=None, stdin=None):
        self.journal, self.child, self.clock = journal, child, clock
        self.seconds = 60 * minutes if seconds is None else seconds
        self.on_event, self.stdin = on_event or (lambda event: None), stdin
        self.pid = self.pidfd = self.opened = self.tty = None
        self._typed = b""
        self._events = queue.SimpleQueue()
        self._output_ready = threading.Event()

    def _output(self):
        self._output_ready.set()
        while (event := self._events.get()) is not None:
            try:
                self.on_event(event)
            except Exception:  # noqa: BLE001 - the kill capability never depends on the sink
                pass

    def run(self):
        if admission.gate_identity(self.journal) is None:
            return {"result": "refused", "reason": "gate-storage"}
        if admission.marker(self.journal, "FENCE") != "present":
            return {"result": "refused", "reason": "fence-not-present"}
        if admission.marker(self.journal, "STOP") != "absent":
            return {"result": "refused", "reason": "stop-present"}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC) as ctl:
            try:
                ctl.bind(socket_name(self.journal))
            except OSError:
                return {"result": "refused", "reason": "sender-running"}
            ctl.listen(4)
            ctl.setblocking(False)
            self.ctl = ctl
            try:
                with ExitStack() as cleanup:
                    if self.stdin is not None:
                        self.tty = self.stdin.fileno()
                        original = os.get_blocking(self.tty)
                        cleanup.callback(os.set_blocking, self.tty, original)
                        os.set_blocking(self.tty, False)
                    return self._run(cleanup)
            except KeyboardInterrupt:
                stop = admission.assert_stop(self.journal)
                return {**stop, "cause": "stop", "source": "interrupted", "sender": "none"}
            except OSError:
                return {"result": "refused", "reason": "startup-io"}

    def _run(self, cleanup):
        go_r, go_w = os.pipe()
        gate = cleanup.enter_context(os.fdopen(go_r, "rb", buffering=0))
        cleanup.callback(os.close, go_w)
        ev_r, ev_w = os.pipe()
        cleanup.callback(os.close, ev_r)
        report_writer = cleanup.enter_context(os.fdopen(ev_w, "wb", buffering=0))
        os.set_blocking(ev_r, False)
        parent = os.getpid()
        generation = self.generation = secrets.token_bytes(16)
        self.end = time.monotonic() + self.seconds  # include fork and all subsequent preparation
        self.pid = os.fork()
        if self.pid == 0:
            self._child(go_r, ev_w, parent, generation, self.end)
        released = False
        out = None
        try:
            gate.close()  # no parent-side reader can mask a dead child's EPIPE
            report_writer.close()
            try:
                self.pidfd = os.pidfd_open(self.pid)
            except OSError:
                # No release is possible. PID belongs to our unreaped child.
                os.kill(self.pid, signal.SIGKILL)
                os.waitpid(self.pid, 0)
                return {"result": "refused", "reason": "no-kill-capability"}
            cleanup.callback(os.close, self.pidfd)
            out = threading.Thread(target=self._output, name="clover-sender-output", daemon=True)
            try:
                out.start()
                if not self._output_ready.wait(DEATH_SECONDS):
                    return self._startup_refused("output-start")
            except Exception:  # noqa: BLE001 - the still-fenced child must be retired
                return self._startup_refused("output-start")
            if (veto := self.vetoes_pending()) is not None:
                return self._act(veto, released=False)
            try:
                os.write(go_w, generation)  # single atomic pipe write, no blocking preparation after the veto check
            except BrokenPipeError:
                return self._startup_refused("sender-exited")
            released = True
            return self._loop(ev_r)
        except KeyboardInterrupt:
            if self.pidfd is not None:
                return self.veto("stop", "interrupted")
            try:
                os.kill(self.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(self.pid, 0)
            raise
        except Exception:  # noqa: BLE001 - never leave a released child active on supervisor error
            if self.pidfd is None:
                raise
            return self.veto("close", "supervisor-fault") if released else self._startup_refused("output-start")
        finally:
            if out is not None:
                self._events.put(None)
                if out.ident is not None:
                    out.join(0.1)

    def _child(self, go_r, ev_w, parent, generation, end):
        code = 70
        try:
            lo, hi = sorted((go_r, ev_w))
            os.closerange(3, lo)
            os.closerange(lo + 1, hi)
            os.closerange(hi + 1, 1 << 20)
            _pdeathsig()
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            if os.getppid() != parent or os.read(go_r, len(generation)) != generation or time.monotonic() >= end:
                os._exit(71)
            os.close(go_r)
            admission.arm_sender(parent, end)

            def report(event):
                os.write(ev_w, (json.dumps(event) + "\n").encode())

            code = self.child(report)
        finally:
            os._exit(code if type(code) is int else 70)

    def _terminal(self):
        # Bound one drain so a continuously readable input cannot postpone timer/pidfd checks indefinitely.
        assert self.tty is not None
        for _ in range(16):
            try:
                chunk = os.read(self.tty, 4096)
            except BlockingIOError:
                return None
            if not chunk:
                self.tty = None
                return None
            self._typed += chunk
            while b"\n" in self._typed:
                line, self._typed = self._typed.split(b"\n", 1)
                if line.strip() in (b"stop", b"close"):
                    return line.strip().decode(), "operator", None
            if len(self._typed) > 4096:
                return "close", "terminal-input", None
        return "close", "terminal-input", None

    def vetoes_pending(self, timeout=0):
        """One ordered veto list: the socket, complete terminal lines, expiry, child death."""
        watch = [self.ctl, self.pidfd] + ([] if self.tty is None else [self.tty])
        ready = select.select(watch, [], [], timeout)[0]
        if self.ctl in ready:
            conn = self._accept(self.ctl)
            if conn is not None:
                return "stop", "remote", conn  # authenticated: kill before reading its intent
        if self.tty in ready and (veto := self._terminal()) is not None:
            return veto
        if time.monotonic() >= self.end:
            return "close", "timer", None
        if self.pidfd in ready:
            return "close", "sender-exited", None
        return None

    def _loop(self, ev_r):
        buf = b""
        event_fd = [ev_r]
        while True:
            # Wait for any wake-up, then re-sample the veto sources; never act on the old ready set.
            left = max(0, self.end - time.monotonic())
            ready = select.select([self.ctl, self.pidfd, *event_fd] + ([] if self.tty is None else [self.tty]),
                                  [], [], min(left, 0.5))[0]
            veto = self.vetoes_pending()
            if veto is not None and veto[1] != "sender-exited":
                return self._act(veto, released=True)
            if ev_r in ready or (veto is not None and event_fd):
                chunk = os.read(ev_r, 4096)
                if not chunk:
                    event_fd.clear()
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    event = json.loads(line)
                    if event.get("event") == "open":
                        self.opened = event
                    self._events.put(event)
            if veto is not None:
                return self._act(self.vetoes_pending() or veto, released=True)

    def _startup_refused(self, reason):
        dead = self._kill() and self._dead()
        return {"result": "refused" if dead else "closure-fault", "reason": reason,
                "sender": "dead" if dead else "unknown", "fence": admission.marker(self.journal, "FENCE")}

    def _act(self, veto, *, released):
        cause, source, conn = veto
        if conn is not None:
            return self._remote(conn)
        if source == "sender-exited" and not released:
            return self._startup_refused(source)
        result = self.veto(cause, source)
        if source == "sender-exited" and (self.opened or {}).get("result") != "ok" and result["result"] == "ok":
            return {**result, "result": "refused", "reason": (self.opened or {}).get("reason", source)}
        return result

    @staticmethod
    def _accept(ctl):
        try:
            conn, _ = ctl.accept()
        except BlockingIOError:
            return None
        try:
            _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
            if uid == os.getuid():
                return conn
        except OSError:
            pass
        conn.close()
        return None

    def _remote(self, conn):
        with conn:
            self._kill()  # kill before reading the request; malformed/disconnected means stop
            conn.settimeout(1.0)
            try:
                asked = conn.recv(16).strip()
            except OSError:
                asked = b""
            out = self.veto("close" if asked == b"close" else "stop", "remote")
            try:
                conn.sendall((json.dumps(out) + "\n").encode())
            except OSError:
                pass
            return out

    def _kill(self):
        assert self.pidfd is not None
        try:
            signal.pidfd_send_signal(self.pidfd, signal.SIGKILL)
            return True
        except ProcessLookupError:
            return True
        except OSError:
            return False

    def _dead(self):
        if not select.select([self.pidfd], [], [], DEATH_SECONDS)[0]:
            return False
        try:
            os.waitid(os.P_PIDFD, self.pidfd, os.WEXITED)
        except ChildProcessError:
            pass
        return True

    def veto(self, cause, source):
        killed = self._kill()
        stop = admission.assert_stop(self.journal)["stop"] if cause == "stop" else admission.marker(self.journal, "STOP") or "unknown"
        if not (killed and self._dead()):
            return {"result": "closure-fault", "cause": cause, "source": source, "sender": "unknown", "stop": stop}
        closed = admission.close_session(self.journal, self.clock)
        _reconcile(self.journal)
        ok = closed["result"] == "ok" and (cause != "stop" or stop == "present")
        return {"result": "ok" if ok else "closure-fault", "cause": cause, "source": source, "sender": "dead",
                "stop": closed["stop"] if cause != "stop" else stop, "fence": closed["fence"]}


def remote(journal, cause):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC) as ctl:
        ctl.settimeout(DEATH_SECONDS + 5)
        try:
            ctl.connect(socket_name(journal))
            ctl.sendall(cause.encode())
            with ctl.makefile("rb") as stream:
                data = stream.readline()
            if data:
                return json.loads(data)
        except ConnectionRefusedError:
            return None
        except (OSError, ValueError):
            pass
        return {"result": "closure-fault", "sender": "unknown"}
