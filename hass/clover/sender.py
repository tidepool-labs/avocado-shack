"""CL2a-2 (part of #679; design ASTRA-CLOVER-GATE-1 "What closes the till", table row 3): the ONE attended foreground sender
and its independent stop veto.

`cli.py session run --minutes N` is the attended operator's foreground SUPERVISOR. While the till is still fenced it
(1) binds the control socket (abstract, this user only; a second supervisor is refused), (2) forks exactly one SENDER child
and pins it with a pidfd taken from the unreaped child (no PID is ever read from a file or reused), (3) arms its own
session-end timer, and only then (4) lets the child open the session. The child is the only process that can ever hold
live authority (admission.sender_ready + the in-process grant of CL2a-S); it dies with the supervisor (PR_SET_PDEATHSIG)
and never forks or respawns. The chat worker, timers, reloads and journal workers cannot send: their `yes CODE` is handed
over through the journal (`handoffs`), and the sender takes it up within HANDOFF_SECONDS or never.

Every stop source - the operator at the supervisor (`stop`/`close` line, Ctrl-C), the operator from another terminal
(`cli.py session stop|close`, through the socket) and the session-end timer - first SIGKILLs the sender through the pidfd:
no storage, no lock, no signal handler of the sender. Only then: the persistent STOP (stop only), death verified on the
pidfd, FENCE back + admissions revoked + the closed row read back (close_session), and every interrupted change marked
uncertain (never resent). Any step not proved is `closure-fault` - never "stopped". A new process starts closed.
"""
import ctypes
import json
import os
import queue
import select
import signal
import socket
import struct
import threading
import time

from hass.clover import admission, drafts as d

HANDOFF_SECONDS = 20     # a yes not taken up by the sender by then is never taken up (the chat says nothing changed)
DEATH_SECONDS = 5        # SIGKILL to verified exit
POLL = 0.1
SCHEMA = ("CREATE TABLE IF NOT EXISTS handoffs(code TEXT PRIMARY KEY, text TEXT NOT NULL, sender TEXT NOT NULL,"
          " chat TEXT NOT NULL, started REAL NOT NULL, state TEXT NOT NULL, result TEXT);")
NOT_TAKEN = "The till desk did not take that change in time, so nothing was changed. Ask for a fresh draft."


def socket_name(journal):
    """The supervisor's abstract control socket (no file: it works when every folder is read-only)."""
    return "\0hass-clover-sender-%d-%s" % (os.getuid(), admission.sha(str(journal.path))[:16])


# ---- chat side: hand a yes over, never send ------------------------------------------------------------------------------

def hand_off(journal, db, text, sender, chat, code, started):
    """Under the caller's journal lock: one request per code (a second yes for it is refused)."""
    db.executescript(SCHEMA)
    if db.execute("SELECT 1 FROM handoffs WHERE code=?", (code,)).fetchone():
        raise d.DraftRefused("That is not a current till approval code.")
    db.execute("INSERT INTO handoffs VALUES(?,?,?,?,?,'requested',NULL)", (code, text, sender, chat, started))


def wait_result(journal, code, started, limit=None):
    """The chat worker waits for the sender's outcome. Not taken up in time -> abandoned (atomically: the sender can no
    longer take it) and refused; taken but never finished (sender killed) -> 'uncertain', never resent."""
    limit = limit or HANDOFF_SECONDS + admission.ADMISSION_SECONDS + DEATH_SECONDS
    while True:
        with journal.locked() as db:
            db.executescript(SCHEMA)
            row = db.execute("SELECT state, result FROM handoffs WHERE code=?", (code,)).fetchone()
            now = time.monotonic()
            if row["state"] == "done":
                out = json.loads(row["result"])
                if "refused" in out:
                    raise d.DraftRefused(out["refused"])
                return out["status"]
            if row["state"] == "requested" and now >= started + HANDOFF_SECONDS:
                if db.execute("UPDATE handoffs SET state='abandoned' WHERE code=? AND state='requested'", (code,)).rowcount:
                    db.execute("UPDATE changes SET status='failed' WHERE code=? AND status='draft'", (code,))
                    raise d.DraftRefused(NOT_TAKEN)
                continue
            if row["state"] == "abandoned":   # never taken up: nothing of it was sent
                db.execute("UPDATE changes SET status='failed' WHERE code=? AND status='draft'", (code,))
                raise d.DraftRefused(NOT_TAKEN)
            if row["state"] == "dead" or now >= started + limit:
                # the sender died (or never answered) mid-change: the journal's own settlement, else uncertain - never resent
                change = db.execute("SELECT status FROM changes WHERE code=?", (code,)).fetchone()
                return change["status"] if change and change["status"] in ("applied", "failed") else "uncertain"
        time.sleep(POLL)


