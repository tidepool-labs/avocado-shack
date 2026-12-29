"""AGE-10269: `who is coming?` The first names and group sizes of the coming hikes, from the club service (deploy/club-worker). Built, off.

On with `"club": {"keyFile": "/path"}` in Hass's settings; without it these are words like any others. Only for an owner, from his own address in his own
private chat. Fixed code answers: no model gets a name. The website promises that a sign-up is deleted 14 days after the hike, so Hass keeps no name either:
the transcript gets SENT in place of the answer, and so does the outbox once the answer went (as with a console link, hass/console_words.py). While the Mac is
away an answer waits, in the outbox or in the relay: for KEEP, then LATE takes its place in both.
"""
import json
import logging
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from urllib.parse import urlencode

from hass import console_words, editor, voice
from hass.clover.credential import CredentialError, load_token
from hass.clover.transport import _NoRedirect

SERVICE = "https://club.avoshack.com"
WORDS = re.compile(r"(?:who is|who's|whos) (?:coming|signed up)(?: (?:to|on|for) (?:the|our) (?:next )?hike)?")
SENT = "(who is coming to the hikes)"   # what stays here of an answer with names
FAILED = "I can't see who has signed up right now. Please ask me again in a few minutes."
LATE = "The list of who is coming waited too long before I could send it. Please ask me again."
NOBODY = "There's no hike coming up that people can sign up for on the website."
KEEP = timedelta(hours=12)   # a list older than that is no use at the trailhead either
HIKES, GROUPS = 3, 40   # the most in one answer; the service allows any number of groups, one message doesn't
TIMEOUT, MOST = 5, 256 * 1024   # seconds, bytes


def _ask(key, hike):
    """[(first name, group size)] of one hike. Raises when the service doesn't say it clearly."""
    request = urllib.request.Request(f"{SERVICE}/hass/who?{urlencode({'hike': hike})}", headers={
        "Authorization": key.authorization(), "Accept": "application/json", "User-Agent": "AvocadoShack-Hass/1"})   # Cloudflare can refuse Python's own name
    with urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect).open(request, timeout=TIMEOUT) as reply:
        body = reply.read(MOST + 1)
    if len(body) > MOST:
        raise ValueError("size")
    people = [(p["first"], p["party"]) for p in json.loads(body)["people"]]
    if not all(isinstance(first, str) and type(party) is int and party > 0 for first, party in people):
        raise ValueError("people")
    # A stranger typed the name. The service sends letters only; that is not taken on trust.
    return [("".join(c for c in first if c.isalpha() or c in "'’-")[:40] or "Guest", party) for first, party in people]


def _coming(state, now):
    """The hikes people can sign up for, the next one first. One that began today still counts: he may ask at the trailhead."""
    events = json.loads((editor._load(str(state))[2] / "hass" / "content" / "community.json").read_text("utf-8"))["events"]
    found = [(datetime.fromisoformat(e["startsAt"]), e) for e in events if e.get("status") == "scheduled" and e.get("rsvpEnabled")]
    return [e for start, e in sorted(found, key=lambda pair: pair[0]) if start > now - timedelta(hours=12)]


def _words(event, people, now, room):
    head = f"{voice.quote(event['title'])}, {voice.natural_iso(event['startsAt'], now)}: "
    if not people:
        return head + "nobody has signed up yet."
    seats, limit = sum(party for _, party in people), event.get("capacity")
    lines = [head + f"{seats} {'person' if seats == 1 else 'people'}" + (f", with room for {limit}." if limit else ".")]
    lines += [voice.quote(first) + (f" and {party - 1} more" if party > 1 else "") for first, party in people[:room]]
    left = len(people) - room
    return "\n".join(lines + ([f"And {left} more sign-up{'s' * (left > 1)}."] if left > 0 else []))


