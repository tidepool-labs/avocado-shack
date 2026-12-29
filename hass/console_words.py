"""AGE-8149: what an owner texts Hass about the console: `console` (a new sign-in link) and `sign out everywhere`. Built, off.

Without the `console` block of Hass's settings (hass/console_settings.py) these are words like any others. Only for the person himself: a new text of his own, from his own
address in his own private chat, and only when that chat is one of the console's people. It reads and changes nothing in the shop, so it also works while
changes are paused. `sign out everywhere` also works after the console was switched off, or for a person who was taken out: it only takes access away.

The secret of the link stands behind the #: a browser keeps that part to itself. The link goes to the outbox like any reply but not to the transcript, and no model gets it: it is a key, for ten minutes and one use.
"""
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import time
from contextlib import closing
from itertools import islice
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from hass import console_store
from hass.voice import plain

LINK, OUT = ("console", "open console", "open the console"), ("sign out everywhere", "sign me out everywhere")
OFTEN = "You asked for a lot of links in the last hour, so please wait a bit. The newest one still works for ten minutes after it came."
LATE = "Your way into the console ran out before I could send it. Please ask for it again."
SENT = "(a link or code for the console)"   # what stays in the outbox once it went, and in a backup
PASTED = re.compile(r"(/admin/link#)[A-Za-z0-9_-]+")
BROKEN = "I couldn't do that for the console right now. Please try again in a few minutes."


LOG = logging.getLogger("hass.console")
MOST, LONGEST = 100, 600   # texts that wait, characters in one
AN_HOUR = 20               # of all console texts to one person: as many are taken in, as many wait, and as many are handed over. He gets at most 5 links and 5 codes, and a few that say what changed


# from the console's server to Hass: a file for each text, in the console's own folder. So that server never opens the file with everybody's chats.

