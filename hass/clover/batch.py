"""One yes for a list of till changes (docs/hass/CLOVER-AUTO.md). Built so far: kind A, a barcode or a SKU where the till has none;
kind C, hide items (showing one stays its own yes); kind N, a new name (`rename X to Y on the till` is a list of one).

A batch is ONE row in the write journal (`changes`, kind "batch") and one row per change in `batch_rows`, so every existing gate holds
as it is: owner and private chat, the attended session, STOP and FENCE before every write, pause, one admission per yes bound to the
sha256 of the whole list, backup. The code is made from the full list, so a changed row is another code. Allowed fields are fixed here
per kind and again in client.check_write; a price can't be in a kind A list.

Each row, under that one yes: read the item live; skip it when it changed since the page was made; write one field once; read it back.
Clover has no conditional write, so the item is read once more inside the send, after the wait and the connection setup: what is left open
is one round trip. A sale does not move an item's modifiedTime, an edit does: when any other item was edited meanwhile, the list stops.
The first row that does not read back right, or can't be read, stops the list. Nothing is ever sent twice: a row goes
waiting -> sent -> done | wrong, and a row left at `sent` (a crash, STOP) is unclear until a person has looked.
`undo` makes the reverse list from the rows that are done; a value somebody changed since stays and is named.
"""
import hashlib
import html
import json
from dataclasses import replace

from hass import voice
from hass.clover import admission, drafts as d, sku as skumod
from hass.clover.client import CloverNotFound, SessionEnded
from hass.clover.mapper import CATEGORIES, barcode, clean_name, norm_name, parse_item, parse_items, resolve_exact

KIND = "batch"
MAX_ROWS = 25
FIELDS = {"A": ("code", "sku"), "C": ("hidden",), "N": ("name",)}
LABELS = {"A": "barcode or SKU change", "C": "hide change", "N": "name change"}
WORDS = {"code": "barcode", "sku": "SKU", "hidden": "at the register", "name": "name"}
ASKED = {"code": {"id", "name", "code", "reads", "photo"}, "sku": {"id", "name", "sku", "category"},
         "hidden": {"id", "name", "hidden"}, "name": {"id", "name", "to"}}
SKIPPED = {"gone": "it is not on the till any more", "changed": "it changed on the till after this list was made",
           "taken": "another till item has that number or name now"}
STOPPED = {"ended": "The till session ended or was stopped", "wrong": "One item did not read back as approved",
           "unclear": "I couldn't read one item back", "unread": "I couldn't read the till", "twice": "Two till items now have the same barcode, SKU or name",
           "edited": "Somebody changed an item in Clover while I was working"}


class Moved(SessionEnded):
    """This row must not be sent: SKIPPED's word for it, or "unread". Raised only before any byte of its write."""


def _same(a, b):
    """One number for both: a till may keep a UPC with or without the leading zero of its EAN-13 form. Letters ignore case."""
    return bool(a) and bool(b) and a.casefold().lstrip("0") == b.casefold().lstrip("0")


def _holds(items, item_id, value):
    return any(i.id != item_id and (_same(i.sku, value) or _same(i.code, value)) for i in items)


def _named(items, item_id, name):
    return any(i.id != item_id and norm_name(i.name) == norm_name(name) for i in items)


def shown(field, value):
    """A value as a person reads it."""
    return ("hidden" if value else "showing") if field == "hidden" else value


class CachedTill:
    """The till as last read, for a rehearsal: the two reads a list makes, from the cache. It can't write (dryrun.DryRunWriteClient records)."""

    def __init__(self, items):
        self._raw = {i.id: {"id": i.id, "name": i.name, "sku": i.sku, "code": i.code, "price": i.price_cents, "priceType": i.price_type,
                            "hidden": i.hidden, "modifiedTime": i.modified_time} for i in items}

    def list_items(self):
        return list(self._raw.values())

    def get_item(self, item_id):
        if item_id not in self._raw:
            raise CloverNotFound("not in the cache", 404)
        return self._raw[item_id]


def _entry(kind, rows, undo_of=None, left=()):
    many = "" if len(rows) == 1 else "s"
    out = {"kind": KIND, "batch": kind, "item_id": None, "label": f"{len(rows)} {LABELS[kind]}{many}", "before": {}, "after": {},
           "base": {}, "site_ops": [], "undo_of": undo_of, "rows": rows, "left": list(left),
           "requests": [{"method": "POST", "path": f"/items/{r['id']}", "json": {r["field"]: r["after"]}} for r in rows]}
    return {**out, "change_id": "clb-" + hashlib.sha256(json.dumps(out, sort_keys=True).encode()).hexdigest()[:12]}


