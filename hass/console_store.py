"""AGE-8149: one-time sign-in links and signed-in phones for the owners' private pages. Built, off: hass/console_words.py makes a link, once the console has settings.

An owner asks Hass for the console in his own private chat; Hass answers with a link that works once, for LINK_MINUTES. Opening it and
pressing the button signs that phone in for SESSION_DAYS. There is no password: it trusts the phone that already approves every change.

`<state>/console/signin.sqlite3` (folder 0700, file 0600) keeps the SHA-256 of each link and each session, whose it is and until when.
Never the link or the session itself, a phone number or an address: who copies this file can't sign in with it. The nightly backup
leaves the folder out; when it is lost, the owners ask for a new link.
"""
import hashlib
import os
import re
import secrets
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, urlsplit

DIRNAME, FILENAME = "console", "signin.sqlite3"
LINK_MINUTES, SESSION_DAYS = 10, 30
LINKS_AN_HOUR = 5     # per owner; only his newest link works
PHONES = 5            # signed-in phones per owner; the oldest one drops out
SECRET = re.compile(r"[A-Za-z0-9_-]{43}")   # token_urlsafe(32): 256 random bits
SCHEMA = """
CREATE TABLE IF NOT EXISTS links(hash TEXT PRIMARY KEY, who TEXT NOT NULL, made INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY, who TEXT NOT NULL, made INTEGER NOT NULL, until INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS passwords(who TEXT PRIMARY KEY, salt BLOB NOT NULL, hash BLOB NOT NULL, made INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS wrong(id INTEGER PRIMARY KEY AUTOINCREMENT, who TEXT NOT NULL, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS locks(who TEXT PRIMARY KEY, until INTEGER NOT NULL, by INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS codes(hash TEXT PRIMARY KEY, who TEXT NOT NULL, code TEXT NOT NULL, made INTEGER NOT NULL, tries INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS turns(who TEXT PRIMARY KEY, n INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS passkeys(id BLOB PRIMARY KEY, who TEXT NOT NULL, key BLOB NOT NULL, count INTEGER NOT NULL, made INTEGER NOT NULL, used INTEGER);
CREATE TABLE IF NOT EXISTS devices(hash TEXT PRIMARY KEY, who TEXT NOT NULL, made INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS seal(one INTEGER PRIMARY KEY CHECK(one=1), key BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS spent(hash TEXT PRIMARY KEY, at INTEGER NOT NULL);
"""


def host_of(origin):
    """The host name in the website's own address, like https://shop.example; ValueError when it is anything else."""
    parts = urlsplit(origin)
    if parts.scheme != "https" or not parts.hostname or origin != f"https://{parts.netloc}" or parts.username is not None:
        raise ValueError("origin")
    return parts.hostname


class StoreUnsafe(Exception):
    """The folder or file cannot be trusted. The text is one word, never a path."""


class TooMany(Exception):
    """This owner asked for LINKS_AN_HOUR links within the hour."""


def path_for(state):
    return Path(state) / DIRNAME / FILENAME


def _hash(secret):
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


def passes(exc):
    """Whether this error of SQLite's says nothing against the file: somebody is using it, or there is no room just now. Any other one stays."""
    return getattr(exc, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL, sqlite3.SQLITE_NOMEM)


def _safe(path):
    """True when the store is there and private, False when there is none."""
    for part, kind in ((path.parent, stat.S_ISDIR), (path, stat.S_ISREG)):
        try:
            st = os.lstat(part)
        except FileNotFoundError:
            return False
        except PermissionError:
            raise StoreUnsafe("unsafe") from None
        if not kind(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise StoreUnsafe("unsafe")
    return True


def _schema(db):
    return db.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()


@lru_cache(maxsize=1)
def _expected_schema():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA)
        return _schema(db)


