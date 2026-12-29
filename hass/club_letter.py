"""AGE-10269: `mail the newsletter`. The newest letter on the website goes to the readers who said yes, through the club service. Built, off.

On with `"club": {"keyFile": "/path", "letters": true}` in Hass's settings; without it these are words like any others. Only for an owner, from his own address
in his own private chat. To put a letter on the website is one yes and can be undone. To mail it is another, `mail <code>`, and can't. His yes holds for exactly
the words that stood on the website then: when they change or are undone, the rest doesn't go out. The service sends once to each sign-up however often it is
asked (who leaves every list is forgotten, so somebody who then signs up again can get the letter again), so Hass repeats the same call until nobody waits (deploy/club-worker/README.md, "Sending an issue"). Hass gets counts, never an address.
"""
import json
import logging
import re
import secrets
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta

from hass import club, console_words, editor, voice
from hass.clover.credential import load_token
from hass.clover.transport import _NoRedirect
from hass.content_model import shop_today

ASK = re.compile(r"(?:mail|email|e-mail)(?: out)? (?:the |this |my )?(?:newsletter|letter)(?: out)?(?: to (?:the |my |our )?(?:readers|subscribers|list|everyone|everybody))?")
YES = re.compile(r"mail ([0-9]{6})")
STOP = re.compile(r"stop (?:mailing|the mailing)(?: the (?:newsletter|letter))?")
TIMEOUT = 25   # seconds; the service itself waits up to 20 for the mail service
SOON, LATER = timedelta(minutes=1), timedelta(hours=1)
DAYS = 14   # the service takes a letter until then
OPEN = "state IN ('asked', 'going')"   # at most one letter: shown with a code, or going out
TABLE = ("CREATE TABLE IF NOT EXISTS club_letter(date TEXT PRIMARY KEY, chat TEXT NOT NULL, body TEXT NOT NULL, code TEXT NOT NULL, until TEXT NOT NULL,"
         " state TEXT NOT NULL, next_at TEXT NOT NULL, sent INTEGER, told INTEGER NOT NULL DEFAULT 0, doubt TEXT)")
CODES = "CREATE TABLE IF NOT EXISTS club_letter_code(code TEXT PRIMARY KEY)"   # each one ever given: a late `mail <code>` must never meet other words
ONE = "CREATE UNIQUE INDEX IF NOT EXISTS club_letter_one ON club_letter(state) WHERE state='going'"   # one letter at a time; stop and tick count on it


def _block(conv):
    """The settings when this is on, else None. Read anew each time: the way to switch it off must not wait for a restart."""
    from hass import conversation   # lazy: it imports this module
    block = json.loads(conversation._config_bytes(conv.sdir).decode("utf-8"))["settings"].get("club")
    return block if isinstance(block, dict) and block.get("letters") is True else None


def _letter(conv):
    """(date, the call's body) of the newest letter on the website, or None."""
    letters = json.loads((editor._load(str(conv.sdir))[2] / "hass" / "content" / "store.json").read_text("utf-8")).get("newsletters") or []
    if not letters:
        return None
    day = date.fromisoformat(letters[0]["date"])
    return day, json.dumps({"list": "newsletter", "id": day.isoformat(), "subject": f"A letter from Michael, {_day(day)}",
                            "text": "\n\n".join(letters[0]["paragraphs"])}, ensure_ascii=False, sort_keys=True)


def _day(day):
    return f"{day:%B} {day.day}, {day.year}"


def _people(n):
    return "1 reader" if n == 1 else f"{n} readers"


def _had(n, doubt):
    """All that is known of who got it. The service counts who is on the list now and has it; how many got it in all, nobody knows: readers come and go."""
    if n is None:   # no answer yet to any call
        return "I never got a clear answer, so some readers may have it." if doubt else "Nothing has gone out yet."
    if doubt:
        return f"Our newsletter sign-up marks the letter as sent to {_people(n)}, but I didn't always get a clear answer, so some of them may not have it."
    return f"When I last asked, {_people(n)} on the list had it."


def _row(conv, where, *args):
    if not conv.db.execute("SELECT 1 FROM sqlite_master WHERE name='club_letter'").fetchone():
        return None
    return conv.db.execute(f"SELECT * FROM club_letter WHERE {where} ORDER BY date DESC", args).fetchone()


def take(conv, msg):
    """What became of `msg` when it is about mailing the letter, else None. The caller has the transaction."""
    word = " ".join((msg.text or "").split()).rstrip("?.! ").casefold()
    yes = YES.fullmatch(word)
    if (not (yes or ASK.fullmatch(word) or STOP.fullmatch(word)) or msg.from_me or msg.kind != "new" or msg.attachments > 0
            or not conv._is_owner(msg) or not console_words._his(conv, msg)):
        return None
    # A stop counts also while this is switched off: else the letter would go on with the switch.
    if _block(conv) is None and not (STOP.fullmatch(word) and _row(conv, OPEN)):
        return None
    conv._reply(_stop(conv) if STOP.fullmatch(word) else _approve(conv, msg, yes[1]) if yes else _offer(conv, msg), long_ok=True)
    conv._record(msg, "club-letter")
    return "club-letter"