def build(kind, asked, items):
    """The list from `asked` (A: {"id", "name", "code", "reads": [two or more], "photo": sha256} or {"id", "name", "sku": true, "category"?};
    C: {"id", "name", "hidden": true}; N: {"id", "name", "to"}) and the till's items as just read. One row that is not certain refuses the whole list: it belongs on the choice page."""
    if kind not in FIELDS:
        raise d.DraftRefused("With a list I can only fill empty barcodes and SKUs, hide items, or change names.")
    if not isinstance(asked, list) or not 1 <= len(asked) <= MAX_ROWS:
        raise d.DraftRefused(f"A list has 1 to {MAX_ROWS} rows.")
    now, rows = {i.id: i for i in items}, []
    for n, a in enumerate(asked, 1):
        field = next((f for f in FIELDS[kind] if isinstance(a, dict) and ("to" if f == "name" else f) in a), None)
        if field is None or set(a) - ASKED[field] or a.get(field) is not True and field in ("sku", "hidden"):
            raise d.DraftRefused(f"Row {n} is not one {LABELS[kind]}.")
        item = now.get(a.get("id"))
        if item is None or norm_name(item.name) != norm_name(a.get("name")):
            raise d.DraftRefused(f"Row {n}: the till has no such item now.")
        if any(r["id"] == item.id and r["field"] == field for r in rows) or kind == "A" and getattr(item, field):
            raise d.DraftRefused(f"Row {n}: {voice.quote(item.name)} already has a {WORDS[field]}, and I never replace one." if kind == "A" else
                                 f"Row {n}: {voice.quote(item.name)} is on this list twice.")
        proof = {}
        if field == "hidden":
            if item.hidden:
                raise d.DraftRefused(f"Row {n}: {voice.quote(item.name)} is already hidden.")
            value = True
        elif field == "name":
            value = clean_name(a["to"])
            if value == item.name:
                raise d.DraftRefused(f"Row {n}: {voice.quote(item.name)} already has that name.")
            if _named(now.values(), item.id, value):
                raise d.DraftRefused(f"Row {n}: another till item is already called {voice.quote(value)}. Two with one name can't be told apart.")
        elif field == "code":
            value, reads = barcode(a["code"]), a.get("reads")
            if not value or not isinstance(reads, list) or len(reads) < 2 or any(barcode(r) != value for r in reads):
                raise d.DraftRefused(f"Row {n}: the barcode of {voice.quote(item.name)} was not read twice with a right check digit.")
            if not isinstance(a.get("photo"), str) or len(a["photo"]) != 64 or set(a["photo"]) - set("0123456789abcdef"):
                raise d.DraftRefused(f"Row {n}: the photo of that barcode is missing.")
            proof = {"photo": a["photo"], "reads": len(reads)}
            if _holds(now.values(), item.id, value):
                raise d.DraftRefused(f"Row {n}: another till item already has the barcode of {voice.quote(item.name)}. A person has to pick.")
        else:
            if a.get("category") not in (None, *CATEGORIES):
                raise d.DraftRefused(f"Row {n}: I don't know that category.")
            try:
                value = skumod.generate_sku(item.name, a.get("category"), [i for i in now.values() if i.id != item.id])
            except skumod.DuplicateItem:
                raise d.DraftRefused(f"Row {n}: two till items are called {voice.quote(item.name)}. Rename one of them first.") from None
        rows.append({"id": item.id, "name": item.name, "field": field, "before": getattr(item, field), "after": value, "base": item.modified_time, **proof})
        now[item.id] = replace(item, **{field: value})   # the next row must not take the same number
    return _entry(kind, rows)


def _code(stored):
    return hashlib.sha256(stored.encode()).hexdigest()[:8]


