"""Private owner messages for dated lots, purchase costs and prospective website deals."""
from __future__ import annotations

import re
import sqlite3
from datetime import timedelta
from decimal import Decimal, ROUND_CEILING

from hass import deal_sources as source, editor, margins, weekly
from hass.chat.commands import read_memory
from hass.chat.shared import q
from hass.content_model import iso_day, load_content, shop_today, valid_selling_price
from hass.skills import item_intake

IDEAS = re.compile(r"(?:any |show (?:me )?|suggest )?(?:weekly )?(?:deal|special) ideas[?!.]?", re.I)
NAME = r"[^\W\d_][^\W_]*(?:[ '’\-]+[^\W_]+)*?"
NOTE = re.compile(rf"(?P<name>{NAME}) +(?P<kind>expires?|best by|received|costs?)\b(?P<value>.*)", re.I)
CLEAR = re.compile(rf"clear +(?P<name>{NAME}) +(?P<kind>expiry|received|cost)", re.I)
COST = re.compile(r"(?:(?:me|is|was) +)?\$?((?:0|[1-9][0-9]{0,5})(?:\.[0-9]{1,2})?)"
                  r"(?: +(?:each|for +([1-9][0-9]{0,5})))?", re.I)
EXAMPLE = "Try “milk expires Jan 4” or “milk cost $2.40 each”."
NEEDED = "Send the date, for example “milk expires Jan 4”, and the cost per item or pack."
UNREADABLE = "I can't check the private deal notes right now. No deal was made."
TABLE = """CREATE TABLE IF NOT EXISTS deal_notes(
    subject TEXT NOT NULL, kind TEXT NOT NULL, value TEXT, noted_at TEXT NOT NULL, PRIMARY KEY(subject,kind))"""


def _fold(name):
    return " ".join(name.casefold().split())


def _note_value(note):
    """Keep malformed numbers and dates on the clarification path, but never take a clause from prose."""
    raw = note["value"].casefold()
    # The till owns "costs us" even in a message with several clauses. Give it the whole sentence.
    if re.search(r"\bcosts\s+us\b", note[0], re.I):
        return False
    if re.search(r"(?:\band\b|\bor\b|[,;])\s+.+?\s+(?:costs?|expires?|best by|received)\b", raw):
        return True  # two notes in one message, ask for just one
    if note["kind"].casefold().startswith("cost"):
        words = set(re.findall(r"[^\W\d_]+", raw))
        return words <= {"me", "is", "was", "each", "for", "per", "item", "pack", "lb", "pound", "or", "and"}
    return weekly.date_fragment(raw)


def calendar_day(day):
    return f"{day:%b} {day.day}, {day.year}"


def _unsafe(product):
    return (product.get("status") != "active" or product.get("available") == "no"
            or any(product.get(key) for key in ("hold", "recall", "recalled")))


def products(conv):
    return load_content(editor._load(str(conv.sdir))[2] / "hass/content").products


def subject(name, catalog):
    """A short lot label has no automatic product link or sales history."""
    folded = _fold(name)
    matching = [p for p in catalog if folded in (_fold(p["name"]), p["id"])]
    if len(matching) == 1:
        return matching[0]["id"], matching[0]
    if matching:
        return None, None
    return "name:" + folded, None


def _save(conv, msg, now, match, clear):
    name = match["name"]
    ident, product = subject(name, products(conv))
    if ident is None:
        conv._reply("Several products have that name. Please use the full product ID.")
        return "question"
    which = match["kind"].casefold()
    kind = "cost" if which.startswith("cost") else "received" if which == "received" else "expires"
    value = None
    if not clear:
        raw = match["value"].strip(" :")
        if kind == "cost":
            price = COST.fullmatch(raw.removesuffix("."))
            try:
                if not price:
                    raise ValueError
                amounts = margins.compute(price[1], price[2] or "1", "0", "0")["inputs"]
            except (margins.InputError, ValueError, ArithmeticError):
                conv._reply("Please give one exact cost per item or pack. " + EXAMPLE)
                return "question"
            value = amounts["pack_cost"] + " for " + amounts["units"]
        else:
            today = shop_today(now)
            day = iso_day(weekly.day(raw, today))
            if kind == "received":
                day = item_intake.parse_day(raw, today, past=True)
            if (not day or (kind == "received" and day > today)
                    or (kind == "expires" and (day < today or day > today + timedelta(days=180) and not iso_day(raw)))):
                conv._reply("Please check the date. Give a receipt day no later than today or an expiry from today on, with the year.")
                return "question"
            value = ("best by " if which == "best by" else "") + day.isoformat()
    if kind == "cost" and product:
        if not clear and str(product.get("sellingPrice", "")).endswith(" per lb"):
            conv._reply("That item is priced by weight. I can't treat a per-item cost as a cost per pound.")
            return "question"
        if clear:
            return conv._memory(msg, "forget", "cost." + ident, None)
        return conv._memory(msg, "cost", ident, value)
    conv.db.execute(TABLE)
    conv.db.execute("INSERT INTO deal_notes(subject,kind,value,noted_at) VALUES(?,?,?,?) "
                    "ON CONFLICT(subject,kind) DO UPDATE SET value=excluded.value,noted_at=excluded.noted_at",
                    (ident, kind, value, now.isoformat()))
    label = q(product["name"] if product else name)
    if clear:
        conv._reply(f"Cleared the private {kind} note for {label}.")
    else:
        detail = f"cost ${value}" if kind == "cost" else f"{which} {calendar_day(day)}"
        conv._reply(f"Saved privately for {label}, {detail}. No website or till change.")
    return "deal-note"