def _busy(conv):
    going = _row(conv, "state='going'")
    return going and f"The letter of {_day(date.fromisoformat(going['date']))} isn't finished yet. {_had(going['sent'], going['doubt'])}"


def _went(row):
    return f"I'm done mailing the letter of {_day(date.fromisoformat(row['date']))}. {_had(row['sent'], row['doubt'])}"


def _offer(conv, msg):
    now, found = conv._now(), _letter(conv)
    if found is None:
        return "There's no newsletter from you on the website yet. Send it to me first, then I can mail it."
    day, body = found
    if not 0 <= (shop_today(now) - day).days <= DAYS:
        return f"The newest letter is from {_day(day)}. I only mail a letter within {DAYS} days."
    if busy := _busy(conv):
        return busy
    row = _row(conv, "date=?", day.isoformat())
    if row is not None and row["body"] != body and (row["sent"] is not None or row["doubt"]):   # the service keeps the first words it gets for a day
        return (f"I already tried to mail the letter of {_day(day)} with other words, and only one version of a letter can go out. {_had(row['sent'], row['doubt'])}"
                " New words need a new letter on another day.")
    if row is not None and row["state"] == "done" and row["sent"]:
        return _went(row)
    conv.db.execute(TABLE)
    conv.db.execute(ONE)
    conv.db.execute(CODES)
    for _ in range(50):   # a code is never used again
        if conv.db.execute("INSERT OR IGNORE INTO club_letter_code(code) VALUES(?)", (code := f"{secrets.randbelow(900000) + 100000}",)).rowcount:
            break
    else:
        return "I can't make a new code right now, so I can't mail a letter. Please tell Graham."
    # Only the letter he was shown last can be approved.
    conv.db.execute("UPDATE club_letter SET state='stopped' WHERE state='asked'")
    conv.db.execute("INSERT INTO club_letter(date, chat, body, code, until, state, next_at) VALUES(?,?,?,?,?,'asked',?) ON CONFLICT(date) DO UPDATE SET"
                    " chat=excluded.chat, body=excluded.body, code=excluded.code, until=excluded.until, state='asked', told=0",   # sent and doubt stay: other words come here only while there are none
                    (day.isoformat(), msg.chat, body, code, (now + timedelta(seconds=conv.settings["approvalTtlSeconds"])).isoformat(), now.isoformat()))
    mail = json.loads(body)   # he reads all of it: his yes is for these words
    return (f"This mails the letter of {_day(day)} to everyone who signed up for the newsletter:\n\n{mail['subject']}\n\n{mail['text']}\n\n"
            f"A mail can't be taken back. To send it, reply {voice.quote('mail ' + code)}.")


def _approve(conv, msg, code):
    # No answer here may say that nothing was mailed: a part can have gone before he stopped it.
    if busy := _busy(conv):   # this letter, or another that was approved after this one was offered
        return busy
    row, now = _row(conv, "code=? AND chat=?", code, msg.chat), conv._now()
    if row is not None and row["state"] == "done" and row["sent"]:
        return _went(row)
    if row is None or row["state"] != "asked" or datetime.fromisoformat(row["until"]) < now:
        return "That code isn't open any more, so I didn't start. Say “mail the newsletter” to see the letter again."
    if conv._paused():
        return "Changes are paused, so I didn't start. Say “resume changes” first."
    if (_letter(conv) or (None, None))[1] != row["body"]:
        return "The letter on the website has changed since then, so I didn't start. Say “mail the newsletter” to see the new one."
    conv.db.execute("UPDATE club_letter SET state='going', next_at=? WHERE date=? AND state='asked'", (now.isoformat(), row["date"]))
    return "The letter is going out now. I'll tell you when everybody has it. “Stop mailing” holds back what hasn't gone."


def _stop(conv):
    row = _row(conv, OPEN)
    if row is None:
        return "No letter is going out right now."
    conv.db.execute("UPDATE club_letter SET state='stopped' WHERE date=?", (row["date"],))
    if row["state"] == "asked":
        return f"Stopped. The code for the letter of {_day(date.fromisoformat(row['date']))} doesn't work any more. {_had(row['sent'], row['doubt'])}"
    return f"Stopped. {_had(row['sent'], row['doubt'])} What went out can't be taken back."