def offer(engine, batch, *, sender, chat):
    """Store the list for this owner's one yes: (code, the text that shows every row)."""
    if (sender, chat) not in engine.owners or ";+;" in chat:
        raise d.DraftRefused("Only the owner, in his own private chat, can approve a list of till changes.")
    if engine.config.single_key_testitem:
        raise d.DraftRefused(admission.TESTITEM_ONLY)
    with engine.journal.locked() as db:
        sess = engine._gate(db, batch["undo_of"])
        _room(engine, db, batch)
        stored = json.dumps({**batch, "session": sess["id"]} if sess else batch, sort_keys=True)
        code = _code(stored)
        old = db.execute("SELECT draft, sender, chat, status FROM changes WHERE code=?", (code,)).fetchone()
        if old is None:
            db.execute("INSERT INTO changes VALUES(?,?,?,?,?,'draft',NULL,NULL)",
                       (code, stored, sender, chat, sess["until"] if sess else engine.clock() + 3600))
        elif tuple(old) != (stored, sender, chat, "draft"):
            raise d.DraftRefused("That list was already used or dropped. Make a new one.")
    return code, render(batch, code)


def _room(engine, db, batch):
    """The daily cap counts rows, not lists. An undo is exempt, as everywhere."""
    used, cap = engine.journal.used(db, engine._day()), engine.config.daily_write_cap
    if not batch["undo_of"] and used + len(batch["rows"]) > cap:
        raise d.DraftRefused(f"This list has {len(batch['rows'])} rows, and today I can still make {max(0, cap - used)} till changes. Nothing was changed.")


def render(batch, code):
    lines = [f"Undo {batch['label']} on the till?" if batch["undo_of"] else f"Make {batch['label']} on the till?"]
    lines += [f"  {n}. {voice.quote(r['name'])}: {WORDS[r['field']]} {voice.quote(shown(r['field'], r['before']) or 'none')} -> "
              f"{voice.quote(shown(r['field'], r['after']) or 'none')}"
              for n, r in enumerate(batch["rows"], 1)]
    lines += [f"  Left alone, changed since: {voice.quote(name)}" for name in batch["left"]]
    return "\n".join([*lines, "Nothing else on these items changes. I check each one again before I send it, and read it back.",
                      "Please don't edit items in Clover until I answer.",
                      f"Reply yes {code} to do this, or no {code} to drop it. Nothing changes until you say yes."])


def _taken(row, listed):
    """Another till item has this row's new number or name."""
    if row["field"] == "hidden" or not row["after"]:
        return False
    return (_named if row["field"] == "name" else _holds)(listed, row["id"], row["after"])


def _moved(row, item, listed):
    if (item.id, norm_name(item.name), item.modified_time, getattr(item, row["field"])) != (row["id"], norm_name(row["name"]), row["base"], row["before"]):
        return "changed"
    return "taken" if _taken(row, listed) else None


def _rest(item, row):
    """Everything an edit can change on this item except the row's own field, its time, and the count (a sale moves that)."""
    return replace(item, **{row["field"]: None}, modified_time=None, stock=None)


def _edits(items, row):
    return {(i.id, i.modified_time) for i in items if i.id != row["id"]}


def run(engine, db, code, stored, started=None, practice=False):
    """Under the engine's journal lock, after its owner, code and expiry checks: spend the one yes row by row. Returns the journal status:
    applied (went through to the end; skipped rows are named), failed (stopped, everything is known) or uncertain (a row is unclear)."""
    entry = json.loads(stored)
    if _code(stored) != code:   # a row changed after the owner saw the list: his yes was not for this one
        raise d.DraftRefused("That is not a current till approval code.")
    engine._gate(db, entry["undo_of"])
    _room(engine, db, entry)
    admitted = engine.session.admit(db, code, stored, started) if engine.session else None
    client = admitted.client if admitted else engine._client()
    try:
        return _spend(engine, db, code, entry, admitted, client, practice)
    except Exception:  # noqa: BLE001 - the journal itself failed: the intent and the sent rows stay as they are, nothing is resent
        if practice:
            raise
        return "uncertain"