def describe(cost):
    if not cost:
        return "cost unknown"
    detail = f"${cost.pack}" if cost.count == "1" else f"${cost.pack} for {cost.count}"
    return f"cost {detail} ({cost.unit}), recorded {calendar_day(cost.day)}"


def _price(cost, product):
    """An explicitly illustrative gross margin. Do not call an increase a discount."""
    proposed = margins.compute(cost.pack, cost.count, "0", "20")
    suggested = Decimal(proposed["price"])
    retail = product.get("sellingPrice") if product else None
    extra = ""
    if valid_selling_price(retail):
        unit = "lb" if retail.endswith(" per lb") else "each"
        if unit != cost.unit:
            return None, "the selling and purchase units differ"
        usual = Decimal(retail.split()[0])
        if usual <= cost.each:
            return None, "the usual price is at or below cost"
        suggested = min(suggested, (usual * Decimal("0.9")).quantize(Decimal(".01"), ROUND_CEILING))
        if suggested <= cost.each or suggested >= usual:
            return None, "no discount leaves a positive margin with that price"
    else:
        extra = " Usual price unknown. Check that this is lower."
    if suggested > Decimal("9999.99"):
        return None, "the price exceeds the weekly offer limit"
    gross = margins.check(cost.pack, cost.count, "0", str(suggested))["margin_actual_pct"]
    unit = "each" if cost.unit == "each" else f"per {cost.unit}"
    return f"Try ${suggested:.2f} {unit} with {gross}% gross margin.{extra}", None


def _line(name, product, fact, today):
    if fact.unavailable or product and _unsafe(product):
        return None
    if fact.expires and fact.expires < today:
        return None
    if fact.received and (fact.received > today or fact.expires and fact.received > fact.expires):
        return None
    age = (today - fact.received).days if fact.received else None
    left = (fact.expires - today).days if fact.expires else None
    close = left is not None and left <= 7
    slow = source.slower(fact.sales) and age is not None and age >= 14
    parts = []
    if fact.expires:
        parts.append(("best by " if fact.best_by else "expires ") + calendar_day(fact.expires))
    if age is not None:
        parts.append(f"{age} {'day' if age == 1 else 'days'} on shelf")
    if not parts:
        parts.append("receipt and expiry dates unknown")
    elif age is None:
        parts.append("shelf time unknown")
    elif not fact.expires:
        parts.append("expiry unknown")
    if fact.sales is None:
        parts.append("sales unknown")
    else:
        parts.append(f"recorded sales {fact.sales[1]} in the last 7 days, {fact.sales[0]} in the prior 7")
    parts.append(describe(fact.cost))
    price, why = None, None
    if (close or slow) and fact.cost:
        price, why = _price(fact.cost, product)
    if not (close or slow) and fact.cost and fact.received and fact.sales and fact.expires:
        return None
    reason = ("Short date" if close else "Slower sales" if slow else
              "Fewer sales, check shelf time" if source.slower(fact.sales) else "No proven reason yet")
    detail = price or "No price suggested" + (f" because {why}." if why else ".")
    rank = (0 if price else 1, 0 if close else 1, left if left is not None else 999, name.casefold())
    return rank, f"{q(name)}. {reason}. " + ", ".join(parts) + ". " + detail


def report(conv, now):
    facts = source.read(conv, now)
    if facts is None:
        return UNREADABLE
    source.add_activity(conv, facts, now)
    catalog = {p["id"]: p for p in products(conv)}
    choices = []
    for key, fact in facts.items():
        product = catalog.get(key)
        if product:
            name = product["name"]
        elif key.startswith("name:") and re.fullmatch(NAME, key[5:]):
            name = key[5:]
            if any(_fold(p["name"]) == name for p in catalog.values()):
                continue  # a later listing cannot inherit the old lot's facts
        else:
            continue
        line = _line(name, product, fact, shop_today(now))
        if line:
            choices.append(line)
    if not choices:
        return "No eligible deal yet. Cost, dates or sales may be unknown. " + NEEDED
    lines = [line for _, line in sorted(choices)[:5]]
    if any("Try $" in line for line in lines):
        lines.append("Illustration only. I aimed for 20% gross margin, capped at 90% of a known price, rounded up to cents. "
                     "Before tax and spoilage. Check stock first. Nothing changed.")
    else:
        lines.append(NEEDED)
    return "\n\n".join(lines)


def take(conv, msg, now):
    """Only behind owner and message-kind checks, before any model or till routing."""
    text = msg.text.strip()
    if len(text) > 180 or msg.attachments or not conv._is_owner(msg) or msg.from_me or msg.kind != "new":
        return None
    clear = CLEAR.fullmatch(text)
    note = clear or NOTE.fullmatch(text)
    if not IDEAS.fullmatch(text):
        if (not note or read_memory(text) or len(note["name"]) > 80 or weekly._PRIVATE.search(note["name"])
                or not clear and not _note_value(note)
                or re.search(r"\b(?:it|that|this|they|listing|add|new|what|how|website|please|set|update|till)\b",
                             note["name"], re.I)):
            return None
    try:
        if note:
            return _save(conv, msg, now, note, clear is not None)
        conv._reply(report(conv, now), long_ok=True)
        return "deal-ideas"
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError, sqlite3.Error, editor.UnsafeState):
        conv._reply(UNREADABLE)
        return "question"