def read(conv, msg):
    """(text, whether there are names in it) when `msg` asks this, else None. It asks the service, so it runs before Hass's write transaction."""
    word = " ".join((msg.text or "").replace("’", "'").split()).rstrip("?.! ").casefold()
    if (not WORDS.fullmatch(word) or msg.from_me or msg.kind != "new" or msg.attachments > 0 or not conv._is_owner(msg) or not console_words._his(conv, msg)
            or conv.db.execute("SELECT 1 FROM messages WHERE provider_id = ?", (msg.provider_id,)).fetchone()):
        return None
    try:
        from hass import conversation   # lazy: it imports this module
        block = json.loads(conversation._config_bytes(conv.sdir).decode("utf-8"))["settings"].get("club")
        if block is None:
            return None
        now, hikes = conv._now(), _coming(conv.sdir, conv._now())
        if not hikes:
            return NOBODY, False
        key, room, said, names = load_token(block["keyFile"]), GROUPS, [], False
        for event in hikes[:HIKES]:
            people = _ask(key, event["id"])
            said.append(_words(event, people, now, room))
            room, names = max(0, room - len(people)), names or bool(people)
        if len(hikes) > HIKES:
            said.append("There are more hikes after these.")
        return "\n\n".join(said), names
    except Exception as exc:  # noqa: BLE001 - the kind only: the text could hold an address or a name
        kind = exc.reason if isinstance(exc, CredentialError) else exc.code if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
        logging.getLogger("hass.club").error("who is coming: %s", kind)
        return FAILED, False


def take(conv, msg, found):
    """Queues what read() found. The caller has the transaction."""
    text, names = found
    row = conv._queue_reply(SENT if names else text, long_ok=True)
    if names:
        conv.db.execute("CREATE TABLE IF NOT EXISTS club_names(outbox_id INTEGER PRIMARY KEY)")
        # A number that is free again goes to the next reply, whatever it says: the marker leaves with its row.
        conv.db.execute("CREATE TRIGGER IF NOT EXISTS club_names_gone AFTER DELETE ON outbox BEGIN DELETE FROM club_names WHERE outbox_id=OLD.id; END")
        conv.db.execute("UPDATE outbox SET text=? WHERE id=?", (voice.plain(text), row))
        conv.db.execute("INSERT INTO club_names(outbox_id) VALUES(?)", (row,))
    conv._record(msg, "club-who")
    return "club-who"


def has_names(db, row_id):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='club_names'").fetchone()
                and db.execute("SELECT 1 FROM club_names WHERE outbox_id=?", (row_id,)).fetchone())


def _end(created_at):
    return datetime.fromisoformat(created_at) + KEEP


def send(db, adapter, row, words):
    """Hands an answer with names over. The relay keeps a copy until the Mac has it; that copy, and one more after a retry, ends when the answer does."""
    db.execute("PRAGMA secure_delete=ON")   # also for a row that is refused and deleted
    if getattr(adapter, "takes_end", False):
        adapter.send(row["chat"], words, [], end=(int(_end(row["created_at"]).timestamp()), LATE))
    else:
        adapter.send(row["chat"], words, [])


def expire(db, store, now):
    """The names that waited for KEEP go, here and in the relay. The worker calls this in every round, before anything that can fail."""
    store.expire(int(now.timestamp()))
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='club_names'").fetchone():
        return
    for row_id, created in db.execute("SELECT id, created_at FROM outbox JOIN club_names ON outbox_id=id WHERE sent_at IS NULL").fetchall():
        if _end(created) <= now:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("UPDATE outbox SET text=? WHERE id=?", (LATE, row_id))
            db.execute("DELETE FROM club_names WHERE outbox_id=?", (row_id,))


def went(db, row_id, at):
    """Whether this was an answer with names. Then it is marked as sent, at `at`, and the names go in the same write."""
    if not has_names(db, row_id):
        return False
    db.execute("PRAGMA secure_delete=ON")   # overwritten in the file, not only given free
    db.execute("UPDATE outbox SET sent_at=?, text=? WHERE id=?", (at, SENT, row_id))
    return True


def clean_copy(db):
    """Takes the names of an answer that still waits out of a copy of the conversation file."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='club_names'").fetchone():
        db.execute("PRAGMA secure_delete=ON")
        db.execute("UPDATE outbox SET text=? WHERE id IN (SELECT outbox_id FROM club_names)", (SENT,))
