"""Read only local owner records for deal ideas. Never open a key or call a till endpoint."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import stat

from hass import margins, memory
from hass.content_model import SHOP_TZ, iso_day, shop_today
from hass.skills import item_intake


@dataclass(frozen=True)
class Cost:
    pack: str
    count: str
    unit: str
    day: date
    source: str

    @property
    def each(self):
        return Decimal(self.pack) / Decimal(self.count)


@dataclass
class Facts:
    cost: Cost | None = None
    received: date | None = None
    expires: date | None = None
    best_by: bool = False
    sales: tuple | None = None  # comparison and recent counts in two complete local weeks
    unavailable: bool = False


def _table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def _intake(folder):
    """Replay applied intake only. An undo cancels its draft and pending answers never count."""
    path = Path(folder) / item_intake.STORE
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("private intake")
        saved = {}
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            if row["schema"] != 1 or row["kind"] != "item.intake":
                raise ValueError("intake")
            if row["status"] == "undone":
                saved.pop(row["draft"], None)
            elif row["status"] == "saved":
                saved[row["draft"]] = row
            else:
                raise ValueError("intake")
    return {row["product"]: row for row in saved.values() if row.get("product")}


def _cost(pack, count, unit, stamp, source, now):
    try:
        when = datetime.fromisoformat(stamp)
        if not when.tzinfo or when > now or unit not in ("each", "lb", "bag", "bundle"):
            return None
        inputs = margins.compute(pack, count, "0", "0")["inputs"]
        return Cost(inputs["pack_cost"], inputs["units"], unit, shop_today(when), source)
    except (TypeError, ValueError, ArithmeticError, margins.InputError):
        return None


def read(conv, now):
    """Private latest intake, dated owner cost notes and explicit fresh-date corrections."""
    out = defaultdict(Facts)
    applied = {}

    def current(pid, stamp):
        when = datetime.fromisoformat(stamp)
        if not when.tzinfo or when > now:
            raise ValueError("private note time")
        return pid not in applied or when >= applied[pid]

    try:
        for pid, row in _intake(conv.sdir).items():
            values = row["answers"]
            current(pid, row["applied_at"])
            applied[pid] = datetime.fromisoformat(row["applied_at"])
            unit = {"item": "each", "pound": "lb", "bag": "bag", "bundle": "bundle"}.get(values.get("sold_by"))
            if not values.get("sold_by") and values.get("qty_unit") == "each":
                unit = "each"
            out[pid] = Facts(_cost(values.get("cost"), "1", unit, row["applied_at"], "intake", now),
                             iso_day(values.get("received")), iso_day(values.get("best_by")), True)
        db = conv.db
        if _table(db, "memory"):
            for key, value, stamp in db.execute(f"SELECT key,value,created_at FROM memory WHERE {memory.ACTIVE} "
                                                "AND substr(key,1,5)='cost.'"):
                pack, _, count = value.partition(" for ")
                if current(key[5:], stamp):
                    out[key[5:]].cost = _cost(pack, count, "each", stamp, "owner", now)
        if _table(db, "deal_notes"):
            for pid, kind, value, stamp in db.execute("SELECT subject,kind,value,noted_at FROM deal_notes"):
                if not current(pid, stamp):
                    continue
                if kind == "cost" and pid.startswith("name:"):
                    if value is None:
                        continue
                    pack, _, count = (value or "").partition(" for ")
                    out[pid].cost = _cost(pack, count, "each", stamp, "owner", now)
                    continue
                best_by = kind == "expires" and (value or "").startswith("best by ")
                if best_by:
                    value = value.removeprefix("best by ")
                if kind not in ("expires", "received") or (value is not None and not iso_day(value)):
                    raise ValueError("date")
                if value is None and pid not in out:
                    continue
                setattr(out[pid], kind, iso_day(value))
                if kind == "expires":
                    out[pid].best_by = best_by
        return out
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError):
        return None


def weeks(now):
    today = shop_today(now)
    return tuple(datetime.combine(today - timedelta(days=n), time.min, SHOP_TZ) for n in (14, 7, 0))


_SALES_FIELDS = frozenset({"source", "event", "version", "at", "status", "currency", "kind", "order", "item",
                           "unit", "units", "merchandise_cents", "discount_cents", "refund_cents", "original"})


def _valid_sales_event(record, source):
    """Validate the Clover store's projected event before it can support a suggestion."""
    if not isinstance(record, dict) or set(record) - _SALES_FIELDS:
        return False
    at, version = record.get("at"), record.get("version")
    if (record.get("source") != source or record.get("currency") != "USD"
            or record.get("status") not in ("final", "void", "test", "open")
            or type(version) is not int or version < 0 or not isinstance(at, datetime) or at.utcoffset() is None):
        return False
    for key in ("event", "item", "order", "unit", "original"):
        value = record.get(key)
        if key == "event" or value is not None:
            if not isinstance(value, str) or not 0 < len(value) <= 200:
                return False
    for key in ("merchandise_cents", "discount_cents", "refund_cents"):
        amount = record.get(key)
        if amount is not None and (type(amount) is not int or amount < 0):
            return False
    units = record.get("units")
    if units is not None and (type(units) not in (int, Decimal) or not Decimal(units).is_finite()
                              or units < 0 or record.get("unit") is None):
        return False
    if record.get("kind") == "completed-sale":
        return record.get("order") is not None and record.get("refund_cents") is None and record.get("original") is None
    return record.get("kind") == "merchandise-refund" and all(
        record.get(key) is None for key in ("order", "merchandise_cents", "discount_cents"))