class Store:
    def __init__(self, state, wait=None, people=None):
        """`wait` (the small server gives it) says how many seconds this visitor has left, or raises when he may not go on. It is asked before every wait for
        the file, and in a change once more right before it is kept: what it stops there never happened.
        `people`: only for these is anybody signed in, sent a code or remembered. Somebody who was taken out keeps his passkey for later, but can't use it."""
        self._path, self._wait, self._people = path_for(state), wait or (lambda: 10), people

    @staticmethod
    def ends(now, seconds):
        """The moment from which a link or code that was made at `now` is refused: counted in whole seconds, as the file has them."""
        return datetime.fromtimestamp(int(now.timestamp()) + seconds, timezone.utc)

    def _may(self, who):
        return self._people is None or who in self._people

    def __repr__(self):
        return "Store()"

    @contextmanager
    def _change(self, after=None):
        """One transaction, alone with the file. EXCLUSIVE: it waits here for whoever reads or writes, so COMMIT waits for nobody and the last look at
        `wait` holds for what is kept. A transaction that only keeps other writers out would wait for readers in COMMIT, after that look.
        `after` runs when the change is kept for good, still alone with the file."""
        if not _safe(self._path):
            self._path.parent.mkdir(mode=0o700, exist_ok=True)
            try:
                os.close(os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
            except PermissionError:
                raise StoreUnsafe("unsafe") from None
            if not _safe(self._path):
                raise StoreUnsafe("unsafe")
        with closing(sqlite3.connect(self._path, isolation_level=None, timeout=min(10, self._wait()))) as db:
            if after:
                db.execute("PRAGMA locking_mode=EXCLUSIVE")   # COMMIT does not let go of the file then, only closing it does
            db.execute("BEGIN EXCLUSIVE")
            try:
                found = _schema(db)
                if not found:
                    for line in SCHEMA.strip().splitlines():
                        db.execute(line)
                elif found != _expected_schema():   # a trigger or a view could keep what we delete. So new tables one day need a step of their own here
                    raise StoreUnsafe("schema")
                yield db
                self._wait()
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            if after:
                after()

    def new_link(self, who, now):
        """The secret of a new link for the owner `who`. It ends every earlier link of his."""
        if not isinstance(who, str) or not who:
            raise ValueError("who")
        at = int(now.timestamp())
        secret = secrets.token_urlsafe(32)
        with self._change() as db:
            db.execute("DELETE FROM links WHERE made<=?", (at - 3600,))
            if db.execute("SELECT count(*) FROM links WHERE who=?", (who,)).fetchone()[0] >= LINKS_AN_HOUR:
                raise TooMany()
            db.execute("UPDATE links SET used=1 WHERE who=?", (who,))
            db.execute("INSERT INTO links(hash,who,made) VALUES(?,?,?)", (_hash(secret), who, at))
        return secret

    def redeem(self, secret, now):
        """(session secret, seconds it lasts) for a link that is unused and in time, else None. The link is spent in the same step."""
        if not isinstance(secret, str) or not SECRET.fullmatch(secret) or not _safe(self._path):
            return None
        at = int(now.timestamp())
        with self._change() as db:
            row = db.execute("SELECT who FROM links WHERE hash=? AND used=0 AND made<=? AND made>?", (_hash(secret), at, at - LINK_MINUTES * 60)).fetchone()
            if row is None or not self._may(row[0]):
                return None
            db.execute("UPDATE links SET used=1 WHERE hash=?", (_hash(secret),))
            self._turn(db, row[0])   # he has his phone: what a stranger's guesses at his password locked is open again
            db.execute("DELETE FROM wrong WHERE who=?", row)
            db.execute("DELETE FROM locks WHERE who=?", row)
            return self._sign_in(db, row[0], at)

    @staticmethod
    def _sign_in(db, who, at):
        session, lasts = secrets.token_urlsafe(32), SESSION_DAYS * 86_400
        db.execute("DELETE FROM sessions WHERE until<=?", (at,))
        db.execute("INSERT INTO sessions VALUES(?,?,?,?)", (_hash(session), who, at, at + lasts))
        db.execute("DELETE FROM sessions WHERE who=? AND hash NOT IN (SELECT hash FROM sessions WHERE who=? ORDER BY made DESC, rowid DESC LIMIT ?)", (who, who, PHONES))
        return session, lasts

    @staticmethod
    def _turn(db, who):
        """Something newer happened: a password check that began before it (console_credentials.py) may not finish into a code any more."""
        db.execute("INSERT INTO turns VALUES(?,1) ON CONFLICT(who) DO UPDATE SET n=n+1", (who,))
        db.execute("UPDATE codes SET used=1 WHERE who=?", (who,))

    def session(self, secret, now):
        """(who, until) of a signed-in phone, else None. Reads only."""
        if not isinstance(secret, str) or not SECRET.fullmatch(secret) or not _safe(self._path):
            return None
        with closing(sqlite3.connect(f"file:{quote(str(self._path))}?mode=ro", uri=True, timeout=min(5, self._wait()))) as db:
            row = db.execute("SELECT who, until FROM sessions WHERE hash=? AND until>?", (_hash(secret), int(now.timestamp()))).fetchone()
        return (row[0], datetime.fromtimestamp(row[1], timezone.utc)) if row and self._may(row[0]) else None

    @contextmanager
    def unchanged(self):
        """While this is open nothing in the file changes, so nobody is switched off or taken out either: shut() waits. Yields True;
        False when there is no file yet or it can't be used at all; None when somebody is changing it right now: come back later."""
        try:
            there = _safe(self._path)
        except (StoreUnsafe, OSError):
            there = False
        if not there:
            yield False
            return
        db = None
        try:
            try:
                db = sqlite3.connect(f"file:{quote(str(self._path))}?mode=ro", uri=True, timeout=0, isolation_level=None)
                db.execute("BEGIN")
                db.execute("SELECT count(*) FROM sqlite_master").fetchone()   # reading is what holds it, until it is closed
                free = True
            except sqlite3.Error as exc:   # damaged, or not to be opened: it must not stop Hass's other replies
                free = None if passes(exc) else False
            yield free
        finally:
            if db:
                db.close()

    def sign_out(self, who):
        """Every phone and every open link of this owner ends now, and no device of his is remembered: a passkey then needs a code again.
        Returns how many phones were signed in."""
        if not _safe(self._path):
            return 0
        with self._change() as db:
            return self._end(db, who)

    def _end(self, db, who):
        db.execute("UPDATE links SET used=1 WHERE who=?", (who,))
        self._turn(db, who)
        db.execute("DELETE FROM devices WHERE who=?", (who,))
        return db.execute("DELETE FROM sessions WHERE who=?", (who,)).rowcount

    def set_aside(self):
        """The whole folder gets another name, unread. Then nobody is signed in and no password, passkey or waiting text counts any more."""
        os.rename(self._path.parent, self._path.parent.with_name(f"{DIRNAME}-damaged-{time.time_ns()}"))

    def shut(self, new_settings, who=None):
        """Signs `who` out as above, or everybody (None), and puts new settings in place. `new_settings()` checks them, or raises, and returns the call that
        does it. Nobody can sign in meanwhile: what was kept before is ended here, and what comes after sees the new settings. In this order: signed out
        for good, then the settings. So when it breaks off in between, they are signed out, the settings are the old ones, and it can be done again.
        Returns how many phones were signed in."""
        put = []
        with self._change(lambda: put[0]()) as db:
            put.append(new_settings())
            everybody = db.execute("SELECT who FROM links UNION SELECT who FROM sessions UNION SELECT who FROM codes UNION SELECT who FROM devices UNION SELECT who FROM passwords").fetchall()
            ended = sum(self._end(db, one) for one in ([who] if who else [row[0] for row in everybody]))
            return ended
