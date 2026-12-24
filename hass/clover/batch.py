"""One yes for a list of till changes (docs/hass/CLOVER-AUTO.md). Built so far: kind A, a barcode or a SKU where the till has none;
kind B, new items, always added hidden, each with a price a person typed (their barcodes follow in a kind A list: a barcode never travels with a price);
kind C, hide items (showing one stays its own yes); kind N, a new name (`rename X to Y on the till` is a list of one);
kind G, a category for an item that has none (`put X in Y on the till` is a list of one). A list never moves an item out of a category it has;
kind M, that move, for one item by text only: two rows, first into the new category, then out of the old one, so a stop in between leaves it in both;
kind K, new empty categories for those lists; kind R, another name for one category, by text only;
kind L, a label the till has on one item, or off it, by text only;
kind T, the till's usual tax on one item, or no tax, by text only;
kind O, a set of choices the till has (Clover: modifier group) on one item, or off it, by text only;
kind D, shelf counts a person made, each with the moment he counted: an item sold since then is not written, it has to be counted again.

A batch is ONE row in the write journal (`changes`, kind "batch") and one row per change in `batch_rows`, so every existing gate holds
as it is: owner and private chat, the attended session, STOP and FENCE before every write, pause, one admission per yes bound to the
sha256 of the whole list, backup. The code is made from the full list, so a changed row is another code. Allowed fields are fixed here
per kind and again in client.check_write; a price can't be in a kind A list.

Each row, under that one yes: read the item live; skip it when it changed since the page was made; write one field once; read it back.
Clover has no conditional write, so the item and then the whole till are read once more inside the send, after the wait and the connection
setup: what is left open is one round trip (RISK says per kind what can happen in it). When anything on the till was edited meanwhile, also
a row this list wrote before, the list stops; a sale is not an edit.
The first row that does not read back right, or can't be read, stops the list. Nothing is ever sent twice: a row goes
waiting -> sent -> done | wrong, and a row left at `sent` (a crash, STOP) is unclear until a person has looked.
`undo` makes the reverse list from the rows that are done; a value somebody changed since stays and is named.
"""
import hashlib
import html
import json
import re
import time
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

from hass import voice
from hass.clover import admission, drafts as d, sku as skumod
from hass.clover.client import CHOICES, LABEL, PAGE_SIZE, UNCHOICES, UNLABEL, UNLINK, CloverNotFound, SessionEnded
from hass.clover.mapper import (CATEGORIES, MAX_PRICE_CENTS, MapError, barcode, cents_from_text, clean_name, create_payload, format_money, format_quantity, norm_name,
                                parse_categories, parse_item, parse_items, resolve_exact, whole_list)

KIND = "batch"
MAX_ROWS = 25
READ_AGAIN = (0, 1, 3)   # seconds before each try of a read-back: Clover's reads can lag a moment behind a write. Only reads are repeated.
BY_WEIGHT = re.compile(r"(.+?)\s*(?:/|per|a)\s*(?:lb|pound)\.?", re.I)
COUNTED = re.compile(r"(.+?)\s*[ :=]\s*(\d+(?:\.\d+)?)")   # the last number is the count: a name can have one too
FIELDS = {"A": ("code", "sku"), "B": ("new",), "C": ("hidden",), "N": ("name",), "G": ("categories",), "M": ("categories",), "K": ("made",), "R": ("renamed",), "L": ("tags",), "T": ("taxed",), "O": ("choices",), "D": ("stock",)}
LABELS = {"A": "barcode or SKU change", "B": "new item", "C": "hide change", "N": "name change", "G": "category change", "M": "move step", "K": "new category", "R": "category name change", "L": "label change", "T": "tax change", "O": "change of choices", "D": "count"}
DOUBLES = ("new", "name", "sku", "code")   # what can end up on two items
LINKED = {"categories": "category_ids", "tags": "tag_ids"}   # fields that are links between two ids
ALONE = ("taxed", "choices")   # not in the read of the whole till: read on their own, one item at a time
GROUPS = ("made", "renamed")   # rows about a category itself, not an item: looked at and read back in the list of categories
MAKES = ("new", "made")   # rows that add something: there is no id and no value before
GIVEN = {"name": "to", "categories": "category", "stock": "count"}   # the word a row of the input uses, where it is not the field
WORDS = {"code": "barcode", "sku": "SKU", "hidden": "at the register", "name": "name", "new": "new item", "categories": "category", "made": "new category", "renamed": "category name", "tags": "label", "taxed": "tax", "choices": "choices", "stock": "count"}
ASKED = {"code": {"id", "name", "code", "reads", "photo"}, "sku": {"id", "name", "sku", "category"},
         "hidden": {"id", "name", "hidden"}, "name": {"id", "name", "to"}, "categories": {"id", "name", "category"}, "stock": {"id", "name", "count", "counted"}, "new": {"name", "price", "category", "code", "reads", "photo"}}
SKIPPED = {"gone": "it is not on the till any more", "changed": "it changed on the till after this list was made",
           "taken": "a till item has that number or name now", "there": "the till has that category now",
           "renamed": "that category or label has another name on the till now, or is gone",
           "offers": "that set of choices has another name on the till now, or offers something else, or is gone",
           "sold": "sold or counted again since, so please count it once more"}
STOPPED = {"ended": "The till session ended or was stopped", "wrong": "One item did not read back as approved",
           "unclear": "I couldn't read one item back", "unread": "I couldn't read the till", "twice": "Two till items now have the same barcode, SKU or name",
           "pair": "The till now has two categories with one name",
           "edited": "Somebody changed an item in Clover while I was working"}

RISK = {"A": "I could replace what you type without noticing", "C": "I would stop there", "N": "I could replace a name you save at the same moment without noticing",
        "B": "if you add the same item at the same moment, the till has it twice; I look for that for a few seconds, then stop and tell you which",
        "G": "if you put one of these in a category at the same moment, it is in both; I would stop and tell you which",
        "D": "if one of these is sold, or its count is changed in Clover, in the very second I write it, that is missing from the count",
        "M": "if you take it out of the new category in the very second I take it out of the old one, it is in none; one you add stays. I would stop and tell you",
        "K": "if you make the same category at the same moment, the till has it twice; I look for that for a few seconds, then stop and tell you which",
        "R": "I could replace a name you give this category at the same moment without noticing, and if you make one with the new name, the till has it twice; "
             "I look for that for a few seconds, then tell you",
        "L": "if you change its labels at the same moment, yours stay too; I would stop and tell you",
        "T": "if you give it a tax rate of its own at the same moment, yours stays too; I would stop and tell you",
        "O": "if you change what can be picked or its price at the same moment, the item gets it as you changed it; a set you add to the item or take off stays that way. I would stop and tell you"}   # in that one round trip


class Moved(SessionEnded):
    """This row must not be sent: a word of SKIPPED (this row only) or of STOPPED (the whole list). Raised only before any byte of its write."""


def _same(a, b):
    """One number for both: a till may keep a UPC with or without the leading zero of its EAN-13 form. Letters ignore case."""
    return bool(a) and bool(b) and a.casefold().lstrip("0") == b.casefold().lstrip("0")


def _holds(items, item_id, value):
    return any(i.id != item_id and (_same(i.sku, value) or _same(i.code, value)) for i in items)


def _named(items, item_id, name):
    return any(i.id != item_id and norm_name(i.name) == norm_name(name) for i in items)


def _on(item, field):
    """The field as the till has it; an item's categories or labels by name, as one text."""
    if field == "stock":
        return None if item.stock is None else format_quantity(item.stock)
    return ", ".join(getattr(item, field)) if field in LINKED else getattr(item, field)


def _taxed(raw):
    """True: the till's usual tax and no other. False: no tax at all. None: a rate of its own, or the till did not say it in full: no proof of either."""
    rates = whole_list(raw.get("taxRates"))
    if type(raw.get("defaultTaxRates")) is not bool or rates is None:
        return None
    if raw["defaultTaxRates"]:
        return True if all(isinstance(r, dict) and r.get("isDefault") is True for r in rates) else None   # the usual rate can be listed here as well
    return None if rates else False


