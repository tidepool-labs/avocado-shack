"""AGE-8149: an owner's own password for the console, the code that goes with it, and the lock after wrong tries. Built, off: nothing uses it yet.

An invite (console_store.Store: a link that works once) signs a phone in. There its owner sets a password. On another device he gives that
password AND the six digits Hass texts him; only both together make a session. A new invite takes every lock away again.

The same private file as the sessions (`<state>/console/signin.sqlite3`). It keeps a slow salted hash (scrypt) of each password, and hashes of
the codes; never a password or a code. No error, repr or return value holds a password. What a visitor may be told is one thing for every
refusal: unknown person, no password, wrong, locked and too many codes all come back as the same empty Try, after the same slow work.
"""
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import unicodedata
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from urllib.parse import quote

from hass.console_store import SECRET, Store, _hash, _safe

SHORTEST, LONGEST = 12, 200
CODE_MINUTES, CODE_TRIES = 5, 3
CODES_AN_HOUR = 5                       # per person: how often his phone can be made to buzz
WRONG, WITHIN, LOCK = 5, 900, 900       # so many wrong tries in WITHIN seconds lock his password for LOCK seconds
WRONG_A_DAY, DAY = 10, 86_400           # and so many in a day until he gets a new invite
FOR_GOOD = 2**62
COST = {"n": 2**15, "r": 8, "p": 1, "maxmem": 2**26, "dklen": 32}   # about 32 MB and a tenth of a second for each guess
PASSKEY_CODE = "passkey."   # part of the stored lookup hash; old, unmarked codes are only taken with passwords on
COMMON = {"password", "passwort", "qwertyuiop", "qwertyuiopasdf", "iloveyou", "letmeinplease", "welcome", "administrator", "changeme", "avocado",
          "avocadoshack", "theavocadoshack", "sunshine", "abcdefghijkl", "abcdefghijklmnop"}


class Weak(ValueError):
    """The text is one word: short, long or common."""


@dataclass(frozen=True)
class Try:
    """`pending` goes to the visitor's browser and `code` to the owner's phone; both None: refused, and nobody is told why.
    `locked` is for the owner's phone only: this very try locked his password."""
    pending: str | None = field(default=None, repr=False)
    code: str | None = field(default=None, repr=False)
    locked: bool = False


def _plain(password):
    return unicodedata.normalize("NFKC", password)   # one keyboard's é is another one's e + accent


def check_new(password):
    """Raise Weak unless this may become a password. Length is what counts; no rule about capitals or signs."""
    text = _plain(password) if isinstance(password, str) else ""
    if len(text) < SHORTEST:
        raise Weak("short")
    if len(text) > LONGEST:
        raise Weak("long")
    core = re.sub(r"[\W_]", "", text.casefold())
    if len(set(core)) < 5 or core.strip("0123456789") in COMMON or core.isdigit():   # digits only: a phone number, a date, 1234...
        raise Weak("common")


def _slow(password, salt):
    return hashlib.scrypt(_plain(password).encode("utf-8", "surrogatepass"), salt=salt, **COST)


