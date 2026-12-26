"""Bounded till jobs in the conversation transaction; journal intents are never resent.

The outbox row and job completion commit together. This is outbox idempotence,
not a guarantee about a transport dying after delivery but before its receipt.
"""
import fcntl
from types import SimpleNamespace

from hass import memory

SCHEMA = """CREATE TABLE IF NOT EXISTS till_jobs(
 provider_id TEXT PRIMARY KEY, identity TEXT NOT NULL, code TEXT NOT NULL,
 sender TEXT NOT NULL, chat TEXT NOT NULL, received_at TEXT NOT NULL,
 shelf INTEGER NOT NULL, allowed INTEGER NOT NULL, done INTEGER NOT NULL DEFAULT 0,
 UNIQUE(identity, code))"""
# One row per till change the till took, in the order they were carried out (a code is made when a change is offered, not when it is done).
# after: the newest website approval at that moment. site: the website change that went with it. open: that part has no answer yet.
DONE = """CREATE TABLE IF NOT EXISTS till_done(
 n INTEGER PRIMARY KEY, identity TEXT NOT NULL, code TEXT NOT NULL, provider_id TEXT NOT NULL,
 sender TEXT NOT NULL, chat TEXT NOT NULL, after INTEGER NOT NULL, site TEXT, open INTEGER NOT NULL,
 UNIQUE(identity, code))"""
THIS = "(identity, code) IN (SELECT identity, code FROM till_jobs WHERE provider_id=?)"
MAX_JOBS = 256
HELD = "I couldn't finish your approved till change. I won't send it again; please check that item on the till."
PENDING = "That till change already has an approval being processed. I won't send it twice."
SAVED = "Your approved till change was saved and read back. I won't send it again."
FAILED = "Your approved till change did not finish. Please check that item on the till before asking for a new change."
SITE_OPEN = "Your last till change was saved, but I was interrupted before I could confirm the website part. Please check that item on the website."
PRACTICED = "That was a practice change, already recorded. Nothing was sent to the till."


def save(c, msg, job, allowed):
    """Called inside the very transaction that records the inbound provider id."""
    if job is None:
        return
    code, shelf = job if isinstance(job, tuple) else (job, False)
    if any(len(v) > cap for v, cap in ((msg.provider_id, 512), (msg.chat, 512), (c._asker, 320), (msg.received_at, 64))):
        raise ValueError("till approval identity too long")
    c.db.execute(SCHEMA)
    c.db.execute("DELETE FROM till_jobs WHERE done=1 AND provider_id IN (SELECT provider_id FROM till_jobs WHERE done=1 ORDER BY rowid LIMIT ?)",
                 (max(0, c.db.execute("SELECT count(*) FROM till_jobs").fetchone()[0] - MAX_JOBS + 1),))
    if c.db.execute("SELECT count(*) FROM till_jobs").fetchone()[0] >= MAX_JOBS:
        raise RuntimeError("till approval queue full; message not acknowledged")
    identity = c.till.engine.journal.identity
    # Completed jobs no longer own the code: a fresh message must get its own
    # outcome. Journal reconciliation still forbids replaying an intent.
    c.db.execute("DELETE FROM till_jobs WHERE identity=? AND code=? AND done=1", (identity, code))
    inserted = c.db.execute("INSERT OR IGNORE INTO till_jobs(provider_id,identity,code,sender,chat,received_at,shelf,allowed) VALUES(?,?,?,?,?,?,?,?)",
                            (msg.provider_id, identity, code, c._asker, msg.chat, msg.received_at, int(shelf), int(allowed)))
    if not inserted.rowcount:
        # Another approval is already pending. Do not turn this message into
        # a second write, but do not silently acknowledge it either.
        c._reply(PENDING, long_ok=True)


def finish(c, msg, saved=False, site=False):
    """Same transaction as the outcome outbox row. ``saved``: the till took it (a held yes gets no place in the order).
    ``site``: a website word still has to follow; until site_closed() it is owed an answer."""
    c.db.execute("UPDATE till_jobs SET done=1 WHERE provider_id=?", (msg.provider_id,))
    if not saved: return
    c.db.execute(DONE)
    c.db.execute("INSERT OR IGNORE INTO till_done(identity, code, provider_id, sender, chat, after, open) SELECT identity, code, provider_id, sender, chat,"
                 " (SELECT COALESCE(MAX(id), 0) FROM approvals), ? FROM till_jobs WHERE provider_id=?", (int(site), msg.provider_id))
    c.db.execute("DELETE FROM till_done WHERE open=0 AND n <= (SELECT MAX(n) FROM till_done) - ?", (MAX_JOBS,))


