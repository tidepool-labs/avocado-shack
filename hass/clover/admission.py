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
STOP is the file `STOP` beside the journal; `session close` creates it before it takes the journal lock, so it holds at once,
and puts it down again under that lock (C-FIX-S), so a concurrent `clear-stop` can never leave it removed.
"""
import contextlib
import hashlib
import json
import os
import secrets

from hass.clover import drafts as d
from hass.clover.cache import _private_dir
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
    return journal.path.with_name("STOP")


def stopped(journal):
    try:
        os.lstat(stop_file(journal))
    except FileNotFoundError:
        return False
    except OSError:
        return True   # cannot tell: fail closed
    return True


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


def _stop_identity(journal):
    """What STOP is right now: None when absent, else (dev, inode, mtime_ns). Unreadable -> 'unknown' (never equal)."""
    try:
        st = os.lstat(stop_file(journal))
    except FileNotFoundError:
        return None
    except OSError:
        return object()
    return (st.st_dev, st.st_ino, st.st_mtime_ns)


def _put_stop(journal):
    """Puts STOP down as a NEW file (fresh inode, atomic replace): STOP is never absent while this runs, and a STOP put down
    now never has the identity a clear saw earlier (the new inode exists while the old file still does)."""
    target = stop_file(journal)
    tmp = target.with_name(f".STOP.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    try:
        os.replace(tmp, target)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def clear_stop(journal, now):
    """Attended operator only, said out loud: removes STOP, under the journal lock, ONLY while no session is open (closed or
    ended). Nothing can be written until a separate `open` after this, and that open refuses if STOP is back.
    C-FIX-S item 2 (#691 RETURN 3): fail closed against a concurrent STOP - it removes only the STOP the operator saw when the
    command began; if STOP was put down (or touched) since, it is refused with STOP kept. `close` re-asserts STOP under this
    same lock, so a close overlapping a clear always ends with STOP present."""
    seen = _stop_identity(journal)
    with journal.locked() as db:
        db.executescript(SCHEMA)
        old = session(db)
        if old and not old["closed"] and now < old["until"]:
            return {"result": "refused", "reason": "session-open"}
        if _stop_identity(journal) != seen:
            return {"result": "refused", "reason": "stop-changed", "stop": stopped(journal)}
        try:
            os.unlink(stop_file(journal))
        except FileNotFoundError:
            pass
    return {"result": "ok", "stop": stopped(journal)}


def close_session(journal, now):
    """Attended operator (or anyone at the shop): STOP first - it holds at once, even mid-change - then, under the journal
    lock, STOP is put down AGAIN (so a clear that held the lock meanwhile cannot have erased it), the session is closed, and
    the marker is checked under that lock before `stop` is reported."""
    _private_dir(journal.path.parent, True)
    _put_stop(journal)
    with journal.locked() as db:
        _put_stop(journal)
        old = session(db)
        if old:
            db.execute("INSERT OR REPLACE INTO meta VALUES('session',?)",
                       (json.dumps({**old, "closed": True, "until": min(old["until"], now)}),))
        stop = stopped(journal)
    return {"result": "ok" if stop else "failed", "stop": stop}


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
