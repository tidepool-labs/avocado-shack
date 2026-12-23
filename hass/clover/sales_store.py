"""AGE-7674: the PRIVATE store of the shop's sales events: `<state>/clover/sales/sales.sqlite3` (folders 0700, file 0600). Built, off: it is
written only by `cli.py sales sync`, which needs a key of its own (`salesTokenFile`) that does not exist yet, and no page or chat reads it.

It keeps exactly the records of hass/clover/sales.py: no customer, card, employee, tax or tip, and no Clover answer. The nightly backup leaves
the folder out: everything in it can be read again from Clover.

How it stays complete. Every read asks for the orders CHANGED in a range of time, never for those sold in it. A refund today changes an order
of September, so it is in today's range; and an order that changes while an older range is being read moves to a range that is still to come.
So once [from, to) has been read, every sale and refund that happened in it is here. An order is replaced as a whole, never by an older
version. The range and its records are saved in one transaction, and only if nobody else moved the range meanwhile.
Still to be checked with the real key, before any figure is shown: that a refund does change the order's own time.
"""
import json
import sqlite3
from collections import namedtuple
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

from hass.clover import cache, sales

DIRNAME, FILENAME = "sales", "sales.sqlite3"
SCHEMA_VERSION = "clover-sales-1"
STEP_MS = 7 * sales.DAY_MS
STEPS_BACK = 8            # older weeks in one run: the first load comes in pieces, the newest first
OVERLAP_MS = 10 * 60_000  # read again each time: an order can show up a moment after its own time, and two clocks differ
SCHEMA = """
CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS events(event TEXT PRIMARY KEY, ord TEXT NOT NULL, at INTEGER NOT NULL, record TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS by_order ON events(ord);
CREATE INDEX IF NOT EXISTS by_time ON events(at);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
Stored = namedtuple("Stored", "records span as_of")   # span: (start, end) the store proves complete; as_of: its last good read


class StoreRefused(Exception):
    """One fixed word: `identity` (another till's store), `busy` (another run moved the range), `since` (no start was ever given)."""


def path_for(state):
    return cache.path_for(state).parent / DIRNAME / FILENAME


def _ms(moment):
    return int(moment.timestamp()) * 1000 + moment.microsecond // 1000


def _when(ms):
    return datetime.fromtimestamp(ms // 1000, timezone.utc)


def _identity(identity):
    return {"environment": identity[0], "merchantId": identity[1], "schema": SCHEMA_VERSION}


def _meta(db, identity):
    """The meta rows of this till's store ({} when it is new)."""
    meta = dict(db.execute("SELECT key, value FROM meta"))
    if meta and {k: meta.get(k) for k in _identity(identity)} != _identity(identity):
        raise StoreRefused("identity")
    return meta


def _range(meta):
    return (int(meta["from"]), int(meta["to"])) if "from" in meta else None


def _proven(span):
    """The part of a range that is proven: a register's clock can differ from Clover's, so its first minutes are not. The one answer of sync and load."""
    return _when(min(span[0] + OVERLAP_MS, span[1])), _when(span[1])


@contextmanager
def _change(db):
    """One transaction that nobody else can write into: everything in it is saved, or nothing."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def _put(db, **values):
    db.executemany("INSERT OR REPLACE INTO meta VALUES(?,?)", [(k, str(v)) for k, v in values.items()])


def _aim(db, identity, since):
    """The range as it stands and the first day wanted. That day only ever moves back: a run that asks for less never ends somebody's older load."""
    with _change(db):
        meta = _meta(db, identity)
        asked = [int(meta["since"])] if "since" in meta else []
        asked += [_ms(since)] if since else []
        if not asked:
            raise StoreRefused("since")
        _put(db, **_identity(identity), since=min(asked))
        return _range(meta), min(asked)


def _open(state):
    path = path_for(state)
    cache._private_dir(path.parent.parent, create=True)
    cache._private_dir(path.parent, create=True)
    cache._private_file(path, create=True)
    db = sqlite3.connect(path, isolation_level=None, timeout=10)
    db.executescript(SCHEMA)
    return db


def _row(record):
    return json.dumps({**record, "at": _ms(record["at"]), **({"units": str(record["units"])} if record.get("units") is not None else {})})


def _record(text):
    record = json.loads(text)
    record["at"] = datetime.fromtimestamp(record["at"] // 1000, timezone.utc).replace(microsecond=record["at"] % 1000 * 1000)
    if record.get("units") is not None:
        record["units"] = Decimal(record["units"])
    return record


def _save(db, identity, orders, before, after):
    """The orders of one read and the range they complete, together or not at all. Returns that range and the first day wanted by now."""
    parsed = [(raw["id"], raw["modifiedTime"], own) for raw, own in ((raw, sales.records([raw])) for raw in orders)]   # Unreadable: nothing is saved
    with _change(db):
        meta = _meta(db, identity)
        if _range(meta) != before:
            raise StoreRefused("busy")
        for oid, version, own in parsed:
            kept = db.execute("SELECT version FROM orders WHERE id=?", (oid,)).fetchone()
            if kept and kept[0] > version:
                continue
            db.execute("INSERT OR REPLACE INTO orders VALUES(?,?)", (oid, version))
            db.execute("DELETE FROM events WHERE ord=?", (oid,))
            db.executemany("INSERT INTO events VALUES(?,?,?,?)", [(r["event"], oid, _ms(r["at"]), _row(r)) for r in own])
        _put(db, **{"from": after[0], "to": after[1]})
    return after, int(meta["since"])


def sync(state, identity, client, clock, since=None, steps=STEPS_BACK):
    """Read what changed since the last run, then up to `steps` older weeks back to the earliest `since` ever given. Returns ((from, to), done):
    what is proven, as load() says it, and whether that reaches back to that day. Each week is saved by itself, so a failure keeps what was read."""
    with closing(_open(state)) as db:
        now = _ms(clock())
        span, since = _aim(db, identity, since)
        while span is None or span[1] < now:   # forward first: whatever changes from here on is in a later run's range
            low = max(since - OVERLAP_MS, now - STEP_MS) if span is None else span[1] - OVERLAP_MS
            high = min(low + STEP_MS, now)
            span, since = _save(db, identity, client.orders(low, high, by="modifiedTime"), span, (low if span is None else span[0], high))
        for _ in range(steps):
            if span[0] <= since - OVERLAP_MS:   # so that the first day itself is proven
                break
            low = max(since - OVERLAP_MS, span[0] - STEP_MS)
            span, since = _save(db, identity, client.orders(low, span[0], by="modifiedTime"), span, (low, span[1]))
        return _proven(span), span[0] <= since - OVERLAP_MS


def load(state, identity, start=None, end=None):
    """The Stored events in [start, end) (all without them), or None when nothing was ever read. Read only; raises cache.CacheUnsafe or
    StoreRefused, never answers with another till's sales."""
    path = path_for(state)
    if not Path(path).exists():
        return None
    for folder in (path.parent.parent, path.parent):
        cache._private_dir(folder, create=False)
    cache._private_file(path, create=False)
    with closing(sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=5, isolation_level=None)) as db:
        db.execute("BEGIN")   # the range and the events of one moment
        span = _range(_meta(db, identity))
        if span is None:
            return None
        low, high = (_ms(start) if start else 0), (_ms(end) if end else 1 << 62)
        rows = db.execute("SELECT record FROM events WHERE at>=? AND at<? ORDER BY at, event", (low, high)).fetchall()
    return Stored([_record(r[0]) for r in rows], _proven(span), _when(span[1]))
