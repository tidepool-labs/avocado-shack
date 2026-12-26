"""AGE-8149: an owner's passkeys for the console (Face ID, fingerprint), and which devices of his are known. Built, off: nothing uses it yet.

On a phone the invite signed in, its owner adds a passkey: the phone makes a key pair and keeps the secret half; this file gets the public
one. To sign in, the phone looks at its owner and signs a challenge of ours. On a device we remember that is all. On any other one (a
passkey travels along to his other devices) the six digits Hass texts him are needed too, as with a password.

WebAuthn, as little of it as we use: only ES256, which every phone has; no attestation (we don't ask what make of phone it is); the
browser hands over the authenticator data itself, so nothing here reads CBOR. What is signed must be for our own address, by a phone
that has just checked its owner, and answer a challenge of ours that is under CHALLENGE_MINUTES old and was not used before.

A challenge is not kept in the file: it carries its time and our seal. So a stranger who asks for thousands of them fills nothing, and
only an answer that is signed right is written down. Every refusal looks the same. A lock on the password does not touch passkeys.
"""
import hashlib
import hmac
import json
import secrets
import sqlite3
from base64 import urlsafe_b64decode, urlsafe_b64encode
from contextlib import closing
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hashes import SHA256

from hass.console_credentials import Credentials, Try
from hass.console_store import PHONES, SECRET, _hash, _safe

CHALLENGE_MINUTES = 5
PASSKEYS = 10          # per owner
DEVICE_DAYS = 365      # how long a device is remembered; then the six digits again
PRESENT, CHECKED, MADE, EXTRA = 1, 4, 64, 128   # flags of the authenticator data: touched, owner checked, a new key is in it, extensions follow
KEY = bytes.fromhex("a5010203262001215820"), bytes.fromhex("225820")   # an ES256 public key, always in this form: KEY[0] x KEY[1] y
MAX = 4096


def _b64(raw):
    return urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text):
    return urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _bytes(*values):
    return all(isinstance(v, bytes) and 0 < len(v) <= MAX for v in values)


