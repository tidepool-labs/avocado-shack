"""AGE-8149: what an owner texts Hass about the console: `console` (a new sign-in link) and `sign out everywhere`. Built, off.

Without the `console` block of hass/console_server.py these are words like any others. Only for the person himself: a new text of his own, from his own
address in his own private chat, and only when that chat is one of the console's people. It reads and changes nothing in the shop, so it also works while
changes are paused. `sign out everywhere` also works after the console was switched off, or for a person who was taken out: it only takes access away.

The secret of the link stands behind the #: a browser keeps that part to itself. The link goes to the outbox like any reply but not to the transcript, and no model gets it: it is a key, for ten minutes and one use.
"""
import re
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime

from hass import console_store
from hass.voice import plain

LINK, OUT = ("console", "open console", "open the console"), ("sign out everywhere", "sign me out everywhere")
OFTEN = "You asked for a lot of links in the last hour, so please wait a bit. The newest one still works for ten minutes after it came."
LATE = "Your way into the console ran out before I could send it. Please ask for it again."
SENT = "(a link or code for the console)"   # what stays in the outbox once it went, and in a backup
PASTED = re.compile(r"(/admin/link#)[A-Za-z0-9_-]+")
BROKEN = "I couldn't do that for the console right now. Please try again in a few minutes."


# a text with a link or a code in it, on its way

def put(db, chat, words, at, until=None, reply_to=None):
    """A text into the outbox. `until`: when the link or code in it stops working; from then on it is not sent any more. The caller has the transaction."""
    row = db.execute("INSERT INTO outbox(chat, text, attachments, created_at, reply_to) VALUES(?,?,'[]',?,?)", (chat, plain(words), at.isoformat(), reply_to)).lastrowid
    if until:
        db.execute("CREATE TABLE IF NOT EXISTS console_text(outbox_id INTEGER PRIMARY KEY, until TEXT NOT NULL)")   # not there while the console was never used
        db.execute("INSERT INTO console_text(outbox_id, until) VALUES(?,?)", (row, until.isoformat()))


def _until(db, row_id):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='console_text'").fetchone():
        found = db.execute("SELECT until FROM console_text WHERE outbox_id=?", (row_id,)).fetchone()
        return found and datetime.fromisoformat(found[0])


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
    """Takes every link and code out of a copy of the conversation file (hass/statebackup.py); whether that worked."""
    try:
        with closing(sqlite3.connect(path)) as db, db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='console_text'").fetchone():
                db.execute("PRAGMA secure_delete=ON")
                db.execute("UPDATE outbox SET text=? WHERE id IN (SELECT outbox_id FROM console_text)", (SENT,))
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
    from hass import console_server   # lazy: it imports this module
    store = console_store.Store(conv.sdir)
    try:
        site, _, people = console_server.settings(conv.sdir)
        on = msg.chat in people.values()
    except console_server.Off:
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
                there = console_server.settings(conv.sdir)
                if there[0] != site or msg.chat not in there[2].values():
                    raise console_server.Off("changed")
                return 10
            link = f"{site}{console_server.MOUNT}/link#{console_store.Store(conv.sdir, still).new_link(msg.chat, now)}"
            text, done = f"Here is your way into the console. It works once, for ten minutes. It is only for you, so please don't pass it on.\n{link}", "console-link"
            until = store.ends(now, console_store.LINK_MINUTES * 60)
    except console_store.TooMany:
        text, done = OFTEN, "console-often"
    except Exception:  # noqa: BLE001 - the store can't be used; its words are not for the owner
        text, done = BROKEN, "console-failed"
    put(conv.db, msg.chat, text, now, until, conv._answering)
    conv._record(msg, done, owner=conv._is_owner(msg))
    return done
