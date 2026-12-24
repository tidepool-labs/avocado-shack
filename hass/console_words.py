"""AGE-8149: what an owner texts Hass about the console: `console` (a new sign-in link) and `sign out everywhere`. Built, off.

Without the `console` block of hass/console_server.py these are words like any others. Only for the person himself: a new text of his own, from his own
address in his own private chat, and only when that chat is one of the console's people. It reads and changes nothing in the shop, so it also works while
changes are paused. `sign out everywhere` also works after the console was switched off, or for a person who was taken out: it only takes access away.

The secret of the link stands behind the #: a browser keeps that part to itself. The link goes to the outbox like any reply but not to the transcript, and no model gets it: it is a key, for ten minutes and one use.
"""
import re

from hass import console_store
from hass.voice import plain

LINK, OUT = ("console", "open console", "open the console"), ("sign out everywhere", "sign me out everywhere")
OFTEN = "You asked for a lot of links in the last hour, so please wait a bit. The newest one still works for ten minutes after it came."
BROKEN = "I couldn't do that for the console right now. Please try again in a few minutes."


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
    from hass import console_server, conversation   # lazy: both import this module
    store = console_store.Store(conv.sdir)
    try:
        site, _, people = console_server.settings(conv.sdir)
        on = msg.chat in people.values()
    except console_server.Off:
        on = False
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
                now = console_server.settings(conv.sdir)
                if now[0] != site or msg.chat not in now[2].values():
                    raise console_server.Off("changed")
                return 10
            link = f"{site}{console_server.MOUNT}/link#{console_store.Store(conv.sdir, still).new_link(msg.chat, conv._now())}"
            text, done = f"Here is your way into the console. It works once, for ten minutes. It is only for you, so please don't pass it on.\n{link}", "console-link"
    except console_store.TooMany:
        text, done = OFTEN, "console-often"
    except Exception:  # noqa: BLE001 - the store can't be used; its words are not for the owner
        text, done = BROKEN, "console-failed"
    conv.db.execute("INSERT INTO outbox(chat, text, attachments, created_at, reply_to) VALUES(?,?,'[]',?,?)",
                    (msg.chat, plain(text), conversation._iso(conv._now()), conv._answering))
    conv._record(msg, done, owner=conv._is_owner(msg))
    return done