# ---- sender side ---------------------------------------------------------------------------------------------------------

def take(journal):
    """The oldest requested handoff, marked taken - only inside its HANDOFF_SECONDS. None when there is none."""
    with journal.locked() as db:
        db.executescript(SCHEMA)
        row = db.execute("SELECT * FROM handoffs WHERE state='requested' ORDER BY rowid LIMIT 1").fetchone()
        if row is None:
            return None
        late = not time.monotonic() < row["started"] + HANDOFF_SECONDS
        db.execute("UPDATE handoffs SET state=? WHERE code=? AND state='requested'", ("abandoned" if late else "taken", row["code"]))
        return None if late else dict(row)


def finish(journal, code, out):
    with journal.locked() as db:
        db.execute("UPDATE handoffs SET state='done', result=? WHERE code=? AND state='taken'", (json.dumps(out), code))


def serve(journal, engine, config, minutes, clock, report):
    """The sender child's whole life: open the session (authority only here), then do handed-over yeses until the session
    ends. Returns an exit code; it never forks and never reopens."""
    out = admission.open_session(journal, config, minutes, clock)
    report({"event": "open", **out})
    if out["result"] != "ok":
        return 2
    while True:
        with journal.locked() as db:
            live = admission.authorized(admission.session(db))
        if not live:
            report({"event": "session-ended"})
            return 0
        job = take(journal)
        if job is None:
            time.sleep(POLL)
            continue
        engine.owners = {(job["sender"], job["chat"])}   # the pair the chat edge checked; the offer row must match it too
        try:
            status = engine.handle(job["text"], sender=job["sender"], chat=job["chat"], started=job["started"])
            result = {"status": status}
        except d.DraftRefused as exc:
            result = {"refused": str(exc)}
        except Exception:   # noqa: BLE001 - whatever happened stays read-back-only, never resent
            result = {"status": "uncertain"}
        finish(journal, job["code"], result)
        report({"event": "handled", **({"status": result["status"]} if "status" in result else {"refused": True})})


# ---- the supervisor (attended foreground) ---------------------------------------------------------------------------------

def _pdeathsig():
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:   # PR_SET_PDEATHSIG
        raise OSError(ctypes.get_errno(), "prctl")


def _reconcile(journal):
    """After the sender's verified death: nothing it was doing is resent; it is read back by hand."""
    with journal.locked() as db:
        db.executescript(SCHEMA)
        db.execute("UPDATE changes SET status='uncertain' WHERE status='intent'")
        db.execute("UPDATE handoffs SET state='abandoned' WHERE state='requested'")   # never taken up: nothing sent
        db.execute("UPDATE handoffs SET state='dead' WHERE state='taken'")