def _choices(raw):
    """The ids of the item's sets of choices, or None when the till did not give them in full."""
    groups = whole_list(raw.get("modifierGroups"))
    if groups is None or not all(isinstance(g, dict) and isinstance(g.get("id"), str) and g["id"] for g in groups):
        return None
    return tuple(sorted(g["id"] for g in groups))


def _offered(group):
    """What a set of choices puts in front of the cashier, in words: every choice with its price, and how many he picks. None: not said in full."""
    picks = whole_list(group.get("modifiers"))
    least, most = group.get("minRequired") or 0, group.get("maxAllowed") or 0
    if not picks or type(least) is not int or type(most) is not int or not all(
            isinstance(p, dict) and isinstance(p.get("name"), str) and p["name"].strip() and type(p.get("price")) is int and p["price"] >= 0 for p in picks):
        return None
    rule = " and ".join([f"at least {least}"] * (least > 0) + [f"at most {most}"] * (most > 0))
    return (", ".join(f"{voice.quote(p['name'])} {'+' + format_money(p['price']) if p['price'] else 'free'}{' (switched off)' if p.get('available') is False else ''}" for p in picks)
            + (f". The cashier has to pick {rule}" if least > 0 else f". The cashier can pick {rule or 'none, one or more'}")
            + (". The register does not ask by itself" if group.get("showByDefault") is False else ""))


def _alone(client, row, side):
    """(the item as its own read gives it, that read shows the row's `side`)."""
    raw = (client.get_tax if row["field"] == "taxed" else client.get_choices)(row["id"])
    right = _taxed(raw) is row[side] if row["field"] == "taxed" else _choices(raw) == _ids(row, side)
    return parse_item(raw), right and raw.get("id") == row["id"]


def _ids(row, side):
    """The category ids of a row's `side`. A list stored before moves were built names only the one category it fills in."""
    return tuple(row["ids"][side]) if "ids" in row else (row["category"],) if row[side] else ()


def _tax_of(client, item_id):
    raw = client.get_tax(item_id)
    return _taxed(raw) if raw.get("id") == item_id else None


def _is(item, row, side):
    """The till shows the row's `side` ("before" or "after"). Categories and labels count by their ids as well: two can have one name, and links the
    till did not give in full (None) are never "no category"."""
    if row["field"] in ALONE:
        return True   # not in this answer: _spend reads it on its own (_alone)
    if row["field"] in LINKED and getattr(item, LINKED[row["field"]]) != _ids(row, side):
        return False
    return _on(item, row["field"]) == row[side]


def shown(field, value):
    """A value as a person reads it."""
    if field == "taxed":
        return "your till's usual tax" if value else "no tax"
    if field == "made":
        return "empty, no items in it yet" if value else "not on the till"
    if field == "new":
        return f"hidden, {format_money(value['price'])} {'per ' + value['unitName'] if 'unitName' in value else 'each'}, SKU {value['sku']}" if value else "not on the till"
    if field == "stock":
        return "not counted" if value is None else value
    return ("hidden" if value else "showing") if field == "hidden" else value


class CachedTill:
    """The till as last read, for a rehearsal: the two reads a list makes, from the cache. It can't write (dryrun.DryRunWriteClient records)."""

    def __init__(self, items, names=()):
        self._groups = sorted(set(names) | {n for i in items for n in i.categories})   # the cache has no category ids
        self._raw = {i.id: {"id": i.id, "name": i.name, "sku": i.sku, "code": i.code, "price": i.price_cents, "priceType": i.price_type,
                            "hidden": i.hidden, "modifiedTime": i.modified_time, "categories": {"elements": [{"id": f"CACHED{k}", "name": n} for k, n in enumerate(i.categories)]},
                            **({} if i.stock is None else {"itemStock": {"quantity": str(i.stock), "modifiedTime": i.stock_modified}})} for i in items}

    def list_items(self):
        return list(self._raw.values())

    def list_categories(self):
        return [{"id": f"REHEARSAL{k}", "name": n} for k, n in enumerate(self._groups)]

    def get_item(self, item_id):
        if item_id not in self._raw:
            raise CloverNotFound("not in the cache", 404)
        return self._raw[item_id]


def _call(row):
    """The one till call of a row. A category is a link between two ids; its undo takes away that one link and nothing else."""
    if row["field"] == "made":
        return "POST", "/categories", row["after"]
    if row["field"] == "taxed":
        return "POST", f"/items/{row['id']}", {"defaultTaxRates": row["after"]}
    if row["field"] == "choices":
        return "POST", CHOICES if len(_ids(row, "after")) > len(_ids(row, "before")) else UNCHOICES, {"elements": [{"modifierGroup": {"id": row["group"]}, "item": {"id": row["id"]}}]}
    if row["field"] == "tags":
        return "POST", LABEL if len(_ids(row, "after")) > len(_ids(row, "before")) else UNLABEL, {"elements": [{"tag": {"id": row["tag"]}, "item": {"id": row["id"]}}]}
    if row["field"] == "renamed":
        return "POST", f"/categories/{row['id']}", {"name": row["after"]}
    if row["field"] == "categories":
        return "POST", "/category_items" if len(_ids(row, "after")) > len(_ids(row, "before")) else UNLINK, {"elements": [{"category": {"id": row["category"]}, "item": {"id": row["id"]}}]}
    if row["field"] == "stock":
        return "PUT", f"/item_stocks/{row['id']}", {"quantity": d._number(Decimal(row["after"]))}
    return ("POST", "/items", row["after"]) if row["field"] == "new" else ("POST", f"/items/{row['id']}", {row["field"]: row["after"]})


def _base(item, field):
    """The clock a row is bound to: of the item, or for a count the one of its stock, which every sale moves."""
    return item.stock_modified if field == "stock" else item.modified_time


def _entry(kind, rows, undo_of=None, left=()):
    what = LABELS[kind] if len(rows) == 1 else LABELS[kind].removesuffix("y") + ("ies" if LABELS[kind].endswith("y") else "s")
    out = {"kind": KIND, "batch": kind, "item_id": None, "label": f"{len(rows)} {what}", "before": {}, "after": {},
           "base": {}, "site_ops": [], "undo_of": undo_of, "rows": rows, "left": list(left),
           "requests": [dict(zip(("method", "path", "json"), _call(r))) for r in rows]}
    return {**out, "change_id": "clb-" + hashlib.sha256(json.dumps(out, sort_keys=True).encode()).hexdigest()[:12]}


def _barcode(n, name, a):
    """The barcode of row `n`: read twice, with a right check digit, from a photo that is on the page."""
    value, reads = barcode(a["code"]), a.get("reads")
    if not value or not isinstance(reads, list) or len(reads) < 2 or any(barcode(r) != value for r in reads):
        raise d.DraftRefused(f"Row {n}: the barcode of {voice.quote(name)} was not read twice with a right check digit.")
    if not isinstance(a.get("photo"), str) or len(a["photo"]) != 64 or set(a["photo"]) - set("0123456789abcdef"):
        raise d.DraftRefused(f"Row {n}: the photo of that barcode is missing.")
    return value


