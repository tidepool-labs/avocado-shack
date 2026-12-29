"""One website offer from the owner's own message. No inference from a label or a till price."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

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
CLEAR = re.compile(r"(?:please +)?(?:clear|remove|delete)(?: out)? (?:the )?(?:finished|expired|old) (?:deals|specials)[.!]?", re.I)
REMOVE = re.compile(r"(?:please +)?(?:remove|take down|end) (?:the )?(.{1,60}) (?:deal|special)[.!]?", re.I)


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


def date_fragment(words):
    """Distinguish an incomplete date from an unrelated sentence. Only day() accepts an actual offer date."""
    from hass import nl_prep
    return set(re.findall(r"[^\W\d_]+", words.casefold())) <= (nl_prep.MONTHS.keys() | nl_prep.WEEKDAYS.keys() | {
        "on", "by", "about", "around", "today", "now", "yesterday", "tomorrow", "this", "next", "last",
        "coming", "in", "the", "of", "day", "days", "week", "weeks", "month", "months", "st", "nd", "rd",
        "th", "or", "and"})


def mentioned_days(text, today):
    from hass import nl_prep
    rows, _ = nl_prep.all_date_rows(text, today)
    days = {row["date"] for row in rows if "date" in row}
    if re.search(r"\bthis week\b", text, re.I):
        days.add(day("this week", today))
    return days


def read(text, today):
    """Return typed fields (possibly missing end), a clarification, or None for a different request."""
    if CLEAR.fullmatch(text):
        return {"action": "clear"}
    cue = re.search(r"\b(?:special|deal|sale|through|thru|until|ends?|ending|this week)\b", text, re.I)
    if not (re.search(r"\d +for +\$? *\d", text, re.I) or "$" in text and cue):
        return None
    # A listing correction may include a quantity and purchase cost, e.g. "Bought 50 for $2 each".
    # Leave it with the product handler. A simultaneous offer still needs clarification.
    purchase = re.search(r"\b(?:bought|paid|purchase[ds]?|listing|new product|new item)\b", text, re.I)
    if not cue and purchase:
        return None
    match = _OFFER.fullmatch(text.strip())
    if not match or _PRIVATE.search(match["title"]):
        # A cue and a dollar sign alone do not identify an offer. Leave ordinary sentences to chat.
        # A purchase mixed with a separate offer still has to be split before either can be used.
        return ASK_ONE if (not match or purchase) and len(PRICE.findall(text)) > 1 else None
    if not 3 <= len(match["title"]) <= 60:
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
        return ASK_ONE if date_fragment(when) or PRICE.search(tail) or _PRIVATE.search(tail) else None
    if end < today.isoformat() or end > (today + timedelta(days=30)).isoformat():
        return "Please give a last day from today through the next 30 days."
    return {**fields, "end": end}


def product(title, products):
    """Only auto-link a unique, visible product. Never substitute a different size or variety."""
    words = title.casefold().split()
    matches = [p for p in products if words == str(p.get("name", "")).casefold().split()]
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


def screen(before, after, ops, undo, created_at=None):
    """Omit only the exact price token from prose screening. Leave every other field and neighbour intact."""
    old = [] if before is None else before
    new = [] if after is None else after
    if not isinstance(old, list) or not isinstance(new, list):
        raise TypeError("specials")
    added = [sp for sp in new if sp not in old and PRICE.fullmatch(sp["deal"])]
    removed = [sp for sp in old if sp not in new and PRICE.fullmatch(sp["deal"])]
    cleanup = any(op["op"] in ("specials.clear_expired", "specials.remove") for op in ops)
    if added or removed or (cleanup and any(PRICE.fullmatch(sp["deal"]) for sp in old)):
        if len(ops) != 1:
            raise ValueError("multiple operations")
        name, args = ops[0]["op"], ops[0].get("args") or {}

        def current(items):
            from hass.content_model import shop_today
            when = datetime.fromisoformat(created_at or "")
            if not when.tzinfo:
                raise ValueError("no clock")
            return [sp for sp in items if sp["end"] >= shop_today(when).isoformat()]

        if undo:
            # History and the release journal check the original live change id. Its inverse can remove
            # an appended row, restore a single row, or restore expired rows without editing the survivors.
            from hass.content_model import MAX_SPECIALS_STORED
            def restored(rows):
                return [sp for sp in new if sp in rows] == rows and not current([sp for sp in new if sp not in rows])
            inverse = (len(old) == len(new) + 1 and old[:-1] == new
                       or len(new) == len(old) + 1 and any(new[:i] + new[i+1:] == old for i in range(len(new)))
                       or restored(old)
                       or len(new) == MAX_SPECIALS_STORED and old and old[-1] not in new and restored(old[:-1]))
            if name != "history.revert" or set(args) != {"changeId"} or not inverse:
                raise ValueError("unbound undo")
        elif name == "specials.remove":
            if set(args) != {"id"} or new != [sp for sp in old if sp["id"] != args["id"]] or len(new) != len(old) - 1:
                raise ValueError("unbound removal")
        elif name == "specials.clear_expired":
            if args or new != current(old):
                raise ValueError("unbound expiry cleanup")
        elif name == "specials.add":
            from hass.content_model import MAX_SPECIALS_STORED
            kept = current(old) if len(old) == MAX_SPECIALS_STORED else old
            if (len(added) != 1 or new != kept + added
                    or any(args.get(k) != added[0].get(k) for k in ("title", "deal", "end", "product", "picture"))
                    or _PRIVATE.search(added[0]["title"])):
                raise ValueError("unbound weekly offer")
        else:
            raise ValueError("unbound price")

    def prose(items):
        return [{**sp, "deal": ""} if PRICE.fullmatch(sp["deal"]) else sp for sp in items]

    return prose(old), prose(new)
