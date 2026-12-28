"""One website offer from the owner's own message. No inference from a label or a till price."""
from __future__ import annotations

import re
from datetime import timedelta

# A complete deal line, never a search for an amount inside a sentence.
_AMOUNT = r"(?:[1-9][0-9]{0,3}(?:\.[0-9]{1,2})?|0\.(?:[1-9][0-9]?|0[1-9]))"
PRICE = re.compile(rf"(?:(?P<units>[1-9][0-9]?) +for +\$? *|\$ *)(?P<amount>{_AMOUNT})"
                   r"(?P<unit> +(?:each|(?:a|per) +(?:lb|pound|bunch|box|bag|pint|jar|dozen))|/lb)?", re.I)
_OFFER = re.compile(r"(?:(?:please +)?(?:add |post |run )?(?:a |the )?(?:weekly )?(?:deal|special|sale)"
                    r"(?: +(?P<week>this week))?(?: +on)?[ :,-]+)?"
                    r"(?P<title>[^\W\d_][^\W\d_ '’\-]*(?:[ '’\-]+[^\W\d_]+)*)[ ,:]+"
                    rf"(?P<deal>{PRICE.pattern})(?P<tail>.*)", re.I)
_BOUNDARY = re.compile(r"(?:through|thru|until|ends?|ending|last day|till)\s+(.+)", re.I)
_PRIVATE = re.compile(r"\b(?:bought|buy|pay|paid|got|we|i|our|my|cost\w*|stock\w*|left|have|sold|sales|supplier|wholesale|margin|"
                      r"invoice|purchase\w*|order\w*|till|register|clover|received|not|no|never|maybe|or|and|"
                      r"ignore|instead|change|price|special|deal|expires?|off|save|sell|free|discount)\b", re.I)
ASK_ONE = "Please send one deal at a time with just the item, its offer and last day. For example, berries 2 for $7 through Sunday."
ASK_END = "What is the last day of this deal? For example, Sunday or Jan 4."


def day(words, today):
    """Use the shop's calendar, only accepting a whole unambiguous date. 'Through Sunday' includes today."""
    from hass import nl_prep
    value = words.casefold().strip(" .,!")
    if value == "this week":
        value = "sunday"
    if value.removeprefix("this ") in nl_prep.WEEKDAYS:
        weekday = nl_prep.WEEKDAYS[value.removeprefix("this ")]
        return (today + timedelta(days=(weekday - today.weekday()) % 7)).isoformat()
    rows, _ = nl_prep.all_date_rows(value, today)
    if len(rows) == 1 and rows[0]["said"] == value:
        return rows[0].get("date")


def mentioned_days(text, today):
    from hass import nl_prep
    rows, _ = nl_prep.all_date_rows(text, today)
    days = {row["date"] for row in rows if "date" in row}
    if re.search(r"\bthis week\b", text, re.I):
        days.add(day("this week", today))
    return days


def read(text, today):
    """Return typed fields (possibly missing end), a clarification, or None for a different request."""
    cue = re.search(r"\b(?:special|deal|sale|through|thru|until|ends?|ending|this week)\b", text, re.I)
    if not (re.search(r"\d +for +\$? *\d", text, re.I) or "$" in text and cue):
        return None
    # A listing correction may include a quantity and purchase cost, e.g. "Bought 50 for $2 each".
    # Leave it with the product handler. A simultaneous offer still needs clarification.
    if not cue and re.search(r"\b(?:bought|paid|purchase[ds]?|listing|new product|new item)\b", text, re.I):
        return None
    match = _OFFER.fullmatch(text.strip())
    if not match or _PRIVATE.search(match["title"]) or not 3 <= len(match["title"]) <= 60:
        return ASK_ONE
    tail = match["tail"].strip(" ,!")
    if (match["week"] and tail not in ("", ".")) or (match["unit"] and match["units"]):
        return ASK_ONE
    fields = {"action": "add", "title": match["title"], "deal": match["deal"]}
    if not match["week"] and tail in ("", "."):
        return fields
    boundary = _BOUNDARY.fullmatch(tail)
    when = match["week"] or (boundary[1] if boundary else tail)
    end = day(when, today)
    if not end:
        return ASK_ONE
    if end < today.isoformat() or end > (today + timedelta(days=30)).isoformat():
        return "Please give a last day from today through the next 30 days."
    return {**fields, "end": end}


def product(title, products):
    """Only auto-link a unique, visible product. Never substitute a different size or variety."""
    words = title.casefold().split()
    matches = [p for p in products if words == str(p.get("name", "")).casefold().split()]
    if not matches:
        matches = [p for p in products if str(p.get("name", "")).casefold().split()[-len(words):] == words]
    if not matches:
        return None
    if len(matches) != 1:
        return {"reply": "Which item is the deal for? Please send the deal again with its full name."}
    if matches[0].get("status") != "active" or matches[0].get("available") == "no":
        return {"reply": "That item isn't available on the website. Please check it before offering a deal."}
    return {"product": matches[0]["id"], "picture": True}


def as_typed(ops, text, today):
    """Classic interpreter fallback must not acquire permission to invent or reassign a price."""
    for call in ops:
        args = call.get("args") or {}
        if call["op"] in ("specials.add", "specials.edit") and PRICE.fullmatch(args.get("deal", "")):
            typed = read(text, today)
            return (len(ops) == 1 and call["op"] == "specials.add" and isinstance(typed, dict)
                    and all(args.get(k) == typed.get(k) for k in ("title", "deal", "end"))
                    and args.get("start", today.isoformat()) == today.isoformat())
    return True


def screen(before, after, ops, undo):
    """Omit only the exact price token from prose screening. Leave every other field and neighbour intact."""
    old = [] if before is None else before
    new = [] if after is None else after
    if not isinstance(old, list) or not isinstance(new, list):
        raise TypeError("specials")
    added = [sp for sp in new if sp not in old and PRICE.fullmatch(sp["deal"])]
    removed = [sp for sp in old if sp not in new and PRICE.fullmatch(sp["deal"])]
    # The new permission is only for a bound append and its inverse. Removing or editing
    # older priced offers by hand still needs the original private path.
    if removed and not (undo and len(ops) == 1 and len(removed) == 1 and old == new + removed):
        raise ValueError("unbound removal")
    if added and undo:
        raise ValueError("unbound restored price")
    if added and not undo:
        args = ops[0].get("args") or {}
        if (len(ops) != 1 or ops[0]["op"] != "specials.add" or len(added) != 1 or new != old + added
                or any(args.get(k) != added[0].get(k) for k in ("title", "deal", "end", "product", "picture"))
                or _PRIVATE.search(added[0]["title"])):
            raise ValueError("unbound weekly offer")

    def prose(items):
        return [{**sp, "deal": ""} if PRICE.fullmatch(sp["deal"]) else sp for sp in items]

    return prose(old), prose(new)