def _new(n, a, now, max_price_cents):
    """Row `n` as a new hidden item. A name the till has, hidden or not, is never added a second time."""
    if not isinstance(a, dict) or "name" not in a or set(a) - ASKED["new"]:
        raise d.DraftRefused(f"Row {n} is not one new item.")
    name = clean_name(a["name"])
    if a.get("price") in (None, ""):
        raise d.DraftRefused(f"Row {n}: {voice.quote(name)} has no price yet. A person types it.")
    if a.get("category") not in (None, *CATEGORIES):
        raise d.DraftRefused(f"Row {n}: I don't know that category.")
    if _named(now, None, name):
        raise d.DraftRefused(f"Row {n}: {voice.quote(name)} is already on the till, or twice on this list.")
    typed = a["price"].strip() if isinstance(a["price"], str) else ""
    pound = BY_WEIGHT.fullmatch(typed)
    try:
        body = create_payload(name, cents_from_text(pound[1] if pound else re.sub(r"\s*each$", "", typed, flags=re.I), max_price_cents),
                              skumod.generate_sku(name, a.get("category"), now), hidden=True)
    except MapError as exc:
        raise d.DraftRefused(f"Row {n}: {exc}") from None
    if pound:
        body.update(priceType="PER_UNIT", unitName="lb")   # as the till keeps its other goods by weight
    row = {"id": None, "name": name, "field": "new", "before": "", "after": body, "base": 0, **({"photo": a["photo"]} if a.get("photo") else {})}
    if "code" in a:
        row.update(code=_barcode(n, name, a))
        if _holds(now, None, row["code"]):
            raise d.DraftRefused(f"Row {n}: another till item already has the barcode of {voice.quote(name)}. A person has to pick.")
    return row


def _made(n, a, categories, rows):
    """Row `n` as a new empty category. One the till has, in any spelling of capitals, is never made a second time."""
    if not isinstance(a, dict) or set(a) != {"name"}:
        raise d.DraftRefused(f"Row {n} is not one new category.")
    name = clean_name(a["name"])
    if norm_name(name) in {norm_name(c[1]) for c in categories} | {norm_name(r["name"]) for r in rows}:
        raise d.DraftRefused(f"Row {n}: the till already has the category {voice.quote(name)}, or it is on this list twice.")
    return {"id": None, "name": name, "field": "made", "before": "", "after": {"name": name}, "base": 0}


def _group(row):
    """The name of the category this row makes, or the one it gives it."""
    return row["after"] if row["field"] == "renamed" else row["name"]


def _renamed(group, name, categories, category_map):
    """The one row that gives the category `group` (id, name) the name `name`. Its items stay in it: Clover links them by id."""
    name = clean_name(name)
    if name == group[1]:
        raise d.DraftRefused(f"The category {voice.quote(name)} already has that name.")
    if any(c[0] != group[0] and norm_name(c[1]) == norm_name(name) for c in categories):
        raise d.DraftRefused(f"The till already has a category {voice.quote(name)}. Two with one name can't be told apart.")
    if norm_name(group[1]) in map(norm_name, category_map.values()):
        raise d.DraftRefused(f"I file new items under {voice.quote(group[1])} by its name, so that setting has to change first. Nothing was changed.")
    return {"id": group[0], "name": group[1], "field": "renamed", "before": group[1], "after": name, "base": 0}


def _move(item, category, categories):
    """The two rows that move `item` from its one category to `category`, a name on the till."""
    hits = [c for c in categories if norm_name(c[1]) == norm_name(category)]
    if len(hits) != 1:
        raise d.DraftRefused(f"The till has {'two categories' if hits else 'no category'} with that name. Make or rename it in Clover first.")
    if item.category_ids is None or len(item.category_ids) != 1 or len(item.categories) != 1:
        raise d.DraftRefused(f"{voice.quote(item.name)} is in more than one category, or the till did not say which. Please move it in Clover.")
    (old,), (was,), (new, name) = item.category_ids, item.categories, hits[0]
    if old == new:
        raise d.DraftRefused(f"{voice.quote(item.name)} is in {voice.quote(name)} already. Nothing to change.")
    if norm_name(was) == norm_name(name):
        raise d.DraftRefused(f"The till has two categories called {voice.quote(name)}. Please clear that up in Clover first.")
    return _steps(item, (old, was), (new, name))


def _steps(item, old, new):
    both, row = {"ids": sorted((old[0], new[0])), "names": ", ".join(sorted((old[1], new[1])))}, {"id": item.id, "name": item.name, "field": "categories"}
    return [{**row, "before": old[1], "after": both["names"], "base": item.modified_time, "category": new[0], "ids": {"before": [old[0]], "after": both["ids"]}},
            {**row, "before": both["names"], "after": new[1], "base": None, "category": old[0], "ids": {"before": both["ids"], "after": [new[0]]}}]


def _count(n, a, item, max_stock):
    """The shelf count of row `n`, as text. Counted before the till's last sale or count of this item, it is an old number: never written."""
    try:
        counted = datetime.fromisoformat(a["counted"])
    except (KeyError, TypeError, ValueError):
        counted = None
    if counted is None or counted.tzinfo is None or counted.timestamp() > time.time():
        raise d.DraftRefused(f"Row {n}: when was {voice.quote(item.name)} counted? Without that moment I can't tell whether one was sold since.")
    if item.stock is not None and (item.stock_modified is None or item.stock_modified > counted.timestamp() * 1000):
        raise d.DraftRefused(f"Row {n}: {voice.quote(item.name)} was sold, or counted again, after that shelf count. Please count it once more.")
    value = format_quantity(d._qty(str(a["count"]), item, SimpleNamespace(max_stock=max_stock)))
    if value == _on(item, "stock"):
        raise d.DraftRefused(f"Row {n}: {voice.quote(item.name)} already shows {value}.")
    return value


def build(kind, asked, items, max_price_cents=MAX_PRICE_CENTS, categories=(), max_stock=100_000):
    """The list from `asked` (A: {"id", "name", "code", "reads": [two or more], "photo": sha256} or {"id", "name", "sku": true, "category"?};
    B: {"name", "price": "12.50" or "3.99 per lb" as a person typed it, "category"?, "code"?, "reads"?, "photo"?}; C: {"id", "name", "hidden": true};
    N: {"id", "name", "to"}; G: {"id", "name", "category": its name on the till}; K: {"name"}; D: {"id", "name", "count": 12, "counted": the moment, ISO with its zone}) and the till's items as just read, for G and K also its
    `categories` as (id, name). One row that is not certain refuses the whole list: it belongs on the choice page."""
    if kind not in FIELDS or kind in ("M", "R", "L", "T", "O"):
        raise d.DraftRefused("With a list I can only fill empty barcodes and SKUs, add hidden items, hide items, change names, fill in a category, make one, or set counts.")
    if not isinstance(asked, list) or not 1 <= len(asked) <= MAX_ROWS:
        raise d.DraftRefused(f"A list has 1 to {MAX_ROWS} rows.")
    now, rows = {i.id: i for i in items}, []
    for n, a in enumerate(asked, 1):
        if kind == "K":
            rows.append(_made(n, a, categories, rows))
            continue
        if kind == "B":
            rows.append(_new(n, a, list(now.values()), max_price_cents))
            now[f"NEW{n}"] = parse_item({"id": f"NEW{n}", **rows[-1]["after"], "code": rows[-1].get("code", "")})   # the next row must not repeat it
            continue
        field = next((f for f in FIELDS[kind] if isinstance(a, dict) and GIVEN.get(f, f) in a), None)
        if field is None or set(a) - ASKED[field] or a.get(field) is not True and field in ("sku", "hidden"):
            raise d.DraftRefused(f"Row {n} is not one {LABELS[kind]}.")
        item = now.get(a.get("id"))
        if item is None or norm_name(item.name) != norm_name(a.get("name")):
            raise d.DraftRefused(f"Row {n}: the till has no such item now.")
        if any(r["id"] == item.id and r["field"] == field for r in rows) or kind in ("A", "G") and _on(item, field):
            raise d.DraftRefused(f"Row {n}: {voice.quote(item.name)} already has a {WORDS[field]}, and I never replace one." if kind in ("A", "G") and _on(item, field) else
                                 f"Row {n}: {voice.quote(item.name)} is on this list twice.")
        proof = {}
        if field == "categories" and item.category_ids != ():
            raise d.DraftRefused(f"Row {n}: the till did not say in full which categories {voice.quote(item.name)} has, so I can't tell whether it has none.")
        if field == "hidden":
            if item.hidden:
                raise d.DraftRefused(f"Row {n}: {voice.quote(item.name)} is already hidden.")
            value = True
        elif field == "stock":
            value = _count(n, a, item, max_stock)
        elif field == "name":
            value = clean_name(a["to"])
            if value == item.name:
                raise d.DraftRefused(f"Row {n}: {voice.quote(item.name)} already has that name.")
            if _named(now.values(), item.id, value):
                raise d.DraftRefused(f"Row {n}: another till item is already called {voice.quote(value)}. Two with one name can't be told apart.")
        elif field == "categories":
            hits = [c for c in categories if norm_name(c[1]) == norm_name(a["category"])] if isinstance(a["category"], str) else []
            if len(hits) != 1:
                raise d.DraftRefused(f"Row {n}: the till has {'two categories' if hits else 'no category'} with that name. Make or rename it in Clover first.")
            proof, value = {"category": hits[0][0], "ids": {"before": [], "after": [hits[0][0]]}}, hits[0][1]
        elif field == "code":
            value = _barcode(n, item.name, a)
            proof = {"photo": a["photo"], "reads": len(a["reads"])}
            if _holds(now.values(), item.id, value):
                raise d.DraftRefused(f"Row {n}: another till item already has the barcode of {voice.quote(item.name)}. A person has to pick.")
        else:
            if a.get("category") not in (None, *CATEGORIES):
                raise d.DraftRefused(f"Row {n}: I don't know that category.")
            try:
                value = skumod.generate_sku(item.name, a.get("category"), [i for i in now.values() if i.id != item.id])
            except skumod.DuplicateItem:
                raise d.DraftRefused(f"Row {n}: two till items are called {voice.quote(item.name)}. Rename one of them first.") from None
        rows.append({"id": item.id, "name": item.name, "field": field, "before": _on(item, field), "after": value, "base": _base(item, field), **proof})
        now[item.id] = replace(item, **{field: value} if field != "categories" else {field: (value,), "category_ids": (proof["category"],)})   # the next row must not take the same number
    return _entry(kind, rows)