def drop(state, chat, words, until=None):
    """The server's side. Raises when it can't be kept."""
    folder = console_store.path_for(state).parent
    if sum(1 for _ in folder.glob("text-*.json")) >= MOST:
        raise OSError("full")
    name = f"{time.time_ns():020d}-{secrets.token_hex(4)}"
    fd = os.open(folder / f"new-{name}", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with open(fd, "w", encoding="utf-8") as fh:
        json.dump({"chat": chat, "words": words, "until": until and until.isoformat()}, fh)
    os.replace(folder / f"new-{name}", folder / f"text-{name}.json")   # Hass sees it whole or not at all


def _ours(words, until, now):
    """Whether this is, letter by letter, one of the texts the console has: the one with a code only with six digits and an end within its time, the others without
    one. So whoever has taken the console over can't say anything of his own in Hass's name."""
    from hass.owner_dashboard import signin   # lazy: nothing of the console is loaded while it is off
    if until is None:
        return words in (signin.LOCKED_TEXT, signin.PASSKEY_TEXT, signin.PASSWORD_TEXT)
    code = re.fullmatch(re.escape(signin.CODE_TEXT).replace(r"\{\}", "[0-9]{6}"), words)
    return bool(code) and until <= now + timedelta(seconds=signin.CODE_SECONDS)


def _enough(db, chat, now):
    """Whether as many as he may get were taken in for this person within the hour, or still wait, however old. So the outbox can't fill up while nothing goes out.
    What waits has no other end: that his password is locked or a passkey is new he should also hear after a day without the Mac."""
    since = (now - timedelta(hours=1)).isoformat()
    return (db.execute("SELECT 1 FROM sqlite_master WHERE name='console_text'").fetchone() is not None and db.execute(
        "SELECT count(*) FROM console_text JOIN outbox ON id=outbox_id WHERE chat=? AND (created_at>? OR sent_at IS NULL)", (chat, since)).fetchone()[0] >= AN_HOUR)


def _dropped(path, now):
    """What is in such a file, or None when it is not one of ours. The console could have been made to write anything there."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = fh.read(8 * LONGEST)
    try:
        got = json.loads(data.decode("utf-8"))
        chat, words, until = got["chat"], got["words"], got["until"]
        until = until and datetime.fromisoformat(until)
        if isinstance(chat, str) and isinstance(words, str) and len(words) <= LONGEST and (until is None or until.tzinfo) and _ours(words, until, now):
            return chat, words, until
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def collect(conv):
    """Hass's side, before he sends: only texts for the console's people go to the outbox. hand_over checks again. Never raises: his other texts go on.
    A file goes away before its text is kept for good, so a crash can lose one (its reader asks again) but never repeat it."""
    try:
        with os.scandir(console_store.path_for(conv.sdir).parent) as entries:
            waiting = sorted(entry.path for entry in islice(entries, MOST) if entry.name.startswith("text-") and entry.name.endswith(".json"))
        if not waiting:
            return
        from hass import console_settings   # lazy: it imports conversation, which imports this module
        try:
            people = console_settings.settings(conv.sdir)[2].values()
        except console_settings.Off:
            people = ()
    except FileNotFoundError:   # no console folder
        return
    except Exception as exc:  # noqa: BLE001
        return LOG.error("texts were not collected: %s", type(exc).__name__)
    for path in waiting:
        try:
            try:
                got = _dropped(path, conv._now())
            except OSError:   # a link, or not to be opened
                got = None
            if not got or got[0] not in people:
                os.unlink(path)
                LOG.warning("a text was thrown away")
                continue
            conv.db.execute("BEGIN IMMEDIATE")
            try:
                if not _enough(conv.db, got[0], conv._now()):
                    put(conv.db, got[0], got[1], conv._now(), got[2], checked=True)
                else:
                    LOG.warning("a text was thrown away")
                os.unlink(path)
                conv.db.execute("COMMIT")
            except BaseException:
                conv.db.execute("ROLLBACK")
                raise
        except Exception as exc:  # noqa: BLE001 - class name only
            LOG.error("a text was not collected: %s", type(exc).__name__)


# a text with a link or a code in it, on its way

# A number that is free again is given to the next text, which can be any reply of Hass's: whoever deletes a row, its marker goes with it.
GONE = "CREATE TRIGGER IF NOT EXISTS console_text_gone AFTER DELETE ON outbox BEGIN DELETE FROM console_text WHERE outbox_id=OLD.id; END"


# The two texts with a secret, whole, as #900 wrote them. No other reply is one of these: a secret comes from nowhere else, and what somebody pastes loses it first.
WHOLE = re.compile(r"Here is your way into the console\. It works once, for ten minutes\. It is only for you, so please don't pass it on\.\nhttps://[^\s/]+/admin/link#[A-Za-z0-9_-]{43}"
                   r"|Your code for the Avocado Shack console is [0-9]{6}\. It works for 5 minutes\. If you are not signing in right now, somebody else tried: don't give it to anyone\.")


def prepare(db):
    """When Hass opens his file, before anything is written or sent. A table from before there was the trigger can have markers whose text is gone, and
    their number may already belong to another reply. Only a text that is, from its first to its last letter, one of WHOLE keeps its marker."""
    names = "SELECT count(*) FROM sqlite_master WHERE name IN ('console_text', 'console_text_gone')"
    if db.execute(names).fetchone()[0] != 1:   # no table, or both
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute(names).fetchone()[0] == 1:
            for number, text in db.execute("SELECT outbox_id, text FROM console_text LEFT JOIN outbox ON id=outbox_id").fetchall():
                if not WHOLE.fullmatch(text or ""):
                    db.execute("DELETE FROM console_text WHERE outbox_id=?", (number,))
            db.execute(GONE)
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def put(db, chat, words, at, until=None, reply_to=None, checked=False):
    """A text into the outbox. `until`: when the link or code in it stops working; from then on it is not sent any more. With an end, or `checked`, it
    goes through hand_over. The caller has the transaction."""
    if until or checked:
        db.execute("CREATE TABLE IF NOT EXISTS console_text(outbox_id INTEGER PRIMARY KEY, until TEXT NOT NULL)")   # not there while the console was never used; '': no end
        db.execute(GONE)
    row = db.execute("INSERT INTO outbox(chat, text, attachments, created_at, reply_to) VALUES(?,?,'[]',?,?)", (chat, plain(words), at.isoformat(), reply_to)).lastrowid
    if until or checked:
        db.execute("INSERT INTO console_text(outbox_id, until) VALUES(?,?)", (row, until.isoformat() if until else ""))


def _put_answer(db, chat, words, at, reply_to):
    """What Hass says to one of these words without a link in it. It has no secret and needs no look at the people: the one to a sign-out also goes after `off`. But it is
    the console's, so it doesn't count as one of Hass's replies. The same words still waiting are not said twice. The caller has the transaction."""
    db.execute("CREATE TABLE IF NOT EXISTS console_answer(outbox_id INTEGER PRIMARY KEY)")   # a table of its own: an older version of Hass doesn't look here and sends it like any reply
    db.execute("CREATE TRIGGER IF NOT EXISTS console_answer_gone AFTER DELETE ON outbox BEGIN DELETE FROM console_answer WHERE outbox_id=OLD.id; END")
    db.execute("DELETE FROM outbox WHERE chat=? AND text=? AND sent_at IS NULL AND id IN (SELECT outbox_id FROM console_answer)", (chat, plain(words)))
    put(db, chat, words, at, reply_to=reply_to)
    db.execute("INSERT INTO console_answer SELECT max(id) FROM outbox")


def is_answer(db, row_id):
    """Whether this outbox row is such an answer."""
    return (db.execute("SELECT 1 FROM sqlite_master WHERE name='console_answer'").fetchone() is not None
            and db.execute("SELECT 1 FROM console_answer WHERE outbox_id=?", (row_id,)).fetchone() is not None)


def _send(adapter, chat, words):
    aside = getattr(adapter, "send_aside", None)
    aside(chat, words) if aside else adapter.send(chat, words, [])


def send_answer(adapter, row, words):
    """Whether it went; else it waits for room."""
    if not room(adapter, row["chat"]):
        return False
    _send(adapter, row["chat"], words)
    return True


def _found(db, row_id):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='console_text'").fetchone():
        return db.execute("SELECT until FROM console_text WHERE outbox_id=?", (row_id,)).fetchone()


def _until(db, row_id):
    found = _found(db, row_id)
    return datetime.fromisoformat(found[0]) if found and found[0] else None


def last(db, rows):
    """These outbox rows with the console's behind Hass's other replies, else in their order."""
    return sorted(rows, key=lambda row: 2 if is_checked(db, row["id"]) else is_answer(db, row["id"]))   # an answer first: it never waits for the sign-in file


def room(adapter, chat):
    """Whether a text of the console's may go to this chat now. In Graham's one at a time waits for the Mac; the next one waits here."""
    spare = getattr(adapter, "spare", None)
    return spare is None or spare(chat)


def _drop_old_links(db, chat):
    """A new link ends every earlier one of his, so a text with one that still waits is worth nothing. The caller has the transaction."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='console_text'").fetchone():
        db.execute("PRAGMA secure_delete=ON")
        db.execute("DELETE FROM outbox WHERE chat=? AND sent_at IS NULL AND instr(text, '/admin/link#') AND id IN (SELECT outbox_id FROM console_text WHERE until<>'')", (chat,))


def is_checked(db, row_id):
    """Whether this outbox row goes through hand_over."""
    return _found(db, row_id) is not None


def _note(db, chat, now):
    """Notes that a text goes to this person now, in one step with the count, before it goes: so it also holds for two that send at once, and for one that
    breaks off and sends again. The note's number, or None when he got AN_HOUR within the hour, however long the texts had waited."""
    at = int(now.timestamp())
    db.execute("CREATE TABLE IF NOT EXISTS console_handed(id INTEGER PRIMARY KEY, chat TEXT NOT NULL, at INTEGER NOT NULL)")
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("DELETE FROM console_handed WHERE at<?", (at - 3600,))
        note = None
        if db.execute("SELECT count(*) FROM console_handed WHERE chat=?", (chat,)).fetchone()[0] < AN_HOUR:
            note = db.execute("INSERT INTO console_handed(chat, at) VALUES(?,?)", (chat, at)).lastrowid
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return note


def hand_over(box, adapter, row, words):
    """Sends a text of the console's, if its reader is one of the console's people at this moment; whether it went, or None when it has to wait. `off` and `out` change that only alone
    with the sign-in file, and it is held here from the look at the settings until the text is handed over. So when they are done, no text goes out any more.
    Nobody of the console's, or he got too many within the hour: the text is taken away, also while the Mac is away. There is no room for it, or the file is
    in use right now: the text waits for the next time."""
    from hass import console_settings   # lazy: it imports conversation, which imports this module
    with console_store.Store(box.console_state).unchanged() as free:
        if free is None:
            return None
        try:
            people = console_settings.settings(box.console_state)[2].values() if free else ()
        except console_settings.Off:
            people = ()
        if row["chat"] in people and not room(adapter, row["chat"]):
            return False
        if row["chat"] in people and (note := _note(box.db, row["chat"], box._now())) is not None:
            try:
                _send(adapter, row["chat"], words)
            except Exception:   # it didn't go, so it doesn't count
                box.db.execute("DELETE FROM console_handed WHERE id=?", (note,))
                raise
            return True
    LOG.warning("a text was thrown away")
    box.db.execute("PRAGMA secure_delete=ON")
    box.db.execute("DELETE FROM outbox WHERE id=?", (row["id"],))
    return False


def text_now(db, row, now):
    """The words of this outbox row as they may go out now."""
    until = _until(db, row["id"])
    return LATE if until and until <= now else row["text"]


def went(db, row_id, at):
    """It is sent, at `at`. The link or code in it goes in the same write: one that is marked as sent is never looked at again."""
    if _until(db, row_id):
        db.execute("PRAGMA secure_delete=ON")   # overwritten in the file, not only given free
        db.execute("UPDATE outbox SET sent_at=?, text=? WHERE id=?", (at, SENT, row_id))
    else:
        db.execute("UPDATE outbox SET sent_at=? WHERE id=?", (at, row_id))


def clean_copy(path):
    """Takes every link and code, and the names of hikers, out of a copy of the conversation file (hass/statebackup.py); whether that worked."""
    from hass import club   # lazy: it imports this module
    try:
        with closing(sqlite3.connect(path)) as db, db:
            club.clean_copy(db)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='console_text'").fetchone():
                db.execute("PRAGMA secure_delete=ON")
                db.execute("UPDATE outbox SET text=? WHERE id IN (SELECT outbox_id FROM console_text WHERE until<>'')", (SENT,))
        return True
    except sqlite3.DatabaseError:
        return False


def without_link(msg):
    """The message without the secret of a console link somebody pasted into it, before anything keeps it or a model sees it."""
    return replace(msg, text=PASTED.sub(r"\1...", msg.text)) if msg.text and PASTED.search(msg.text) else msg


# the words

def _his(conv, msg):
    """This is his own address in his own one-to-one chat: an owner's, or Graham's (who need not be an owner of changes). The settings can allow several
    senders in one chat, or a chat id that doesn't say whose it is. That is enough for a change, but not for a key to the console or its end."""
    from hass.conversation import sender_key   # lazy: it imports this module
    direct = re.fullmatch(r"[^;]+;-;([^;]+)", msg.chat or "")
    if not direct or sender_key(direct[1]) is None or sender_key(direct[1]) != sender_key(msg.sender):
        return False
    return conv._is_owner(msg) or (msg.chat == conv.settings.get("gChat") and msg.chat not in conv._owner_chats and sender_key(msg.sender) in conv.settings.get("gKeys", ()))


def take(conv, msg):
    """The disposition when `msg` was one of these words and got its answer, else None: then Hass goes on as always."""
    word = " ".join((msg.text or "").split()).rstrip(".!").casefold()
    if word not in LINK + OUT or msg.from_me or msg.kind != "new" or msg.attachments > 0 or not _his(conv, msg):
        return None
    from hass import console_settings   # lazy: it imports conversation, which imports this module
    store = console_store.Store(conv.sdir)
    try:
        site, _, people, _ = console_settings.settings(conv.sdir)
        on = msg.chat in people.values()
    except console_settings.Off:
        on = False
    now, until = conv._now(), None
    try:
        if word in OUT:
            if not on and not console_store._safe(console_store.path_for(conv.sdir)):
                return None
            store.sign_out(msg.chat)
            text, done = "You are signed out of the console on every phone and computer. To get back in, text me: console.", "console-signed-out"
        elif not on:
            return None
        else:
            def still():   # also looked at right before the link is kept: switched off or taken out while we waited for the file, there is none
                there = console_settings.settings(conv.sdir)
                if there[0] != site or msg.chat not in there[2].values():
                    raise console_settings.Off("changed")
                return 10
            link = f"{site}{console_settings.MOUNT}/link#{console_store.Store(conv.sdir, still).new_link(msg.chat, now)}"
            text, done = f"Here is your way into the console. It works once, for ten minutes. It is only for you, so please don't pass it on.\n{link}", "console-link"
            until = store.ends(now, console_store.LINK_MINUTES * 60)
            _drop_old_links(conv.db, msg.chat)
    except console_store.TooMany:
        text, done = OFTEN, "console-often"
    except Exception:  # noqa: BLE001 - the store can't be used; its words are not for the owner
        text, done = BROKEN, "console-failed"
    if until:
        put(conv.db, msg.chat, text, now, until, conv._answering)
    else:
        _put_answer(conv.db, msg.chat, text, now, conv._answering)
    conv._record(msg, done, owner=conv._is_owner(msg))
    return done