class Supervisor:
    def __init__(self, journal, minutes, child, clock, *, seconds=None, on_event=None, stdin=None):
        """`child(report)` runs in the sender process (normally serve) and returns its exit code. `seconds` overrides the
        timer for tests; the session itself still ends at `minutes`. #701 RETURN 1: the loop that holds the pidfd veto
        never blocks on the terminal - operator input is read only as the bytes select reports ready (os.read into a line
        buffer, never readline), and every event goes to `on_event` on a separate output thread through a queue."""
        self.journal, self.minutes, self.child, self.clock = journal, minutes, child, clock
        self.seconds = 60 * minutes if seconds is None else seconds
        self.on_event, self.stdin = on_event or (lambda e: None), stdin
        self.pidfd = self.pid = self.opened = None
        self._events = queue.SimpleQueue()

    def _emit(self, event):
        self._events.put(event)   # never blocks: a stalled terminal or reader only delays the output thread

    def _output(self):
        while (event := self._events.get()) is not None:
            try:
                self.on_event(event)
            except Exception:   # noqa: BLE001 - output is best effort; the veto never depends on it
                pass

    def run(self):
        journal = self.journal
        if admission.gate_identity(journal) is None:
            return {"result": "refused", "reason": "gate-storage"}
        if admission.marker(journal, "FENCE") != "present":
            return {"result": "refused", "reason": "fence-not-present"}
        if admission.marker(journal, "STOP") != "absent":
            return {"result": "refused", "reason": "stop-present"}
        ctl = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        try:
            ctl.bind(socket_name(journal))
        except OSError:
            ctl.close()
            return {"result": "refused", "reason": "sender-running"}
        ctl.listen(4)
        try:
            return self._run(ctl)
        finally:
            ctl.close()

    def _run(self, ctl):
        go_r, go_w = os.pipe()
        ev_r, ev_w = os.pipe()
        parent = os.getpid()
        pid = os.fork()
        if pid == 0:   # ---- the sender ----
            code = 70
            try:
                ctl.close()
                os.close(go_w)
                os.close(ev_r)
                keep = sorted({go_r, ev_w})
                os.closerange(3, keep[0])            # nothing inherited: no lock, journal, socket or transport of the parent
                os.closerange(keep[0] + 1, keep[1])
                os.closerange(keep[1] + 1, 65536)
                _pdeathsig()
                signal.signal(signal.SIGINT, signal.SIG_IGN)   # Ctrl-C is the supervisor's: only its pidfd kill ends this
                if os.getppid() != parent or os.read(go_r, 1) != b"g":
                    os._exit(71)          # orphaned before arming, or not released by the supervisor
                admission.arm_sender(parent)

                def report(event):
                    os.write(ev_w, (json.dumps(event) + "\n").encode())
                code = self.child(report)
            except BaseException:   # noqa: BLE001
                code = 70
            finally:
                os._exit(code if type(code) is int else 70)
        os.close(go_r)
        os.close(ev_w)
        self.pid = pid
        try:
            self.pidfd = os.pidfd_open(pid)   # unreaped child: the pid cannot have been reused
        except OSError:
            os.kill(pid, signal.SIGKILL)      # still our unreaped child: safe
            os.waitpid(pid, 0)
            os.close(go_w)
            os.close(ev_r)
            return {"result": "refused", "reason": "no-kill-capability"}
        # #701 RETURN (944ecf97): every blocking preparation happens BEFORE the sender is released; until then it waits
        # unarmed on go_r and the veto below can always retire it. The session clock runs from the fork, so a slow startup
        # shortens the session and never extends it.
        end = time.monotonic() + self.seconds
        out = threading.Thread(target=self._output, name="clover-sender-output", daemon=True)   # after the fork
        try:
            try:
                out.start()
            except Exception:   # failed startup: the never-released sender is killed; nothing opened, no STOP needed
                dead = self._kill() and self._dead()
                return {"result": "refused" if dead else "closure-fault", "reason": "output-start",
                        "sender": "dead" if dead else "unknown", "fence": admission.marker(self.journal, "FENCE")}
            if select.select([ctl], [], [], 0)[0]:   # a stop/close asked while startup was slow: answered, nothing released
                conn = self._accept(ctl)
                if conn is not None:
                    return self._remote(conn)
            if time.monotonic() >= end:              # the session ended during startup: nothing released
                return self.veto("close", "timer")
            os.write(go_w, b"g")                     # release inside the veto handler
            return self._loop(ctl, ev_r, end)
        except BaseException:   # Ctrl-C or anything else at the supervisor (also during startup): an emergency stop
            return self.veto("stop", "interrupted")
        finally:
            os.close(go_w)
            os.close(ev_r)
            if self.pidfd is not None:
                os.close(self.pidfd)
            self._events.put(None)
            if out.ident is not None:
                out.join(1.0)   # a blocked sink keeps its (daemon) thread; the result is returned anyway

    def _loop(self, ctl, ev_r, end):
        buf, typed = b"", b""
        tty = self.stdin.fileno() if self.stdin is not None else None
        watch = [self.pidfd, ctl, ev_r] + ([tty] if tty is not None else [])
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return self.veto("close", "timer")
            ready = select.select(watch, [], [], min(left, 0.5))[0]
            if ctl in ready:
                conn = self._accept(ctl)
                if conn is not None:
                    return self._remote(conn)
            if tty is not None and tty in ready:
                chunk = os.read(tty, 1024)     # only what is ready: an unfinished line never holds the loop
                if not chunk:
                    watch.remove(tty)          # no terminal any more: the timer and the socket still stop it
                    tty = None
                typed += chunk
                while b"\n" in typed:
                    line, typed = typed.split(b"\n", 1)
                    if line.strip() in (b"stop", b"close"):
                        return self.veto(line.strip().decode(), "operator")
                typed = typed[-64:]            # an endless line without a newline cannot grow without bound
            if ev_r in ready:
                chunk = os.read(ev_r, 4096)
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    event = json.loads(line)
                    if event.get("event") == "open":
                        self.opened = event
                    self._emit(event)
            if self.pidfd in ready:
                out = self.veto("close", "sender-exited")
                if (self.opened or {}).get("result") != "ok":   # it never opened: say so, not "ok"
                    out = {**out, "result": "refused" if out["result"] == "ok" else out["result"],
                           "reason": (self.opened or {}).get("reason", "sender-exited")}
                return out

    @staticmethod
    def _accept(ctl):
        conn, _ = ctl.accept()
        pid, uid, gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
        if uid != os.getuid():
            conn.close()
            return None
        return conn

    def _remote(self, conn):
        self._kill()                           # first, before reading what was asked: any authenticated caller stops it
        conn.settimeout(1.0)
        try:
            asked = conn.recv(16).strip()
        except OSError:
            asked = b""
        cause = "close" if asked == b"close" else "stop"   # unreadable request = the stronger one
        out = self.veto(cause, "remote")
        try:
            conn.sendall((json.dumps(out) + "\n").encode())
        except OSError:
            pass
        conn.close()
        return out

    def _kill(self):
        try:
            signal.pidfd_send_signal(self.pidfd, signal.SIGKILL)
            return True
        except ProcessLookupError:
            return True    # already gone; the pidfd never names another process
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
        """Kill first; then STOP (stop only), death, FENCE + closed row, reconcile. ok only when every step is proved."""
        killed = self._kill()
        stop = admission.assert_stop(self.journal)["stop"] if cause == "stop" else admission.marker(self.journal, "STOP") or "unknown"
        dead = killed and self._dead()
        if not dead:
            return {"result": "closure-fault", "cause": cause, "source": source, "sender": "unknown", "stop": stop}
        closed = admission.close_session(self.journal, self.clock)
        _reconcile(self.journal)
        ok = closed["result"] == "ok" and (cause != "stop" or stop == "present")
        return {"result": "ok" if ok else "closure-fault", "cause": cause, "source": source, "sender": "dead",
                "stop": closed["stop"] if cause != "stop" else stop, "fence": closed["fence"]}


def remote(journal, cause):
    """`cli.py session stop|close` from another terminal: ask the running supervisor (it kills its sender before it reads
    the request). Returns its JSON answer, or None when no supervisor listens."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
    s.settimeout(DEATH_SECONDS + 5)
    try:
        s.connect(socket_name(journal))
        s.sendall(cause.encode())
        data = s.makefile("rb").readline()
        return json.loads(data) if data else {"result": "closure-fault", "sender": "unknown"}
    except (FileNotFoundError, ConnectionRefusedError):
        return None
    except OSError:
        return {"result": "closure-fault", "sender": "unknown"}
    finally:
        s.close()