def _code(stored):
    return hashlib.sha256(stored.encode()).hexdigest()[:8]


def _offer_owner(engine, sender, chat):
    if (sender, chat) not in engine.owners or ";+;" in chat:
        raise d.DraftRefused("Only the owner, in his own private chat, can approve a list of till changes.")
    if engine.config.single_key_testitem:
        raise d.DraftRefused(admission.TESTITEM_ONLY)


def _preview_start(engine, sender, chat, *, undo=None):
    """Check the draft authority before loading the read credential or reading the till."""
    _offer_owner(engine, sender, chat)
    return engine._preview_start(sender, chat, undo=undo)


def offer(engine, batch, *, sender, chat, preview_session=None):
    """Store the list for this owner's one yes: (code, the text that shows every row)."""
    _offer_owner(engine, sender, chat)
    with engine.journal.locked() as db:
        sess = engine._preview_gate(db, batch["undo_of"], preview_session)
        _room(engine, db, batch)
        _require_unanswered(db, batch)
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
    """The daily cap counts rows, not lists. An undo is exempt, as everywhere. Checked when the list is offered and again at the yes."""
    limit = engine.config.list_rows
    if engine.rows_now is not None:
        try:
            limit = min(limit, engine.rows_now())
        except Exception:  # noqa: BLE001 - the setting can't be read now: the strict one
            limit = 1
    if len(batch["rows"]) > limit and batch["batch"] != "M" and not batch["undo_of"]:   # a move is one change in two steps
        many = f"One yes covers at most {limit} changes" if limit > 1 else "Each till change needs its own yes"
        raise d.DraftRefused(f"{many}, and this list has {len(batch['rows'])}. Nothing was changed.")
    used, cap = engine.journal.used(db, engine._day()), engine.config.daily_write_cap
    if not batch["undo_of"] and used + len(batch["rows"]) > cap:
        raise d.DraftRefused(f"This list has {len(batch['rows'])} rows, and today I can still make {max(0, cap - used)} till changes. Nothing was changed.")


def _notes(batch):
    """What an owner must know before his yes, the same in the chat and on the page. Nobody can lock Clover, so the last one says what the one
    open round trip can do."""
    new = ["Please check every price. The items are added hidden: nobody sees them at the register until you say show and the name, on the till.",
           "Tax is your till's usual setting. Barcodes come after, in a list of their own."] if batch["batch"] == "B" else []
    if batch["batch"] == "K":
        new = ["This one has no undo: I never delete a category. An empty one changes nothing on your items, and you can delete it in Clover."]
    if batch["batch"] == "D":
        new = ["Only the counts on the till change, not the website. If one of these is sold before I get to it, I leave its count alone and name it."]
    if batch["batch"] == "L":
        new = ["A label can belong to a printer in Clover. Then its items print there, and only there."]
    if batch["batch"] == "T":
        new = ["This changes what customers pay at the register, from the next sale on. Which goods are taxed is a question for your bookkeeper; I don't check it.",
               "The usual tax is the default rate in Clover."]
    if batch["batch"] == "O":
        (row,) = batch["rows"]
        new = [f"{voice.quote(row['set'])} offers: {row['offered']}.", "The cashier can pick from it with this item from the next sale on. A price in it is added to what the customer pays."] if row["offered"] else [
            f"The register stops offering {voice.quote(row['set'])} with this item. The set itself stays in Clover."]
    return [*new, "Nothing else on the till changes. I check each one again before I send it, and read it back.",
            f"Please don't edit items in Clover until I answer: {RISK[batch['batch']]}."]


def _left(batch):
    return "Left alone, sold or counted since, or it had no count before" if batch["batch"] == "D" else "Left alone, changed since"


def render(batch, code):
    lines = [f"Undo {batch['label']} on the till?" if batch["undo_of"] else f"Make {batch['label']} on the till?"]
    if batch["batch"] == "M":
        lines = [f"{'Undo: move' if batch['undo_of'] else 'Move'} {voice.quote(batch['rows'][0]['name'])} on the till? It goes into the new category first, then out of the old one."]
    lines += [f"  {n}. {voice.quote(r['name'])}: {WORDS[r['field']]} {voice.quote(shown(r['field'], r['before']) or 'none')} -> "
              f"{voice.quote(shown(r['field'], r['after']) or 'none')}"
              for n, r in enumerate(batch["rows"], 1)]
    lines += [f"  {_left(batch)}: {voice.quote(name)}" for name in batch["left"]]
    return "\n".join([*lines, *_notes(batch),
                      f"Reply yes {code} to do this, or no {code} to drop it. Nothing changes until you say yes."])


def _taken(row, listed):
    """Another till item has this row's new number or name."""
    if row["field"] in ("hidden", "stock", "taxed", "choices", "categories", "tags", "made") or not row["after"]:
        return False
    if row["field"] == "new":
        return _named(listed, row["id"], row["name"]) or _holds(listed, row["id"], row["after"]["sku"]) or _holds(listed, row["id"], row.get("code"))
    return (_named if row["field"] == "name" else _holds)(listed, row["id"], row["after"])


def _double(listed, rows):
    """The name of the first of these done rows whose number or name another till item has too, or None."""
    return next((r["name"] for r in rows if _taken(r, listed)), None)


def _whole(elements):
    """Each category with everything the till says about it (order, deleted, ...), to see any change between two reads."""
    return {(str(c.get("id")), json.dumps(c, sort_keys=True)) for c in elements}


def _pair(groups, row):
    """The till has another category with this row's name."""
    return any(c[0] != row["id"] and norm_name(c[1]) == norm_name(_group(row)) for c in groups)


def _twin(groups, rows):
    """The name of the first category this list made or renamed (`rows`: the ones sent) that the till has a second time, or None."""
    return next((_group(r) for r in rows if _pair(groups, r)), None)


def _one_answer(elements):
    """All categories or labels, when they came in one single answer. A longer list comes in pages, and what an early page says can be old
    by the last one: then nothing is sent. A shop with a thousand categories does this in Clover."""
    elements = list(elements)
    if len(elements) >= PAGE_SIZE:
        raise ValueError("more than one page")
    return elements


