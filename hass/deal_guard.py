"""Private offer warnings stay outside operation arguments, generated pages and sales sync."""
import hashlib
import json
import sqlite3
from decimal import Decimal

from hass import deal_ideas, deal_sources, editor, weekly
from hass.content_model import iso_day, shop_today

TABLE = """CREATE TABLE IF NOT EXISTS deal_previews(
    row_id INTEGER PRIMARY KEY, draft_hash TEXT NOT NULL, fingerprint TEXT NOT NULL)"""
CHANGED = "The cost or date changed after the preview. Please send the deal again to see a fresh preview."
UNSAFE = "I can't check this offer against the private notes. Please check the item and try again."


def _offer(ops):
    for call in ops or []:
        args = call.get("args") or {}
        if call.get("op") == "specials.add" and weekly.PRICE.fullmatch(args.get("deal", "")):
            return args


def _review(conv, args, now):
    """A warning is shown before the approval line. A known expired lot is not eligible for a deal."""
    facts = deal_sources.read(conv, now)
    if facts is None:
        return UNSAFE, None
    ident, product = deal_ideas.subject(args["title"], deal_ideas.products(conv))
    if not ident or (product and deal_ideas._unsafe(product)) or args.get("product") not in (None, ident):
        return "I can't confirm this item is available. Please use its full name.", None
    known = facts.get(ident, deal_sources.Facts())
    end = iso_day(args.get("end"))
    if not end or end < shop_today(now):
        return "That deal has ended. Please give a new last day.", None
    if known.expires and end > known.expires:
        return f"The offer would run past the date you gave me, {deal_ideas.calendar_day(known.expires)}. Please shorten it.", None
    cost = known.cost
    sale = weekly.PRICE.fullmatch(args["deal"])
    unit = (sale["unit"] or "").strip().lower().split(" ")[-1]
    unit = {"": "each", "pound": "lb", "/lb": "lb"}.get(unit, unit)
    warning = ""
    if not cost:
        warning = "Private check. Cost unknown. Please check the price."
    elif unit != cost.unit:
        warning = "Private check. The offer and cost use different units. I can't check the margin."
    elif Decimal(sale["amount"]) * Decimal(cost.count) < Decimal(sale["units"] or 1) * Decimal(cost.pack):
        warning = f"Private warning. This deal is below cost. Your {deal_ideas.describe(cost)}."
    # A private digest binds the displayed advice to the draft without duplicating the owner's cost in another record.
    stamp = hashlib.sha256(repr((ident, cost, known.expires, warning)).encode()).hexdigest()
    return warning, stamp


def problem(conv, args, now):
    try:
        text, stamp = _review(conv, args, now)
        return None if stamp else text
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error, editor.UnsafeState):
        return UNSAFE


def preview(conv, row, draft):
    try:
        args = _offer(draft.get("ops"))
        if not args:
            return ""
        text, stamp = _review(conv, args, conv._now())
        conv.db.execute(TABLE)
        if stamp:
            conv.db.execute("INSERT OR REPLACE INTO deal_previews VALUES(?,?,?)", (row["row_id"], row["draft_hash"], stamp))
        return text + "\n" if text else ""
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error, editor.UnsafeState):
        return UNSAFE + "\n"


def refusal(conv, row, now):
    if '"specials.add"' not in (row["ops_json"] or ""):
        return None
    try:
        args = _offer(json.loads(row["ops_json"]))
        if not args:
            return None
        text, stamp = _review(conv, args, now)
        if not stamp:
            return text
        saved = conv.db.execute("SELECT fingerprint FROM deal_previews WHERE row_id=? AND draft_hash=?",
                                (row["row_id"], row["draft_hash"])).fetchone()
        if not saved or saved[0] != stamp:
            return CHANGED
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error, editor.UnsafeState):
        return UNSAFE