def activity(stored, items, links, now):
    """Compare observed itemized sales only. No stock delta, inferred link, free amount or partial week."""
    from hass.clover import sales
    start, split, end = weeks(now)
    if (not stored or not stored.span[0] <= start < end <= stored.span[1] <= stored.as_of
            or not timedelta() <= now - stored.as_of <= timedelta(hours=2)):
        return {}
    counts, active, unproven, seen = defaultdict(lambda: [0, 0]), set(), set(), set()
    for event in stored.records:
        # The store has one row per event. A duplicate or malformed row invalidates its sales evidence.
        if not _valid_sales_event(event, sales.SOURCE) or event["event"] in seen:
            return {}
        seen.add(event["event"])
        if event["status"] != "final" or not start <= event["at"] < end:
            continue
        item = event.get("item")
        if item is None:  # a manual amount could be this very item
            return {}
        units, gross, discount = (event.get(key) for key in ("units", "merchandise_cents", "discount_cents"))
        if (event["kind"] != "completed-sale" or event.get("unit") != "each" or not units
                or gross is None or discount is None or gross <= discount):
            unproven.add(item)
            continue
        interval = int(event["at"] >= split)
        active.add(interval)
        counts[item][interval] += units
    if len(active) != 2:
        return {}
    ids = {item.id for item in items if item.available and not item.hidden and item.price_type == "FIXED"}
    claimed = Counter(row.get("cloverId") for row in links.values())
    result = {}
    for pid, link in links.items():
        ident = link.get("cloverId")
        if ident in ids and ident not in unproven and claimed[ident] == 1 and ident in counts:
            result[pid] = tuple(counts[ident])
    return result


def slower(counts):
    return counts is not None and counts[0] >= 3 and counts[1] * 2 <= counts[0]


def add_activity(conv, facts, now):
    """A configured till supplies its identity and local files only. Missing or stale data stays unknown."""
    from hass.clover import cache, reads, reports, sales_store
    try:
        till = conv.till
        if not till:
            return
        state, identity = till.state, till.identity
        snap, reachable = cache.read(state, identity)
        if not snap:
            return
        links = reports.read_links(state)
        blocked = {i.id for i in snap.items if i.hidden or not i.available}
        for pid, fact in facts.items():
            if links.get(pid, {}).get("cloverId") in blocked:
                fact.unavailable = True
        if not reachable or reads.freshness(snap, now)[0] != "fresh":
            return
        start, _, end = weeks(now)
        stored = sales_store.load(state, identity, start, end)
        for pid, counts in activity(stored, snap.items, links, now).items():
            if pid in facts or slower(counts):
                facts.setdefault(pid, Facts()).sales = counts
    except (cache.CacheUnsafe, sales_store.StoreRefused, sqlite3.Error, OSError, ValueError, ArithmeticError,
            KeyError, TypeError, AttributeError):
        return