def _fits(client, row):
    """The category or label a row puts an item in still has the name the owner approved: Clover links them by id. A set of choices also still offers the same."""
    if row["field"] == "choices":
        return not row["offered"] or [(g.get("name"), _offered(g)) for g in _one_answer(client.list_choices()) if g.get("id") == row["group"]] == [(row["set"], row["offered"])]
    if row["field"] not in LINKED or len(_ids(row, "after")) <= len(_ids(row, "before")):
        return True
    names = dict(parse_categories(_one_answer(client.list_tags() if row["field"] == "tags" else client.list_categories())))
    return ", ".join(sorted(names.get(i, "") for i in _ids(row, "after"))) == row["after"]


def _moved(row, item):
    if item is None:
        return "gone"
    if row["field"] == "stock":
        return "changed" if norm_name(item.name) != norm_name(row["name"]) else None if _is(item, row, "before") and item.stock_modified == row["base"] else "sold"
    # no base: the second step of a move. Its item changed by our own first step; _edited compares it with what was read back then
    if (item.id, norm_name(item.name)) != (row["id"], norm_name(row["name"])) or row["base"] not in (None, item.modified_time) or not _is(item, row, "before"):
        return "changed"
    return None


def _receipt(reply, known):
    """The new id from Clover's own answer, and only when nothing had it before (`known`). No answer, no id: that row stays unclear."""
    new_id = reply.get("id") if isinstance(reply, dict) else None
    if not isinstance(new_id, str) or not new_id or new_id in known:
        raise ValueError("no receipt")
    return new_id


def _clock(reply, row):
    """When Clover saved our count, from its own answer to our write. A read after it can show the time of somebody's later count: no proof, so None."""
    try:
        ours = reply["item"]["id"] == row["id"] and Decimal(str(reply["quantity"])) == Decimal(row["after"])
        return reply["modifiedTime"] if ours and type(reply["modifiedTime"]) is int else None
    except (ArithmeticError, AttributeError, KeyError, TypeError):
        return None


def _shows(item, row):
    """The till shows what was approved."""
    if row["field"] != "new":
        return _is(item, row, "after")
    return {"name": item.name, "price": item.price_cents, "priceType": item.price_type, "sku": item.sku, "hidden": item.hidden,
            **({"unitName": item.unit_name} if item.unit_name else {})} == row["after"]


def _plain(item, **without):
    """Everything an edit can change on this item, without its time and what a sale moves: the count, and `available` where Clover sets that."""
    return replace(item, modified_time=None, stock=None, stock_modified=None, removal_flags_known=False, available=item.available or item.auto_manage, **without)


def _edited(items, known):
    """Somebody else changed, added or removed something. `known` keeps for each item every state that is no edit: as first listed, and for a
    row of ours also as read back (None: not on the till). A list that lags may still show an earlier one of them, with its own time; a new
    time alone is no edit on a row of ours, but an old value with a new time is somebody putting it back."""
    now = {i.id: i for i in items}

    def expected(item, states):
        if item is None:
            return None in states
        return any(s and (_plain(s), s.modified_time) == (_plain(item), item.modified_time) for s in states) or (
            len(states) > 1 and states[-1] is not None and _plain(states[-1]) == _plain(item))
    return not all(expected(now.get(i), known.get(i, ())) for i in now.keys() | known.keys())