def _call(key, body):
    """The service's counts. Raises when it doesn't give them clearly."""
    request = urllib.request.Request(f"{club.SERVICE}/hass/issue", data=body.encode("utf-8"), method="POST", headers={
        "Authorization": key.authorization(), "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "AvocadoShack-Hass/1"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect).open(request, timeout=TIMEOUT) as reply:
        said = json.loads(reply.read(4096))
    counts = tuple(said[k] for k in ("sent", "waiting", "unsure"))
    if not all(type(n) is int and n >= 0 for n in counts):
        raise ValueError("counts")
    return counts


def _changed(conv, row):
    return (_letter(conv) or (None, None))[1] != row["body"]


def _ended(row):
    return f"The letter on the website has changed, so I stopped mailing the one before. {_had(row['sent'], row['doubt'])}"


def changed(conv):
    """After each change that was applied, in its transaction. Else a change and its undo would leave the mailing, or the code for it, as if nothing had been."""
    row = _row(conv, OPEN)
    if row is None:
        return
    try:
        if not _changed(conv, row):
            return
        words = _ended(row)
    except Exception:  # noqa: BLE001 - his change comes first, and a letter that can't be checked is not mailed
        words = f"I couldn't check the letter on the website after that change, so I stopped mailing it. {_had(row['sent'], row['doubt'])}"
    conv.db.execute("UPDATE club_letter SET state='stopped' WHERE date=?", (row["date"],))
    if row["state"] == "going":   # an open code just ends; whoever uses it is told
        with conv._answer_to(row["chat"]):
            conv._reply(words, long_ok=True)


def tick(conv):
    """One call for a letter that is going out. The worker does this in every round, outside a transaction; most rounds find nothing to do."""
    now, row = conv._now(), _row(conv, "state='going'")
    if row is None or datetime.fromisoformat(row["next_at"]) > now or conv._paused():
        return
    day, sent, state, words, told = date.fromisoformat(row["date"]), row["sent"], "going", None, row["told"]
    doubt = row["doubt"]   # since when there is no clear answer. The service counts such a batch as sent after 24 hours, also when nobody got it
    try:
        if (block := _block(conv)) is None:
            return
        if _changed(conv, row):
            state, words = "stopped", _ended(row)
        elif (shop_today(now) - day).days > DAYS:
            state, words = "stopped", f"The {DAYS} days for mailing the letter of {_day(day)} are over, so I stopped. {_had(sent, doubt)} Others may not have it."
        else:
            key = load_token(block["keyFile"])
            doubt = doubt or now.isoformat()   # written before the call: Hass can end during it
            with conv._tx():
                conv.db.execute("UPDATE club_letter SET doubt=? WHERE date=?", (doubt, row["date"]))
            sent, waiting, unsure = _call(key, row["body"])
            if not unsure and now - datetime.fromisoformat(doubt) < timedelta(hours=22):
                doubt = None   # a clear answer in time, not the passing of time
            if not waiting and not unsure:
                state, words = "done", ("Nobody is on the newsletter list right now." if not sent else
                                          f"I'm done mailing the letter of {_day(day)}. {_had(sent, doubt)}" if doubt else
                                          f"Everybody on the newsletter list has the letter of {_day(day)} now: {_people(sent)}.")
            elif not sent and not unsure and not told:
                told, words = 1, "Our newsletter sign-up marks the letter as sent to nobody so far. I'll keep trying every hour."
            pause = SOON if sent > (row["sent"] or 0) else LATER   # no step forward: the day's mails are used up, or no clear answer came
    except Exception as exc:  # noqa: BLE001 - the kind only, never what the service wrote
        code = exc.code if isinstance(exc, urllib.error.HTTPError) else None
        logging.getLogger("hass.club").error("mailing the letter: %s", code or type(exc).__name__)
        pause = LATER
        if code in (400, 409, 413):   # it will never take this one, and this call sent nothing
            state, doubt = "stopped", row["doubt"]
            words = f"Our newsletter sign-up refused the letter, so I stopped. {_had(sent, doubt) + ' ' if sent is not None or doubt else ''}Please tell Graham."
        elif not told:
            told, words = 1, ("I get no clear answer from our newsletter sign-up, so I can't tell whether the letter is going out." if doubt else
                              "Something on my side keeps the letter from going out right now.") + " I'll keep trying every hour."
    if state == "going":
        now += pause
    with conv._tx(), conv._answer_to(row["chat"]):
        # The counts are facts about these words, also when he stopped them meanwhile. The rest holds only while they still go out;
        # if they don't, he hears how this call ended, for no other answer will say it.
        conv.db.execute("UPDATE club_letter SET sent=?, doubt=? WHERE date=? AND body=?", (sent, doubt, row["date"], row["body"]))
        if conv.db.execute("UPDATE club_letter SET state=?, next_at=?, told=? WHERE date=? AND body=? AND state='going'", (state, now.isoformat(), told, row["date"], row["body"])).rowcount:
            if words: conv._reply(words, long_ok=True)
        else:
            conv._reply("One batch was already on its way when you stopped the letter. " + (words if state != "going" else _had(sent, doubt)), long_ok=True)
