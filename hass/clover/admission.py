"""C-FIX (part of #679): one owner yes = one admission = one till change, only inside an attended session.

The session is a row in the till's private journal (meta `session`), written ONLY by the attended operator command
`hass/clover/cli.py session open|close` - never by the worker. It binds the write settings as they were when it opened
(environment, merchant, the write token file's real path and file identity) and its end time. The worker can neither open,
extend nor repoint it: a restart or a host.json reload after the end, or with other write settings, admits nothing.

At an owner's `yes CODE` the live engine (ApplyEngine with attended=True):
  1. admits it: the session is open, STOP is absent, the engine's settings equal the bound ones, no other admission is unspent;
     one row binds the code to the sha256 of that exact stored draft (item, name, price, count, calls and, when the routine
     gives one, the listing image's sha256) and expires at most ADMISSION_SECONDS later (never after the session end);
  2. loads the write token ONCE for this admission and builds the one client used for all of this change's calls;
  3. spends it right before the first write (state admitted -> spent, once);
  4. before EVERY write, after the connection is set up and before any request byte is handed over, `check` refuses
     (SessionEnded, nothing sent) on STOP, a paused till, expiry, a closed/ended/replaced session, or a draft that no longer
     hashes to the admitted one. A change whose earlier call went out is uncertain: read back once, never resent.
STOP (C-LIVE-1, CL1-C) is a set of create-only markers in `STOP.d` beside the journal, one uniquely named file per put-down
(an older single `STOP` file is still honoured, never written or removed). `session close` puts a new marker down first,
with no lock, so it holds at once. `clear-stop` lists the marker ids, and a second call with the ids the operator was shown
removes exactly those names - a marker put down meanwhile has another id and always survives.
"""
import contextlib
import hashlib
import json
import os
import secrets
import stat
import time

from hass.clover import drafts as d
from hass.clover.cache import CacheUnsafe, _private_dir
from hass.clover.client import SessionEnded
from hass.clover.credential import load_write_token

MAX_SESSION_MINUTES = 120
ADMISSION_SECONDS = 120
ENDED = "The till session is not open, so I can't change the till now. Nothing was changed."
BUSY = "Another till approval is still being processed, so nothing was changed."
MOVED = "The till settings changed since the session opened, so nothing was changed."
EARLIER = "That code was shown in an earlier till session, so nothing was changed. Ask for a fresh draft."
SCHEMA = ("CREATE TABLE IF NOT EXISTS admissions(code TEXT PRIMARY KEY, session TEXT NOT NULL, draft_sha TEXT NOT NULL,"
          " admitted_at REAL NOT NULL, expires REAL NOT NULL, state TEXT NOT NULL);"
          "CREATE UNIQUE INDEX IF NOT EXISTS one_unspent ON admissions(state) WHERE state='admitted';")


def stop_file(journal):
    """An older single STOP file: still honoured (stopped), never written or removed by this code - remove it by hand."""
    return journal.path.with_name("STOP")


def stop_dir(journal):
    """C-LIVE-1: STOP is a set of create-only markers, one uniquely named file per put-down, in this folder."""
    return journal.path.with_name("STOP.d")


def _valid_marker(name):
    head, _, tail = name.partition("-")
    return head.isdigit() and len(tail) == 16 and all(c in "0123456789abcdef" for c in tail)


def _open_stop_dir(journal, create=False):
    """#695 RETURN 1: the ONE way reading, putting down and clearing reach `STOP.d`. Opened without following a link, then
    checked on the open folder itself (a directory of this user with no group/other bits). Returns its fd, or None when it
    does not exist (create=False). Anything else - a link (dangling or not), another file type, owner or mode, or an error -
    raises CacheUnsafe: dispatch treats that as stopped, close as unverified, open and clear-stop refuse."""
    folder = stop_dir(journal)
    if create:
        _private_dir(journal.path.parent, True)
        with contextlib.suppress(FileExistsError):
            os.mkdir(folder, 0o700)
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        if create or os.path.lexists(folder):
            raise CacheUnsafe("stop folder") from None
        return None
    except OSError:
        raise CacheUnsafe("stop folder") from None
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        os.close(fd)
        raise CacheUnsafe("stop folder")
    return fd


def stop_markers(journal):
    """The marker ids present now (sorted); [] only when `STOP.d` is truly absent. None = cannot tell (a folder that fails
    the private no-follow check, an unreadable listing, a folder replaced during the listing, or an entry that is not a
    marker) - callers treat None as stopped and never as proof of any marker."""
    try:
        fd = _open_stop_dir(journal)
    except CacheUnsafe:
        return None
    if fd is None:
        return []
    try:
        names = os.listdir(stop_dir(journal))
        now, held = os.lstat(stop_dir(journal)), os.fstat(fd)
    except OSError:
        return None
    finally:
        os.close(fd)
    if (now.st_dev, now.st_ino) != (held.st_dev, held.st_ino):
        return None
    if not all(_valid_marker(n) for n in names):
        return None
    return sorted(names)