def run(engine, db, code, stored, started=None, practice=False):
    """Under the engine's journal lock, after its owner, code and expiry checks: spend the one yes row by row. Returns the journal status:
    applied (went through to the end; skipped rows are named), failed (stopped, everything is known) or uncertain (a row is unclear)."""
    entry = json.loads(stored)
    if _code(stored) != code:   # a row changed after the owner saw the list: his yes was not for this one
        raise d.DraftRefused("That is not a current till approval code.")
    _require_unanswered(db, entry)   # a different preview code may have answered this row before the sender got the lock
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
    stop, spent, seen, groups, whole, cats, twin, sent = None, False, None, (), set(), None, None, []   # sent: the category rows that went out, with their ids

    def read_groups():
        nonlocal groups, whole
        raw = _one_answer(client.list_categories())
        groups, whole = parse_categories(raw), _whole(raw)

    def look(row, last=False):
        """Raise Moved unless this row may still be sent. The last look, right before the write, ends with the whole till: that one read shows
        the item itself, every name and number another item has by now, and the rows written before. For a new category it is all categories."""
        nonlocal seen, listed, cats, twin
        seen = why = None
        try:
            if row["field"] in GROUPS:
                read_groups()
                cats = set(whole) if cats is None else cats   # as this list found them, and what it made since
                twin = _twin(groups, sent)   # a double of an earlier row that no read showed until now
                name = dict(groups).get(row["id"]) if row["field"] == "renamed" else None
                gone = row["field"] == "renamed" and name != row["before"] and ("changed" if name else "gone")
                why = "pair" if twin else gone if gone else "there" if _pair(groups, row) else "edited" if whole != cats else None
                last = False
            elif row["field"] != "new":
                seen = parse_item(client.get_item(row["id"]))
                why = _moved(row, seen)
            if last and not why:
                listed = parse_items(client.list_items())[0]
                twin = _double(listed, ours)   # as above, of an item: first, whatever this read says about the current row
                if row["field"] != "new":
                    seen = next((i for i in listed if i.id == row["id"]), None)
                    why = "twice" if twin else _moved(row, seen)
            if row["field"] in ALONE and not why:   # the newest read of the item: its name and its time count as well
                item, right = _alone(client, row, "before")
                why = _moved(row, item) or (None if right else "changed")
            why = why or ("twice" if twin else "taken" if _taken(row, listed) else "edited" if _edited(listed, known) else None)
            why = why or (None if _fits(client, row) else "offers" if row["field"] == "choices" else "renamed")   # after the whole till: a wrong target is worse than an edit of the item, which a link never overwrites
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
    known, ours = {i.id: [i] for i in listed}, []   # ours: the rows done so far
    for n, row in enumerate(entry["rows"]):
        if stop:
            break
        reply = None
        try:
            look(row)   # before the yes is spent
            if admitted and not spent:
                admitted.spend()
                spent = True
            mark(n, "sent")   # durable before the first byte: a crash from here on leaves the row unclear, never resent
            reply = client.write(*_call(row), last=lambda: look(row, last=True))   # noqa: B023 - called at once
        except Moved as moved:
            if str(moved) in STOPPED:
                mark(n, "waiting")
                stop = str(moved)
                break
            if row["id"] and row["field"] not in GROUPS:
                known.setdefault(row["id"], []).append(seen)   # named in the report; only a further change is news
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
            if row["field"] in MAKES:
                row = entry["rows"][n] = {**row, "id": _receipt(reply, {c[0] for c in groups} if row["field"] == "made" else {i.id for i in listed})}
            if row["field"] in GROUPS:
                sent.append(row)
            for wait in READ_AGAIN:
                time.sleep(wait)
                if row["field"] in GROUPS:
                    read_groups()
                    right, twin = (row["id"], _group(row)) in groups, twin or _twin(groups, sent)   # a later read may lag behind this one
                else:
                    raw = client.get_item(row["id"])
                    item = parse_item(raw)   # a missing `hidden` reads as showing there: that is no proof
                    right = item.id == row["id"] and _shows(item, row) and (row["field"] != "hidden" or type(raw.get("hidden")) is bool) and (
                        row["field"] not in ALONE or _alone(client, row, "after")[1]) and (
                        row["field"] != "choices" or _fits(client, row))   # on the item, and still what was approved: a price in it can change in the open round trip
                if right:
                    break
            if row["field"] == "stock" and right:   # the undo needs it: a sale and a new count can end at our number again
                row = entry["rows"][n] = {**row, "clock": _clock(reply, row)}
            mark(n, "done" if right else "wrong")
            other = False
            if row["field"] in GROUPS:
                cats |= {c for c in whole if c[0] == row["id"]}   # a rename is alone on its list, so nothing is compared with these after it
            else:
                known.setdefault(row["id"], [None]).append(item)
                ours += [row] if right else []
                own = {} if row["field"] in ("stock", *ALONE) else {row["field"]: None, **({LINKED[row["field"]]: None} if row["field"] in LINKED else {})}
                other = row["field"] != "new" and _plain(item, **own) != _plain(seen, **own)   # somebody saved this very item while our write was on its way
            stop = "pair" if twin else "wrong" if not right else "edited" if other else None   # a double once seen is named, whatever else went wrong
        except Exception:  # noqa: BLE001
            stop = "pair" if twin else "unclear"
            break
        if right and (not stop or stop == "edited" and row["field"] in DOUBLES):   # an edit stops the list, but not the looks for a double of this row
            try:
                more = n + 1 < len(entry["rows"])   # somebody can work in Clover at the same time; there is no lock for that
                if row["field"] in GROUPS:
                    for wait in READ_AGAIN:   # a read can show ours and not yet the one somebody made in that same moment: one look proves nothing
                        time.sleep(wait)
                        read_groups()
                        twin = twin or _twin(groups, sent)
                        if twin:
                            break
                        stop = "edited" if more and whole - cats else stop
                    stop = "pair" if twin else "edited" if more and whole != cats else stop
                else:
                    for wait in READ_AGAIN if row["field"] in DOUBLES else (0,):   # only these can end up on two items
                        time.sleep(wait)
                        listed = parse_items(client.list_items())[0]
                        twin = _double(listed, ours)
                        if twin:
                            break
                        stop = "edited" if more and _edited(listed, known) else stop
                    stop = "twice" if twin else stop
            except Exception:  # noqa: BLE001 - this row is done; the next one can't be checked
                stop = stop or "unread"
    if admitted and not spent:
        admitted.void()
    states = [tuple(r) for r in db.execute("SELECT status, why FROM batch_rows WHERE code=? ORDER BY n", (code,))]
    words = {s for s, _ in states}
    status = ("dry-run" if practice and not stop else "uncertain" if "sent" in words else "failed" if stop or not words & {"done"} else "applied")
    engine.journal.settle(db, code, status, {**entry, "stopped": stop, "twin": twin, "outcome": [{"status": s, "why": w} for s, w in states]})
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
    if made["stopped"] in ("twice", "pair"):
        lines.append(f"Please look at {voice.quote(made['twin'])} on the till: there are two now.")
    if ("wrong", None) in by:
        lines.append(f"Does not show the approved value: {names(('wrong', None))}.")
    if ("sent", None) in by:
        lines.append(f"Unclear, please check on the till: {names(('sent', None))}. I won't send it again.")
    if ("waiting", None) in by:
        lines.append(f"Not sent: {names(('waiting', None))}.")
    if made["batch"] == "M" and done == 1 and ("waiting", None) in by and made["stopped"] in ("ended", "unread"):
        lines.append("It is in both categories now, so nothing is lost.")
    if made["batch"] == "M" and made["outcome"] and made["outcome"][-1]["status"] in ("wrong", "sent"):   # the step out of the old one
        again = f"put {rows[-1]['name']} in {rows[-1]['after']} on the till"
        lines.append(f"It may be in no category now. Please look; to put it in one, say {voice.quote(again)}.")
    if made["batch"] == "O" and rows[0]["offered"] and made["outcome"] and made["outcome"][0]["status"] in ("wrong", "sent"):
        off = f"take the choices {rows[0]['set']} off {rows[0]['name']} on the till"
        lines.append(f"The register may offer {voice.quote(rows[0]['set'])} with it now, with other choices or prices than you approved. Please look; to stop that, say {voice.quote(off)}, with the name the set has now.")
    if done and made["batch"] == "B":
        lines.append(f"They are hidden at the register. If some are shown later, undo {code} hides them again; I never delete an item.")
    elif done and made["batch"] == "K":
        lines.append("They are empty until items go in. I never delete a category; you can do that in Clover.")
        if made["stopped"] != "pair":
            lines.append("I saw no double, but Clover can show one late. If you made a category just now too, please look at the list in Clover.")
    elif done and made["batch"] == "D" and not made["undo_of"] and not any(r.get("clock") is not None and r["before"] is not None for r in rows):
        lines.append("I can't undo this: the till had no count before, or did not say when it saved mine.")
    elif done and made["batch"] == "R":
        lines.append("I sent only the new name, so its items stay in it." + ("" if made["undo_of"] else f" To give it its old name back, say undo {code}."))
        if made["stopped"] != "pair":
            lines.append("I saw no double, but Clover can show one late. If you made or renamed a category just now too, please look at the list in Clover.")
    elif done and not made["undo_of"]:
        lines.append(f"To put the done rows back, say undo {code}.")
    if made["stopped"] != "twice" and any(o["status"] == "done" and r["field"] in DOUBLES and r["after"] for r, o in zip(rows, made["outcome"])):
        lines.append("I saw no double, but Clover can show one late. If you gave an item the same name or number just now too, please look at the items in Clover.")
    return "\n".join(lines)


PREPARED = "clover/prepared.json"   # {"lists": [{"kind", "rows"}]} in the order they are offered; written by `cli.py batch queue`


class Answered(d.DraftRefused):
    """This prepared change was sent, or got a no, in the meantime."""


def _mark(kind, row):
    """What a prepared change is known by, in its draft: the whole row. Another change of the same item is another one."""
    return hashlib.sha256(json.dumps([kind, row], sort_keys=True).encode()).hexdigest()[:16]


def _answered(db):
    """The marks of the prepared changes that were sent once, whatever came of it, or got a no: never offered again by itself, also not after an undo."""
    got = set()
    for code, stored, status in db.execute("SELECT code, draft, status FROM changes WHERE draft LIKE '%\"prepared\"%'").fetchall():
        mark = json.loads(stored).get("prepared")
        if mark and (status == "dropped" or db.execute("SELECT 1 FROM batch_rows WHERE code=? AND status IN ('sent','done','wrong')", (code,)).fetchone()):
            got.add(mark)
    return got


def _require_unanswered(db, entry):
    # Use the same journal lock for this check and for storing or spending the draft.
    if (mark := entry.get("prepared")) and mark in _answered(db):
        raise Answered("That prepared change has its answer already.")


def next_prepared(engine, prepared, *, sender, chat):
    """`next till change`: (code, text) of the first prepared change that still fits the till as it is now, as a list of one."""
    preview_session = _preview_start(engine, sender, chat)
    with engine.journal.locked() as db:
        answered = _answered(db)
    if not prepared:
        raise d.DraftRefused("There is no prepared till change left.")
    client = engine._preview_client(preview_session)
    items, categories = parse_items(client.list_items())[0], parse_categories(client.list_categories())
    ready, unfit = [], 0
    for kind, row in ((p["kind"], row) for p in prepared for row in p["rows"]):
        if _mark(kind, row) in answered:
            continue
        try:
            ready.append({**build(kind, [row], items, engine.config.max_price_cents, categories), "prepared": _mark(kind, row)})
        except d.DraftRefused:   # done by hand, renamed, gone: a person looks at the prepared list, not at the till
            unfit += 1
    out = f"\n{unfit} prepared {'change does' if unfit == 1 else 'changes do'} not fit the till any more, so I leave {'it' if unfit == 1 else 'them'} out." if unfit else ""
    while ready:
        try:
            code, text = offer(engine, ready.pop(0), sender=sender, chat=chat, preview_session=preview_session)
        except Answered:   # while we were reading the till
            continue
        more = len(ready)
        return code, text + (f"\n{more} more {'is' if more == 1 else 'are'} prepared. For the next one say: next till change." if more else "\nThis is the last prepared one.") + out
    raise d.DraftRefused("There is no prepared till change left." + out)


def rename(engine, query, name, *, sender, chat):
    """`rename X to Y on the till`: (code, text) of a list of one, from the till as it is now."""
    preview_session = _preview_start(engine, sender, chat)
    items = parse_items(engine._preview_client(preview_session).list_items())[0]
    item = resolve_exact(query, items)
    return offer(engine, build("N", [{"id": item.id, "name": item.name, "to": name}], items), sender=sender, chat=chat, preview_session=preview_session)