class Passkeys(Credentials):
    """`origin` is the website's own address, like https://shop.example: a passkey made for it works nowhere else."""

    def __init__(self, state, origin, wait=None, people=None):
        super().__init__(state, wait, people)
        parts = urlsplit(origin)
        if parts.scheme != "https" or not parts.hostname or origin != f"https://{parts.netloc}" or parts.username is not None:
            raise ValueError("origin")
        self.origin, self.site = origin, parts.hostname

    def __repr__(self):
        return "Passkeys()"

    # what the browser is asked

    def challenge(self, now):
        """The challenge for signing in, for anybody who opens the page."""
        with self._change() as db:
            return self._seal(self._key(db), "in", int(now.timestamp()))

    def new_passkey(self, session, now):
        """What the browser needs to make a passkey for whoever is signed in with `session`: (challenge, his id, the passkeys he has); None when nobody is."""
        at = int(now.timestamp())
        if not self._known(session):
            return None
        with self._change() as db:
            who = self._who(db, session, at)
            if who is None:
                return None
            key = self._key(db)
            person = hmac.digest(key, b"person:" + who.encode("utf-8"), "sha256")   # the phone keeps it: it says nothing about him
            return self._seal(key, "add:" + _hash(session), at), person, [i for i, in db.execute("SELECT id FROM passkeys WHERE who=? ORDER BY made", (who,))]

    # what the browser brings

    def add(self, session, client, data, now):
        """Keep the passkey a signed-in phone just made; whether it was kept. `client` is clientDataJSON, `data` the authenticator data."""
        if not self._known(session) or not _bytes(client, data):
            return False
        at = int(now.timestamp())
        made = self._made(data)
        if made is None:
            return False
        with self._change() as db:
            who = self._who(db, session, at)
            if who is None or not self._answers(db, client, "webauthn.create", "add:" + _hash(session), at):
                return False
            if db.execute("SELECT count(*) FROM passkeys WHERE who=?", (who,)).fetchone()[0] >= PASSKEYS or db.execute("SELECT 1 FROM passkeys WHERE id=?", made[:1]).fetchone():
                return False
            db.execute("INSERT INTO passkeys(id,who,key,count,made) VALUES(?,?,?,?,?)", (made[0], who, made[1], made[2], at))
        return True

    def sign_in(self, passkey, client, data, signature, device, now, send=None):
        """((session secret, seconds it lasts) or None, Try) for a signed challenge. On a device of his we remember: the session. On any
        other: a Try with the code for his phone, to go on with confirm(). Refused: (None, Try()). The name the browser may send along is
        not looked at: it is not signed, and whose passkey it is stands in our file. `send`: see _code_and_text."""
        refused, at = (None, Try()), int(now.timestamp())
        if not _bytes(passkey, client, data, signature) or not _safe(self._path):
            return refused
        with closing(sqlite3.connect(f"file:{quote(str(self._path))}?mode=ro", uri=True, timeout=min(5, self._wait()))) as db:
            row = db.execute("SELECT key, who, (SELECT n FROM turns WHERE turns.who=passkeys.who) FROM passkeys WHERE id=?", (passkey,)).fetchone()
        count = self._checked(data)
        if row is None or not self._may(row[1]) or count is None or len(data) > 37 and not data[32] & EXTRA:
            return refused
        try:
            ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), row[0]).verify(signature, data + hashlib.sha256(client).digest(), ec.ECDSA(SHA256()))
        except (InvalidSignature, ValueError):
            return refused
        with self._code_and_text(send) as (db, made):
            now_is = db.execute("SELECT key, who, (SELECT n FROM turns WHERE turns.who=passkeys.who), count FROM passkeys WHERE id=?", (passkey,)).fetchone()
            if now_is is None or now_is[:3] != row or not self._answers(db, client, "webauthn.get", "in", at):   # taken away, or signed out everywhere, since
                return refused
            if (count or now_is[3]) and count <= now_is[3]:   # a phone that counts has counted further before: a copy of it
                return refused
            who = row[1]
            db.execute("UPDATE passkeys SET count=?, used=? WHERE id=?", (count, at, passkey))
            if isinstance(device, str) and SECRET.fullmatch(device) and db.execute(
                    "SELECT 1 FROM devices WHERE hash=? AND who=? AND made>?", (_hash(device), who, at - DEVICE_DAYS * 86_400)).fetchone():
                return self._sign_in(db, who, at), Try()
            return None, self._new_code(db, made, who, at, passkey=True)

    # his devices and passkeys

    def remember(self, session, now):
        """A secret for the cookie of this signed-in device: from now on his passkey alone signs it in. None when nobody is signed in."""
        if not self._known(session):
            return None
        at, secret = int(now.timestamp()), secrets.token_urlsafe(32)
        with self._change() as db:
            who = self._who(db, session, at)
            if who is None:
                return None
            db.execute("INSERT INTO devices VALUES(?,?,?)", (_hash(secret), who, at))
            db.execute("DELETE FROM devices WHERE who=? AND hash NOT IN (SELECT hash FROM devices WHERE who=? ORDER BY made DESC, rowid DESC LIMIT ?)", (who, who, PHONES))
        return secret

    def mine(self, session, now):
        """[(id, made, last used or None)] of the passkeys of whoever is signed in, the oldest first."""
        if not self._known(session):
            return []
        with self._change() as db:
            rows = db.execute("SELECT id, made, used FROM passkeys WHERE who=? ORDER BY made, rowid", (self._who(db, session, int(now.timestamp())),)).fetchall()
        return [(i, *(t and datetime.fromtimestamp(t, timezone.utc) for t in times)) for i, *times in rows]

    def remove(self, session, passkey, now):
        """Take one of his own passkeys away; whether there was one. Phones that are signed in stay so: signing out is its own button."""
        if not self._known(session) or not _bytes(passkey):
            return False
        with self._change() as db:
            return db.execute("DELETE FROM passkeys WHERE id=? AND who=?", (passkey, self._who(db, session, int(now.timestamp())))).rowcount == 1

    # the parts

    def _known(self, session):
        return isinstance(session, str) and SECRET.fullmatch(session) is not None and _safe(self._path)

    def _who(self, db, session, at):
        row = db.execute("SELECT who FROM sessions WHERE hash=? AND until>?", (_hash(session), at)).fetchone()
        return row[0] if row and self._may(row[0]) else None

    @staticmethod
    def _key(db):
        db.execute("INSERT OR IGNORE INTO seal VALUES(1,?)", (secrets.token_bytes(32),))
        return db.execute("SELECT key FROM seal").fetchone()[0]

    @staticmethod
    def _seal(key, what, at, nonce=None):
        head = at.to_bytes(8, "big") + (nonce or secrets.token_bytes(16))
        return head + hmac.digest(key, b"challenge:" + head + what.encode("ascii"), "sha256")

    def _answers(self, db, client, kind, what, at):
        """Whether `client` answers an unused challenge of ours for `what`, on our own page. It is used up in the same step."""
        try:
            told = json.loads(client)
            given = _unb64(told["challenge"])
            made = int.from_bytes(given[:8], "big")
            if told["type"] != kind or told["origin"] != self.origin or told.get("crossOrigin", False) is not False or len(given) != 56:
                return False
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return False
        if not hmac.compare_digest(given, self._seal(self._key(db), what, made, given[8:24])) or not at - CHALLENGE_MINUTES * 60 < made <= at:
            return False
        db.execute("DELETE FROM spent WHERE at<=?", (at - CHALLENGE_MINUTES * 60,))
        return db.execute("INSERT OR IGNORE INTO spent VALUES(?,?)", (hashlib.sha256(given).hexdigest(), made)).rowcount == 1

    def _checked(self, data):
        """The phone's own count when `data` is for our address and the phone has just checked its owner, else None."""
        if len(data) < 37 or not hmac.compare_digest(data[:32], hashlib.sha256(self.site.encode("ascii")).digest()) or data[32] & (PRESENT | CHECKED) != PRESENT | CHECKED:
            return None
        return int.from_bytes(data[33:37], "big")

    def _made(self, data):
        """(id, public key, count) of the new passkey in `data`, else None."""
        count = self._checked(data)
        if count is None or not data[32] & MADE:
            return None
        size = int.from_bytes(data[53:55], "big")   # after 16 bytes that name the make of the phone
        passkey, key, rest = data[55:55 + size], data[55 + size:132 + size], data[132 + size:]
        if not 16 <= size <= 1023 or len(key) != 77 or key[:10] != KEY[0] or key[42:45] != KEY[1] or rest and not data[32] & EXTRA:
            return None
        point = b"\x04" + key[10:42] + key[45:]
        try:
            ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
        except ValueError:   # not on the curve
            return None
        return passkey, point, count