def site_bound(c, msg, change_id):
    """In the transaction that approves it: this website change belongs to that till change."""
    c.db.execute(f"UPDATE till_done SET site=? WHERE {THIS}", (change_id, msg.provider_id))


def site_closed(c, msg):
    """In the transaction with the answer about the website part, whatever it is."""
    c.db.execute(f"UPDATE till_done SET open=0 WHERE {THIS}", (msg.provider_id,))


def _has(c, table):
    return c.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


def standing(c, sender, chat):
    """(this owner's till changes that were not put back, the newest first: [(after, code, what, can it be put back?, its website change)],
    the website changes that a till undo covers: it can still put them back, or it did). Any other website change is undone by itself."""
    engine, back, out, covered = getattr(c.till, "engine", None), {}, [], set()
    if engine is None or not _has(c, "till_done"):
        return out, covered
    for row in c.db.execute("SELECT code, after, site FROM till_done WHERE identity=? AND sender=? AND chat=? ORDER BY n DESC", (engine.journal.identity, sender, chat)).fetchall():
        if (got := c.till.saved(row["code"], sender, chat)) is None:
            continue
        change, undo_of, what, can = got
        if undo_of:
            back[undo_of] = row["site"]
        elif change in back:              # taken out: the same change made once more after its undo stands again
            undone = back.pop(change)
            if c.db.execute("SELECT 1 FROM drafts WHERE change_id=? AND state IN ('applied', 'verified')", (undone,)).fetchone():
                covered |= {row["site"], undone}
        else:
            out.append((row["after"], row["code"], what, can, row["site"]))
            if can: covered.add(row["site"])
    return out, covered


def _interrupted(c):
    """A stop between the till's answer and the website's: say so once. The till is not asked, and the website is not tried again."""
    for row in c.db.execute("SELECT * FROM till_done WHERE open=1 ORDER BY n").fetchall() if _has(c, "till_done") else ():
        old = c._to, c._asker, c._answering, c.outbox.msg_id
        c._to, c._asker, c._answering, c.outbox.msg_id = row["chat"], row["sender"], None, row["provider_id"]
        try:
            with c._tx():
                c._reply(SITE_OPEN, long_ok=True)
                c.db.execute("UPDATE till_done SET open=0 WHERE n=?", (row["n"],))
        finally:
            c._to, c._asker, c._answering, c.outbox.msg_id = old


def recover(c):
    """On desk attachment/start and after every message, including duplicates.

    A process lock spans journal reconciliation, execution and outcome enqueue;
    no conversation write lock is held while Clover is called.
    """
    if not c.db.execute("SELECT 1 FROM sqlite_master WHERE name='till_jobs'").fetchone():
        return
    with open(memory.private_db(c.sdir, "till-approvals.lock"), "r+b") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        _interrupted(c)
        for row in c.db.execute("SELECT * FROM till_jobs WHERE done=0 ORDER BY rowid").fetchall():
            msg = SimpleNamespace(**{k: row[k] for k in ("provider_id", "sender", "chat", "received_at")},
                                  text="", from_me=False, kind="new", attachments=0)
            old = c._to, c._asker, c._answering, c.outbox.msg_id
            c._to, c._asker, c._answering, c.outbox.msg_id = msg.chat, msg.sender, msg.received_at, msg.provider_id
            try:
                engine = getattr(c.till, "engine", None)
                text, site, saved = HELD, False, False
                if engine is not None and engine.journal.identity == row["identity"] and c._is_owner(msg):
                    status, site = engine.reconcile(row["code"], sender=msg.sender, chat=msg.chat)
                    if status == "draft" and row["allowed"] and not c._paused():
                        c._till_apply(msg, (row["code"], bool(row["shelf"])), True)
                        continue
                    saved = c.till.saved(row["code"], msg.sender, msg.chat) is not None
                    text = {"applied": SAVED, "failed": FAILED, "dropped": FAILED, "dry-run": PRACTICED}.get(status, HELD)
                with c._tx():
                    c._reply(text, long_ok=True)
                    if site: c._reply("Please check the website too; I haven't tried that part again.")
                    finish(c, msg, saved)
            finally:
                c._to, c._asker, c._answering, c.outbox.msg_id = old