def _spend(engine, db, code, entry, admitted, client, practice):
    def mark(n, status, why=None):
        db.execute("UPDATE batch_rows SET status=?, why=? WHERE code=? AND n=?", (status, why, code, n))

    if not practice:
        db.execute("UPDATE changes SET status='intent',day=? WHERE code=?", (engine._day(), code))
    db.executemany("INSERT INTO batch_rows VALUES(?,?,'waiting',NULL)", [(code, n) for n in range(len(entry["rows"]))])
    stop, spent, seen = None, False, None

    def look(row):
        nonlocal seen
        try:
            seen = parse_item(client.get_item(row["id"]))
            why = _moved(row, seen, listed)
        except CloverNotFound:
            why = "gone"
        except Exception:  # noqa: BLE001 - not readable now
            why = "unread"
        if why:
            raise Moved(why)

    try:
        listed = parse_items(client.list_items())[0]
    except Exception:  # noqa: BLE001 - the till can't be read: nothing was sent
        listed, stop = [], "unread"
    for n, row in enumerate(entry["rows"]):
        if stop:
            break
        try:
            look(row)   # before the yes is spent
            if admitted and not spent:
                admitted.spend()
                spent = True
            mark(n, "sent")   # durable before the first byte: a crash from here on leaves the row unclear, never resent
            client.write("POST", f"/items/{row['id']}", {row["field"]: row["after"]}, last=lambda: look(row))   # noqa: B023 - called at once
        except Moved as moved:
            if str(moved) == "unread":
                mark(n, "waiting")
                stop = "unread"
                break
            mark(n, "skipped", str(moved))
            continue
        except (SessionEnded, d.DraftRefused):   # raised only before any byte of this write
            mark(n, "waiting")
            stop = "ended"
            break
        except Exception:  # noqa: BLE001 - maybe the till took it: the read-back decides, nothing is resent
            if practice:
                raise
        if practice:
            mark(n, "practiced")
            continue
        try:
            item = parse_item(client.get_item(row["id"]))
            right = item.id == row["id"] and getattr(item, row["field"]) == row["after"]
            mark(n, "done" if right else "wrong")
            other = _rest(item, row) != _rest(seen, row)   # somebody saved this very item while our write was on its way
            stop = "wrong" if not right else "edited" if other else None
        except Exception:  # noqa: BLE001
            stop = "unclear"
            break
        if right and not stop:
            try:
                was, listed = listed, parse_items(client.list_items())[0]   # somebody can work in Clover at the same time; there is no lock for that
                stop = "twice" if _taken(row, listed) else None
                if not stop and n + 1 < len(entry["rows"]) and _edits(was, row) != _edits(listed, row):
                    stop = "edited"
            except Exception:  # noqa: BLE001 - this row is done; the next one can't be checked
                stop = "unread"
    if admitted and not spent:
        admitted.void()
    states = [tuple(r) for r in db.execute("SELECT status, why FROM batch_rows WHERE code=? ORDER BY n", (code,))]
    words = {s for s, _ in states}
    status = ("dry-run" if practice and not stop else "uncertain" if "sent" in words else "failed" if stop or not words & {"done"} else "applied")
    engine.journal.settle(db, code, status, {**entry, "stopped": stop, "outcome": [{"status": s, "why": w} for s, w in states]})
    return status


def result(engine, code):
    """The list with what happened to each row, or None when `code` is not a list. A list cut off by a crash or STOP is read from its rows."""
    with engine.journal.locked() as db:
        row = db.execute("SELECT draft, result, status FROM changes WHERE code=?", (code,)).fetchone()
        states = [{"status": s, "why": w} for s, w in db.execute("SELECT status, why FROM batch_rows WHERE code=? ORDER BY n", (code,))]
    entry = json.loads(row[0]) if row else {}
    if entry.get("kind") != KIND:
        return None
    saved = json.loads(row[1]) if row[1] else None
    return {**(saved or {**entry, "stopped": "ended" if states else None, "outcome": states}), "journal": row[2]}


def report(made, code):
    """The owner's plain answer: what is done, what is not and why. Never more than the first five names of a group."""
    rows, by = made["rows"], {}
    for r, o in zip(made["rows"], made["outcome"]):
        by.setdefault((o["status"], o["why"]), []).append(voice.quote(r["name"]))

    def names(key):
        got = by[key]
        return ", ".join(got[:5]) + (f" and {len(got) - 5} more" if len(got) > 5 else "")

    done, practiced = len(by.get(("done", None), ())), len(by.get(("practiced", None), ()))
    lines = [f"Practice only: nothing was sent to the till. Rows on the list: {len(rows)}. Would be sent: {practiced}." if practiced
             else f"Rows on the list: {len(rows)}. Done and read back: {done}."]
    lines += [f"Skipped, {SKIPPED[why]}: {names((s, why))}." for s, why in by if s == "skipped"]
    if made["stopped"]:
        lines.append(f"{STOPPED[made['stopped']]}, so I stopped there.")
    if ("wrong", None) in by:
        lines.append(f"Does not show the approved value: {names(('wrong', None))}.")
    if ("sent", None) in by:
        lines.append(f"Unclear, please check on the till: {names(('sent', None))}. I won't send it again.")
    if ("waiting", None) in by:
        lines.append(f"Not sent: {names(('waiting', None))}.")
    if done and not made["undo_of"]:
        lines.append(f"To put the done rows back, say undo {code}.")
    return "\n".join(lines)