def tax(engine, query, none, *, sender, chat):
    """`charge tax on X on the till` or `charge no tax on X on the till`: (code, text) of a list of one, from the till as it is now."""
    preview_session = _preview_start(engine, sender, chat)
    client = engine._preview_client(preview_session)
    return offer(engine, _tax(client, resolve_exact(query, parse_items(client.list_items())[0]), not none), sender=sender, chat=chat, preview_session=preview_session)


def _tax(client, item, on, undo_of=None):
    now = _tax_of(client, item.id)
    if now is None:
        raise d.DraftRefused(f"{voice.quote(item.name)} has a tax rate of its own, or the till did not say in full. Please change it in Clover.")
    if now == on:
        raise d.DraftRefused(f"{voice.quote(item.name)} already has {shown('taxed', on)}. Nothing to change.")
    return _entry("T", [{"id": item.id, "name": item.name, "field": "taxed", "before": now, "after": on, "base": item.modified_time}], undo_of=undo_of)


def _tax_back(made, client):
    """The setting from before, for an item that still has the one we gave it."""
    (row,), (o,) = made["rows"], made["outcome"] or [{"status": "waiting"}]
    if made["undo_of"]:
        raise d.DraftRefused("That was an undo. Say it again to do it again.")
    item = next((i for i in parse_items(client.list_items())[0] if i.id == row["id"] and norm_name(i.name) == norm_name(row["name"])), None)
    if o["status"] != "done" or item is None:
        raise d.DraftRefused("That tax change did not happen, or the item was changed since. Nothing was changed.")
    return _tax(client, item, row["before"], undo_of=made["change_id"])


def choices(engine, query, name, *, sender, chat, on=True):
    """`add the choices Y to X on the till`: (code, text) of a list of one, from the till as it is now. Only a set the till has; `on=False` takes it off."""
    preview_session = _preview_start(engine, sender, chat)
    client = engine._preview_client(preview_session)
    item, groups = resolve_exact(query, parse_items(client.list_items())[0]), _sets(client)
    hits = [i for i, g in groups.items() if norm_name(g["name"]) == norm_name(name)]
    if len(hits) != 1:
        raise d.DraftRefused(f"The till has {'two sets' if hits else 'no set'} of choices with that name. Make or rename it in Clover first.")
    return offer(engine, _choice(client, item, groups, hits[0], on), sender=sender, chat=chat, preview_session=preview_session)


def unchoices(engine, query, name, *, sender, chat):
    """`take the choices Y off X on the till`."""
    return choices(engine, query, name, sender=sender, chat=chat, on=False)


def _sets(client):
    raw = _one_answer(client.list_choices())
    known = {i for i, _ in parse_categories(raw)}
    return {g["id"]: g for g in raw if g.get("id") in known}


def _choice(client, item, groups, group, on, undo_of=None):
    raw = client.get_choices(item.id)
    had = _choices(raw) if raw.get("id") == item.id else None
    if had is None or set(had) - groups.keys():
        raise d.DraftRefused(f"The till did not say in full which choices {voice.quote(item.name)} has. Please change it in Clover.")
    name = groups[group]["name"]
    if (group in had) == on:
        raise d.DraftRefused(f"{voice.quote(item.name)} {'already has' if on else 'does not have'} the choices {voice.quote(name)}. Nothing to change.")
    offered = _offered(groups[group]) if on else ""
    if offered is None:
        raise d.DraftRefused(f"The set {voice.quote(name)} is empty, or the till did not say in full what is in it. Please look at it in Clover first.")
    after = sorted({*had, group} if on else {*had} - {group})
    row = {"id": item.id, "name": item.name, "field": "choices", **{side: ", ".join(sorted(groups[g]["name"] for g in ids)) for side, ids in (("before", had), ("after", after))},
           "base": item.modified_time, "group": group, "set": name, "offered": offered, "ids": {"before": list(had), "after": after}}
    return _entry("O", [row], undo_of=undo_of)


def _choice_back(made, client):
    """The reverse, for an item whose sets of choices are still the ones we left."""
    (row,), (o,) = made["rows"], made["outcome"] or [{"status": "waiting"}]
    if made["undo_of"]:
        raise d.DraftRefused("That was an undo. Say it again to do it again.")
    item, groups = next((i for i in parse_items(client.list_items())[0] if i.id == row["id"] and norm_name(i.name) == norm_name(row["name"])), None), _sets(client)
    if o["status"] != "done" or item is None or row["group"] not in groups or not _alone(client, row, "after")[1]:
        raise d.DraftRefused("That change of choices did not happen, or the item or its choices were changed since. Nothing was changed.")
    return _choice(client, item, groups, row["group"], not row["offered"], undo_of=made["change_id"])


def label(engine, query, name, *, sender, chat, on=True):
    """`label X as Y on the till`: (code, text) of a list of one, from the till as it is now. Only a label the till has; `on=False` takes it off."""
    preview_session = _preview_start(engine, sender, chat)
    client = engine._preview_client(preview_session)
    item, tags = resolve_exact(query, parse_items(client.list_items())[0]), parse_categories(client.list_tags())
    hits = [t for t in tags if norm_name(t[1]) == norm_name(name)]
    if len(hits) != 1:
        raise d.DraftRefused(f"The till has {'two labels' if hits else 'no label'} with that name. Make or rename it in Clover first.")
    if item.tag_ids is None:
        raise d.DraftRefused(f"The till did not say in full which labels {voice.quote(item.name)} has. Please change it in Clover.")
    (tag, named), had, names = hits[0], set(item.tag_ids), dict(tags)
    if (tag in had) == on:
        raise d.DraftRefused(f"{voice.quote(item.name)} {'already has' if on else 'does not have'} the label {voice.quote(named)}. Nothing to change.")
    if had - names.keys() or set(item.tags) != {names[t] for t in had} or len(item.tags) != len(had):   # two labels with one name on it, or one the list lacks
        raise d.DraftRefused(f"I can't tell the labels of {voice.quote(item.name)} apart. Please change it in Clover.")
    after = had | {tag} if on else had - {tag}
    row = {"id": item.id, "name": item.name, "field": "tags", "before": _on(item, "tags"), "after": ", ".join(sorted(names[t] for t in after)), "base": item.modified_time,
           "tag": tag, "ids": {"before": sorted(had), "after": sorted(after)}}
    return offer(engine, _entry("L", [row]), sender=sender, chat=chat, preview_session=preview_session)


def unlabel(engine, query, name, *, sender, chat):
    """`take the label Y off X on the till`."""
    return label(engine, query, name, sender=sender, chat=chat, on=False)


def rename_category(engine, query, name, *, sender, chat):
    """`rename category X to Y on the till`: (code, text) of a list of one, from the categories as they are now."""
    preview_session = _preview_start(engine, sender, chat)
    categories = parse_categories(engine._preview_client(preview_session).list_categories())
    hits = [c for c in categories if norm_name(c[1]) == norm_name(query)]
    if len(hits) != 1:
        raise d.DraftRefused(f"The till has {'two categories' if hits else 'no category'} with that name. Nothing was changed.")
    return offer(engine, _entry("R", [_renamed(hits[0], name, categories, engine.config.category_map)]), sender=sender, chat=chat, preview_session=preview_session)


def categorize(engine, query, category, *, sender, chat):
    """`put X in Y on the till`: (code, text) of a list of one, or of the two steps of a move when it is in another category."""
    preview_session = _preview_start(engine, sender, chat)
    client = engine._preview_client(preview_session)
    items = parse_items(client.list_items())[0]
    item, categories = resolve_exact(query, items), parse_categories(client.list_categories())
    made = _entry("M", _move(item, category, categories)) if item.categories else build(
        "G", [{"id": item.id, "name": item.name, "category": category}], items, categories=categories)
    return offer(engine, made, sender=sender, chat=chat, preview_session=preview_session)