def stopped(journal):
    """True while any marker (or an older STOP file) is present, or when that cannot be told (fail closed)."""
    try:
        os.lstat(stop_file(journal))
        return True
    except FileNotFoundError:
        pass
    except OSError:
        return True
    return stop_markers(journal) != []


def bound_settings(config):
    """The write settings a session binds: no token, only where it is and which file it is."""
    path = os.path.realpath(config.write_token_file)
    st = os.stat(path)
    return {"environment": config.environment, "merchant": config.merchant_id, "writeTokenFile": path,
            "token": [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def session(db):
    row = db.execute("SELECT v FROM meta WHERE k='session'").fetchone()
    return json.loads(row[0]) if row else None


def open_session(journal, config, minutes, now):
    """Attended operator only. {'result': ...}; never returns or stores the token.
    #691 RETURN 2 item 2: open NEVER removes STOP. It refuses while STOP is present, checked again under the journal lock just
    before the new session row is written; a STOP put down at any moment after that row is never erased by an open, and every
    admission and write checks it. Clearing STOP is its own attended step (`clear_stop`), only while no session is open."""
    if config.write_mode != "live" or not config.writes_allowed:
        return {"result": "refused", "reason": "not-live"}
    if type(minutes) is not int or not 1 <= minutes <= MAX_SESSION_MINUTES:
        return {"result": "refused", "reason": "minutes"}
    if stopped(journal):
        return {"result": "refused", "reason": "stop-present"}
    try:   # #695: the private STOP folder exists and passes the no-follow check before any session opens
        os.close(_open_stop_dir(journal, create=True))
    except (CacheUnsafe, OSError):
        return {"result": "refused", "reason": "stop-unreadable"}
    try:
        bound = bound_settings(config)
    except OSError:
        return {"result": "refused", "reason": "write-token-file"}
    with journal.locked() as db:
        db.executescript(SCHEMA)
        old = session(db)
        if old and not old["closed"] and now < old["until"]:
            return {"result": "refused", "reason": "session-open"}   # never extended or repointed: close it first
        if stopped(journal):
            return {"result": "refused", "reason": "stop-present"}
        new = {"id": secrets.token_hex(8), "opened": now, "until": now + 60 * minutes, "closed": False, "settings": bound}
        db.execute("INSERT OR REPLACE INTO meta VALUES('session',?)", (json.dumps(new),))   # autocommit: written now
    return {"result": "ok", "session": new["id"], "until": new["until"], "stop": stopped(journal)}


def put_stop(journal):
    """C-LIVE-1: puts a NEW marker down (O_CREAT|O_EXCL, a name never used before) without any lock, so it holds at once even
    mid-change. It never touches another marker, so nothing that was already there - or put down at the same time - is lost.
    Returns the new marker id. Raises CacheUnsafe when `STOP.d` fails the same private no-follow check the readers use."""
    folder = _open_stop_dir(journal, create=True)
    try:
        name = f"{time.time_ns()}-{secrets.token_hex(8)}"
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
        os.close(fd)
    finally:
        os.close(folder)
    return name


def clear_stop(journal, now, confirm=None):
    """Attended operator only, said out loud, ONLY while no session is open (closed or ended). Two steps (CL1-C):
      1. without `confirm`: lists the marker ids present; removes nothing.
      2. with `confirm` = the ids the operator was shown: removes exactly those names, nothing else. A marker put down at any
         moment after the listing has an id that is not in the confirmed set, so it always survives, and the next `open`
         refuses. Nothing is ever removed by pathname guess, and no lock is needed to put STOP down.
    An older single STOP file is never removed here (by hand only). A new `open` is still needed after clearing."""
    with journal.locked() as db:
        db.executescript(SCHEMA)
        old = session(db)
        if old and not old["closed"] and now < old["until"]:
            return {"result": "refused", "reason": "session-open"}
        present = stop_markers(journal)
        if present is None:
            return {"result": "refused", "reason": "stop-unreadable", "stop": True}
        if confirm is None:
            return {"result": "confirm", "markers": present, "oldStopFile": os.path.lexists(stop_file(journal)),
                    "stop": stopped(journal)}
        confirm = list(confirm)
        if not confirm or not all(isinstance(c, str) and _valid_marker(c) for c in confirm):
            return {"result": "refused", "reason": "confirm", "stop": stopped(journal)}
        try:
            folder = _open_stop_dir(journal)   # the same check as the listing; never through a link
        except CacheUnsafe:
            return {"result": "refused", "reason": "stop-unreadable", "stop": True}
        if folder is not None:   # absent now: nothing of what was listed is left to remove
            try:
                for name in confirm:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(name, dir_fd=folder)
            finally:
                os.close(folder)
    left = stop_markers(journal)
    stop = stopped(journal)
    return {"result": "ok" if not stop else "still-stopped", "stop": stop, "markers": left if left is not None else "unreadable"}


def close_session(journal, now):
    """Attended operator (or anyone at the shop): a new STOP marker first, with no lock - it holds at once, even mid-change -
    then, under the journal lock, the session is closed and that exact marker is checked before `stop` is reported. A clear
    cannot remove it unless the operator confirmed its id after it was listed (that is a deliberate, later clear).
    #695 RETURN 1: `stop` (and result ok) needs POSITIVE proof - a listing that passed the private no-follow check and shows
    that exact marker. An unreadable listing is unverified (failed, CLI exit 1). When `STOP.d` itself fails the check, no
    marker can be put down: the session row is still closed under the lock, then CacheUnsafe is raised (CLI: error, exit 1);
    dispatch treats that folder as stopped meanwhile."""
    try:
        mine, unsafe = put_stop(journal), None
    except (CacheUnsafe, OSError) as exc:
        mine, unsafe = None, exc
    with journal.locked() as db:
        old = session(db)
        if old:
            db.execute("INSERT OR REPLACE INTO meta VALUES('session',?)",
                       (json.dumps({**old, "closed": True, "until": min(old["until"], now)}),))
        present = stop_markers(journal)
    if unsafe is not None:
        raise CacheUnsafe("stop folder") from None
    stop = present is not None and mine in present
    return {"result": "ok" if stop else "failed", "stop": stop, "marker": mine, "stopped": stopped(journal)}


class SessionGate:
    def __init__(self, journal, config, factory, clock):
        self.journal, self.config, self.factory, self.clock = journal, config, factory, clock

    def require_open(self, db):
        db.executescript(SCHEMA)
        now, sess = self.clock(), session(db)
        if stopped(self.journal) or sess is None or sess["closed"] or now >= sess["until"]:
            raise d.DraftRefused(ENDED)
        try:
            same = bound_settings(self.config) == sess["settings"]
        except OSError:
            same = False
        if not same:
            raise d.DraftRefused(MOVED)
        return sess

    def admit(self, db, code, stored_draft):
        sess, now = self.require_open(db), self.clock()
        try:
            issued_in = json.loads(stored_draft).get("session")
        except (ValueError, AttributeError):
            issued_in = None
        if issued_in != sess["id"]:   # #691 RETURN item 2: a code is good only in the session that showed its draft
            raise d.DraftRefused(EARLIER)
        db.execute("UPDATE admissions SET state='expired' WHERE state='admitted' AND expires<=?", (now,))
        if db.execute("SELECT 1 FROM admissions WHERE state='admitted'").fetchone():
            raise d.DraftRefused(BUSY)
        if db.execute("SELECT 1 FROM admissions WHERE code=?", (code,)).fetchone():
            raise d.DraftRefused("That is not a current till approval code.")
        token = load_write_token(self.config)       # once per admission; never reloaded for this change
        self.require_open(db)                        # the token file is still the bound one after loading it
        expires = min(sess["until"], now + ADMISSION_SECONDS)
        db.execute("INSERT INTO admissions VALUES(?,?,?,?,?,'admitted')", (code, sess["id"], sha(stored_draft), now, expires))
        return Admission(self, db, code, sess["id"], sha(stored_draft), expires, token)


class Admission:
    def __init__(self, gate, db, code, session_id, draft_sha, expires, token):
        self.gate, self.db, self.code, self.session_id, self.draft_sha, self.expires = gate, db, code, session_id, draft_sha, expires
        self.client = gate.factory(token, check=self.check)

    def spend(self):
        """admitted -> spent, once, right before the first write. Refused (nothing sent) when it is no longer admitted or live."""
        cur = self.db.execute("UPDATE admissions SET state='spent' WHERE code=? AND state='admitted' AND expires>?",
                              (self.code, self.gate.clock()))
        if cur.rowcount != 1:
            raise d.DraftRefused(ENDED)
        self.check()

    def void(self):
        """Refused before any write (stale item, SKU taken, ...): the admission can never be spent later."""
        self.db.execute("UPDATE admissions SET state='void' WHERE code=? AND state='admitted'", (self.code,))

    def check(self):
        """Immediately before a write's bytes go out. Raises SessionEnded; then nothing of that write was sent."""
        now, db = self.gate.clock(), self.db
        if stopped(self.gate.journal) or db.execute("SELECT 1 FROM meta WHERE k='paused'").fetchone():
            raise SessionEnded("till changes are stopped")
        if now >= self.expires:
            raise SessionEnded("the approval has expired")
        sess = session(db)
        if not sess or sess["id"] != self.session_id or sess["closed"] or now >= sess["until"]:
            raise SessionEnded("the till session has ended")
        row = db.execute("SELECT a.state, c.draft FROM admissions a JOIN changes c ON c.code=a.code WHERE a.code=?",
                         (self.code,)).fetchone()
        if row is None or row["state"] != "spent" or sha(row["draft"]) != self.draft_sha:
            raise SessionEnded("the approval no longer matches")