class Credentials(Store):
    """The tables, and what a new link and a sign-out do to them, are the Store's: both classes open the same file."""

    def __repr__(self):
        return "Credentials()"

    def set_password(self, session, password, now):
        """The password of whoever is signed in with `session`; False when nobody is. His other devices and open codes end and
        no device is remembered, this one stays signed in."""
        check_new(password)
        salt = os.urandom(16)
        kept = _slow(password, salt)
        if not isinstance(session, str) or not SECRET.fullmatch(session) or not _safe(self._path):
            return False
        at = int(now.timestamp())
        with self._change() as db:
            row = db.execute("SELECT who FROM sessions WHERE hash=? AND until>?", (_hash(session), at)).fetchone()
            if row is None or not self._may(row[0]):
                return False
            db.execute("INSERT OR REPLACE INTO passwords VALUES(?,?,?,?)", (row[0], salt, kept, at))
            db.execute("DELETE FROM sessions WHERE who=? AND hash<>?", (row[0], _hash(session)))
            db.execute("DELETE FROM devices WHERE who=?", row)
            self._turn(db, row[0])
            db.execute("UPDATE links SET used=1 WHERE who=?", row)
        return True

    def password(self, who, password, now, send=None):
        """The Try for a password somebody typed. The try is written down as wrong BEFORE the slow check and taken back when it was right,
        so many guesses at the same moment count like guesses one after the other. A sign-out, a new link or a new password while the slow
        check runs is newer than this try: it then changes nothing any more. `send`: see _code_and_text."""
        given = password if isinstance(password, str) and len(password) <= LONGEST else ""
        at, row, mine, locked, turn = int(now.timestamp()), None, None, False, None
        if isinstance(who, str) and who and _safe(self._path):
            with self._change() as db:
                row = db.execute("SELECT salt, hash FROM passwords WHERE who=?", (who,)).fetchone()
                turn = db.execute("SELECT n FROM turns WHERE who=?", (who,)).fetchone()
                if row and not self._locked(db, who, at):
                    mine, locked = self._wrong(db, who, at)
        right = hmac.compare_digest(_slow(given, row[0] if row else b"nobody's salt..."), row[1] if row else bytes(32))
        if not right or mine is None:
            return Try(locked=locked)
        with self._code_and_text(send) as (db, made):
            if db.execute("SELECT n FROM turns WHERE who=?", (who,)).fetchone() != turn:
                return Try(locked=locked)
            db.execute("DELETE FROM wrong WHERE id=?", (mine,))
            db.execute("DELETE FROM locks WHERE who=? AND by=?", (who, mine))   # right after all; a lock another try set since stays
            return self._new_code(db, made, who, at)

    @contextmanager
    def _code_and_text(self, send):
        """A _change in which one new code may be made. `send(who, code)` then texts it and says whether that worked: after the code is kept, but still alone
        with the file, so the next code of his, by whichever way, is made after this text is on its way. The last text he gets has the code that works.
        A code whose text can't go out is not one of his CODES_AN_HOUR."""
        made, sent = [], []
        with self._change(lambda: sent.extend(send(who, code) for who, code, _ in made if send)) as db:
            yield db, made
        if False in sent:
            with self._change() as db:
                db.execute("DELETE FROM codes WHERE hash=?", (_hash(made[0][2]),))

    def _new_code(self, db, made, who, at, *, passkey=False):
        """The Try with a new code for his phone; an empty one when it got CODES_AN_HOUR already."""
        pending, code = secrets.token_urlsafe(32), f"{secrets.randbelow(10**6):06d}"
        if passkey:
            pending = PASSKEY_CODE + pending
        db.execute("DELETE FROM codes WHERE made<=?", (at - 3600,))
        if db.execute("SELECT count(*) FROM codes WHERE who=?", (who,)).fetchone()[0] >= CODES_AN_HOUR:
            return Try()
        db.execute("UPDATE codes SET used=1 WHERE who=?", (who,))   # only his newest code works
        db.execute("INSERT INTO codes(hash,who,code,made) VALUES(?,?,?,?)", (_hash(pending), who, self._code(pending, code), at))
        made.append((who, code, pending))
        return Try(pending, code)

    def confirm(self, pending, code, now, *, passwords=True):
        """((session secret, seconds it lasts) or None, whether this try locked his password). Three tries a code; with passwords on, a wrong code counts there too."""
        if not isinstance(pending, str) or not (passwords or pending.startswith(PASSKEY_CODE)) \
                or not SECRET.fullmatch(pending.removeprefix(PASSKEY_CODE)) or not _safe(self._path):
            return None, False
        at = int(now.timestamp())
        with self._change() as db:
            row = db.execute("SELECT who, code FROM codes WHERE hash=? AND used=0 AND tries<? AND made<=? AND made>?",
                             (_hash(pending), CODE_TRIES, at, at - CODE_MINUTES * 60)).fetchone()
            if row is None or not self._may(row[0]):
                return None, False
            if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code) or not hmac.compare_digest(row[1], self._code(pending, code)):
                db.execute("UPDATE codes SET tries=tries+1 WHERE hash=?", (_hash(pending),))
                return None, passwords and self._wrong(db, row[0], at)[1]
            db.execute("UPDATE codes SET used=1 WHERE hash=?", (_hash(pending),))
            return self._sign_in(db, row[0], at), False

    def whose(self, pending):
        """The owner a code was made for: whom to text. Never something to tell the visitor. Reads only."""
        if not isinstance(pending, str) or not SECRET.fullmatch(pending.removeprefix(PASSKEY_CODE)) or not _safe(self._path):
            return None
        with closing(sqlite3.connect(f"file:{quote(str(self._path))}?mode=ro", uri=True, timeout=min(5, self._wait()))) as db:
            row = db.execute("SELECT who FROM codes WHERE hash=?", (_hash(pending),)).fetchone()
        return row and row[0]

    @staticmethod
    def _code(pending, code):
        """Six digits alone are quickly guessed from a hash; the browser's own secret, which is not in the file, is part of it."""
        return hashlib.sha256(f"{pending}:{code}".encode("ascii")).hexdigest()

    @staticmethod
    def _locked(db, who, at):
        return db.execute("SELECT 1 FROM locks WHERE who=? AND until>?", (who, at)).fetchone() is not None

    @staticmethod
    def _wrong(db, who, at):
        """(the row of this wrong try, whether it locks his password)."""
        mine = db.execute("INSERT INTO wrong(who,at) VALUES(?,?)", (who, at)).lastrowid
        db.execute("DELETE FROM wrong WHERE at<=?", (at - DAY,))
        day, lately = db.execute("SELECT count(*), coalesce(sum(at>?),0) FROM wrong WHERE who=?", (at - WITHIN, who)).fetchone()
        until = FOR_GOOD if day >= WRONG_A_DAY else at + LOCK if lately >= WRONG else None
        if until is not None:
            db.execute("INSERT INTO locks VALUES(?,?,?) ON CONFLICT(who) DO UPDATE SET until=max(until,excluded.until), by=excluded.by", (who, until, mine))
        return mine, until is not None