def rename(engine, query, name, *, sender, chat):
    """`rename X to Y on the till`: (code, text) of a list of one, from the till as it is now."""
    items = parse_items(engine._client().list_items())[0]
    item = resolve_exact(query, items)
    return offer(engine, build("N", [{"id": item.id, "name": item.name, "to": name}], items), sender=sender, chat=chat)


def undo(engine, code, *, sender, chat):
    """(new code, text) of the reverse list, or None when `code` is not a list of this owner."""
    with engine.journal.locked() as db:
        mine = db.execute("SELECT 1 FROM changes WHERE code=? AND sender=? AND chat=?", (code, sender, chat)).fetchone()
    made = result(engine, code) if mine else None
    return None if made is None else offer(engine, build_undo(made, parse_items(engine._client().list_items())[0]), sender=sender, chat=chat)


def build_undo(made, items):
    """The reverse list for the rows that are done and still hold our value; the others are left alone and named."""
    if made["undo_of"]:
        raise d.DraftRefused("That was an undo. Make a new list to do it again.")
    now, rows, left = {i.id: i for i in items}, [], []
    for r, o in zip(made["rows"], made["outcome"]):
        if o["status"] != "done":
            continue
        item = now.get(r["id"])
        if item is None or getattr(item, r["field"]) != r["after"]:
            left.append(r["name"])
        else:
            rows.append({"id": item.id, "name": item.name, "field": r["field"], "before": r["after"], "after": r["before"], "base": item.modified_time})
    if not rows:
        raise d.DraftRefused("There is nothing in that list I can undo.")
    return _entry(made["batch"], rows, undo_of=made["change_id"], left=left)


def page(batch, code=None, outcome=(), note="", photos=None):
    """The private page: every row with its photo (`photos`: sha256 -> data URI), the name on the till, the value now and after."""
    said = {"done": "done, read back", "wrong": "NOT as approved", "sent": "UNCLEAR, check it", "waiting": "not sent", "practiced": "practice: would be sent"}
    body = []
    for n, r in enumerate(batch["rows"]):
        o = outcome[n] if n < len(outcome) else None
        src = (photos or {}).get(r.get("photo"))
        cells = [str(n + 1), f'<img src="{html.escape(src)}" alt="">' if src else "", html.escape(r["name"]), WORDS[r["field"]],
                 html.escape(shown(r["field"], r["before"]) or "empty"), html.escape(shown(r["field"], r["after"]) or "empty")]
        if o:
            cells.append(html.escape("skipped: " + SKIPPED[o["why"]] if o["status"] == "skipped" else said[o["status"]]))
        body.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
    head = "".join(f"<th>{h}</th>" for h in ("", "Photo", "Name on the till", "Field", "Now", "After") + (("Result",) if outcome else ()))
    left = "".join(f"<li>{html.escape(name)}</li>" for name in batch["left"])
    ask = f"<p>To approve exactly this page, text Hass: <b>yes {code}</b>. To drop it: <b>no {code}</b>.</p>" if code and not outcome else ""
    return ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="robots" content="noindex"><title>Till list</title><style>body{margin:0 auto;max-width:900px;padding:14px;font:16px/1.4 '
            'system-ui,sans-serif;background:#f7f2e7;color:#143c2d}table{border-collapse:collapse;width:100%}td,th{border-top:1px solid #d9d0bd;'
            'padding:8px 6px;text-align:left;vertical-align:top;overflow-wrap:anywhere}img{width:90px}</style>'
            f"<h1>{html.escape(batch['label'])}{' (undo)' if batch['undo_of'] else ''}</h1><p>{html.escape(note)}</p>{ask}"
            f"<table><tr>{head}</tr>{''.join(body)}</table>{'<p>Left alone, changed since:</p><ul>' + left + '</ul>' if left else ''}</html>\n")