def counts(engine, text, sent, *, sender, chat):
    """`counts on the till: X 7; Y 12`, one per line or with ";" or ", " between: (code, text) of a kind D list. `sent` is when the owner sent the
    message (ISO, None: not known), so a sale after it stops that count. A row that can't go in is named with its reason and the rest is offered."""
    if sent is None:
        raise d.DraftRefused("I can't tell when you sent those counts, so I can't tell whether something was sold since. Please send them again.")
    parts = list(filter(None, map(str.strip, re.split(r"[;\n]|(?<=\d),\s", text))))
    if len(parts) > 1 == engine.config.list_rows:   # how many he sent, usable or not; `offer` and the yes count again (_room)
        raise d.DraftRefused(f"Each count needs its own yes, so send them one at a time, like: count on the till: {voice.quote(parts[0])}. Nothing was changed.")
    preview_session = _preview_start(engine, sender, chat)
    items, rows, out = parse_items(engine._preview_client(preview_session).list_items())[0], [], []
    for part in parts:
        found = COUNTED.fullmatch(part)
        try:
            if not found:
                raise d.DraftRefused(f"{voice.quote(part)}: I need a name and then one number.")
            item = resolve_exact(found[1], items)
            row = {"id": item.id, "name": item.name, "count": found[2], "counted": sent}
            build("D", [row], items, max_stock=engine.config.max_stock)
        except d.DraftRefused as exc:
            out.append(str(exc).removeprefix("Row 1: "))
        except MapError as exc:   # no item with exactly that name, or two
            out.append(f"{voice.quote(found[1])}: {exc}")
        else:
            rows.append(row)
    left = "".join(f"\n  Not on the list. {why}" for why in out)
    if not rows:
        raise d.DraftRefused("I could not take any of those counts." + left)
    code, shown = offer(engine, build("D", rows, items, max_stock=engine.config.max_stock), sender=sender, chat=chat, preview_session=preview_session)
    return code, "I take these as counted when you sent your message. If one was sold between your count and your message, count it again." + left + "\n" + shown


def undo(engine, code, *, sender, chat):
    """(new code, text) of the reverse list, or None when `code` is not a list of this owner."""
    with engine.journal.locked() as db:
        mine = db.execute("SELECT 1 FROM changes WHERE code=? AND sender=? AND chat=?", (code, sender, chat)).fetchone()
    made = result(engine, code) if mine else None
    if made is None:
        return None
    preview_session = _preview_start(engine, sender, chat, undo=code)
    client = engine._preview_client(preview_session, undo=code)
    if made["batch"] in ("T", "O"):
        return offer(engine, (_tax_back if made["batch"] == "T" else _choice_back)(made, client), sender=sender, chat=chat, preview_session=preview_session)
    back = _name_back(made, parse_categories(client.list_categories()), engine.config.category_map) if made["batch"] == "R" else build_undo(made, parse_items(client.list_items())[0])
    return offer(engine, back, sender=sender, chat=chat, preview_session=preview_session)


def _name_back(made, categories, category_map):
    """The old name again, for a category that still has the one we gave it."""
    (row,), (o,) = made["rows"], made["outcome"] or [{"status": "waiting"}]
    if made["undo_of"]:
        raise d.DraftRefused("That was an undo. Rename it again to do it again.")
    if o["status"] != "done" or (row["id"], row["after"]) not in categories:
        raise d.DraftRefused("That category was not renamed, or its name was changed since. Nothing was changed.")
    return _entry("R", [_renamed((row["id"], row["after"]), row["before"], categories, category_map)], undo_of=made["change_id"])


def _back(made, now):
    """The steps back of a move: both, or only the first one's when it stopped in between."""
    done = [r for r, o in zip(made["rows"], made["outcome"]) if o["status"] == "done"]
    item = now.get(done[-1]["id"]) if done else None
    if item is None or norm_name(item.name) != norm_name(done[-1]["name"]) or not _is(item, done[-1], "after"):
        raise d.DraftRefused("That move did not happen, or its categories were changed since. Nothing was changed.")
    return [{**r, "before": r["after"], "after": r["before"], "base": None if n else item.modified_time,
             "ids": {"before": r["ids"]["after"], "after": r["ids"]["before"]}} for n, r in enumerate(reversed(done))]


def build_undo(made, items):
    """The reverse list for the rows that are done and still hold our value; the others are left alone and named."""
    if made["undo_of"]:
        raise d.DraftRefused("That was an undo. Make a new list to do it again.")
    if made["batch"] == "K":
        raise d.DraftRefused("I never delete a category. An empty one changes nothing on your items, and you can delete it in Clover.")
    now, rows, left = {i.id: i for i in items}, [], []
    if made["batch"] == "M":
        return _entry("M", _back(made, now), undo_of=made["change_id"])
    for r, o in zip(made["rows"], made["outcome"]):
        if o["status"] != "done":
            continue
        if r["field"] == "new":   # found by the SKU Hass gave it (a list cut off by a crash kept no id); only an item shown since is hidden again
            hits = [i for i in items if i.sku == r["after"]["sku"]]
            if len(hits) != 1 or hits[0].name != r["name"]:
                left.append(r["name"])
            elif not hits[0].hidden:
                rows.append({"id": hits[0].id, "name": r["name"], "field": "hidden", "before": False, "after": True, "base": hits[0].modified_time})
            continue
        item = now.get(r["id"])
        if item is None or not _is(item, r, "after") or r["field"] == "stock" and (
                r["before"] is None or r.get("clock") is None or r["clock"] != item.stock_modified):   # Clover can't stop counting one item; sold or counted since ours
            left.append(r["name"])
        else:
            rows.append({"id": item.id, "name": item.name, "field": r["field"], "before": r["after"], "after": r["before"], "base": _base(item, r["field"]),
                         **({k: r[k] for k in ("category", "tag") if k in r}),
                         **({"ids": {"before": list(_ids(r, "after")), "after": list(_ids(r, "before"))}} if r["field"] in LINKED else {})})
    if not rows:
        raise d.DraftRefused("Those items are hidden already, and I never delete one, so there is nothing to undo." if made["batch"] == "B" and not left else
                             "There is nothing in that list I can undo.")
    return _entry("C" if made["batch"] == "B" else made["batch"], rows, undo_of=made["change_id"], left=left)


def barcodes(made, asked):
    """The kind A rows for the new items that are done, from the list they were made with (`asked`): the same readings and photo, now with an id."""
    done = {r["name"]: r["id"] for r, o in zip(made["rows"], made["outcome"]) if r["field"] == "new" and o["status"] == "done" and r["id"] and r.get("code")}
    return [{"id": done[clean_name(a["name"])], "name": clean_name(a["name"]), **{k: a[k] for k in ("code", "reads", "photo")}} for a in asked if clean_name(a["name"]) in done]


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
    asking = not outcome or any(o["status"] == "practiced" for o in outcome)   # not on a page of results
    notes = "".join(f"<p><b>{html.escape(line)}</b></p>" for line in _notes(batch)) if asking else ""
    ask = f"<p>To approve exactly this page, text Hass: <b>yes {code}</b>. To drop it: <b>no {code}</b>.</p>" if code and not outcome else ""
    return ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="robots" content="noindex"><title>Till list</title><style>body{margin:0 auto;max-width:900px;padding:14px;font:16px/1.4 '
            'system-ui,sans-serif;background:#f7f2e7;color:#143c2d}table{border-collapse:collapse;width:100%}td,th{border-top:1px solid #d9d0bd;'
            'padding:8px 6px;text-align:left;vertical-align:top;overflow-wrap:anywhere}img{width:90px}</style>'
            f"<h1>{html.escape(batch['label'])}{' (undo)' if batch['undo_of'] else ''}</h1><p>{html.escape(note)}</p>{notes}{ask}"
            f"<table><tr>{head}</tr>{''.join(body)}</table>{f'<p>{_left(batch)}:</p><ul>' + left + '</ul>' if left else ''}</html>\n")
