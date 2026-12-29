"""Independently bind proposed values to the owner's words."""

from decimal import Decimal
import re

CENT_LIMIT = 1_000_000
NUMBER = re.compile(r"(?<![\w$.,+/\-])(?P<currency>\$\s*)?(?P<value>[0-9]+(?:[.,][0-9]+)*)(?![\w/+-]|[.,]\d)")
PRICE_ACTION = re.compile(r"\b(?:set|change|make|update|bump(?:ed)?|raise|lower|drop|adjust|mark|reduce|increase|bring)\b"
                          r"|\bput\s+(?:the\s+)?price\b"
                          r"|^\s*(?:(?:please|can you|could you)\s+)?price\b", re.I)
UNSAFE = re.compile(r"\b(?:don['’]?t|do not|never|not|instead of|maybe|if|unless|or|between|tomorrow|percent|"
                    r"correction|corrected|later|tonight|next (?:week|month|year)|"
                    r"(?:on|this) (?:monday|tuesday|wednesday|thursday|friday|saturday|sunday))\b"
                    r"|[%€£¥₹]", re.I)
OTHER_PRICE = re.compile(r"^\s*(?:what|how much|is|do we|are we|check|compare)\b|\b(?:website|web\s+price|online)\b", re.I)
PRICE_TARGET = re.compile(r"(?:\b(?:to|at|new price(?:\s+is)?|should be)\s*[:=]?|[:=])\s*$", re.I)
PRICE_INFORMATION = re.compile(r"\b(?:current|existing|old|original|previous|was|cost|listed|says)\b", re.I)
SELL_PRICE_CUE = re.compile(r"\b(?:to|at|for|is|should be)\s*[:=]?\s*$", re.I)
RELATIVE = re.compile(r"\b(?:by|from|between|up to|at most|at least|no more than)\b", re.I)
NON_MONEY = re.compile(r"\s*(?:am|pm|oz|lbs?|kg|units?|cases?|packs?|cents?|%)\b", re.I)
BUY = re.compile(r"\b(?:bought|paid|spent|purchase[ds]?|picked up|got|ordered|cost(?:s| me)?|wholesale)\b", re.I)
PAID_AMOUNT = re.compile(r"(?:paid|spent|cost(?:s| me)?|wholesale)", re.I)
SELL = re.compile(r"\b(?:sell(?:ing)?(?:\s+price)?|retail(?:\s+price)?|price (?:it|them)|charge|"
                  r"put (?:it|them) out|list(?: it| them| price)?|offer)\b", re.I)
WRITTEN_MONEY = re.compile(r"\b(?:a|an|half)\s+(?:dollars?|bucks)\b", re.I)
PER_ITEM = re.compile(r"\b(?:(?:for\s+)?each|per)\s+(?:item|unit)\b", re.I)
DIGIT = re.compile(r"[0-9]")
WORD = re.compile(r"[^\W\d_]+")
PRICE_SUFFIX_WORDS = {"at", "copy", "dollar", "dollars", "each", "for", "in", "please", "practice", "register",
                      "the", "till"}
LEAD_WORDS = {"a", "and", "at", "hey", "hi", "i", "it", "please", "the", "them", "this", "we", "would", "you"}
MONEY_WORDS = LEAD_WORDS | {
    "are", "as", "be", "bucks", "can", "could", "dollar", "dollars", "each", "for", "is", "like", "now", "of", "should",
    "that", "then", "these", "to", "usd", "want", "will",
}
BUY_WORDS = MONEY_WORDS | {"item", "items", "on", "piece", "pieces", "price", "total", "unit", "units", "was"}


def mention(text, label):
    if not label:
        return None
    words = re.split(r"\s+", label.strip())
    return re.search(r"(?<![\w-])" + r"\s+".join(map(re.escape, words)) + r"(?![\w-])", text, re.I)


def cents(number):
    raw = number["value"]
    if re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,2})?", raw):
        value = int(Decimal(raw) * 100)
        if 0 < value <= CENT_LIMIT:
            return value
    return None


def price_change_amount(text, item_span, item_unit):
    outside_item = text[:item_span.start()] + " " * len(item_span[0]) + text[item_span.end():]
    numbers = list(NUMBER.finditer(outside_item))
    if (len(numbers) != 1 or not PRICE_ACTION.search(outside_item) or UNSAFE.search(outside_item)
            or OTHER_PRICE.search(outside_item) or RELATIVE.search(outside_item)
            or PRICE_INFORMATION.search(outside_item)):
        return None
    value = numbers[0]
    suffix = outside_item[value.end():]
    unit = re.match(r"\s*(?:per\s+|/\s*)([a-zA-Z]+)", suffix, re.I)
    if (unit and unit[1].casefold() != (item_unit or "").casefold()) or NON_MONEY.match(suffix):
        return None
    if set(WORD.findall((suffix[unit.end():] if unit else suffix).casefold())) - PRICE_SUFFIX_WORDS:
        return None
    bare_after_item = value.start() >= item_span.end() and not text[item_span.end():value.start()].strip()
    if not bare_after_item and not PRICE_TARGET.search(outside_item[:value.start()]):
        return None
    return cents(value)


def listing_values(text, title):
    """A seller cue pins the selling price; a buy clause pins private figures."""
    if UNSAFE.search(text):
        return None
    named = mention(text, title)
    if title and (not named or "$" in title or BUY.search(title) or SELL.search(title)):
        return None
    if named:
        text = text[:named.start()] + " " * len(named[0]) + text[named.end():]
    markers = sorted([(m.start(), m.end(), "buy") for m in BUY.finditer(text)]
                     + [(m.start(), m.end(), "sell") for m in SELL.finditer(text)])
    if (sum(role == "sell" for _, _, role in markers) != 1
            or set(WORD.findall(text[:markers[0][0]].casefold())) - LEAD_WORDS):
        return None
    values = {"buy": [], "sell": []}
    covered_digits = 0
    for i, (start, end, role) in enumerate(markers):
        stop = markers[i + 1][0] if i + 1 < len(markers) else len(text)
        clause = text[end:stop]
        numbers = list(NUMBER.finditer(clause))
        wording = NUMBER.sub(" ", clause)
        if role == "sell":
            wording = PER_ITEM.sub("each", wording)
        other_words = set(WORD.findall(wording.casefold()))
        # Unsupported quantities, currencies, schedules and corrections must be
        # clarified. The preview promises an ordinary price for one item.
        if (not numbers or other_words - (BUY_WORDS if role == "buy" else MONEY_WORDS)
                or {"each", "total"} <= other_words or WRITTEN_MONEY.search(clause)):
            return None
        covered_digits += sum(len(DIGIT.findall(part["value"])) for part in numbers)
        direct_cost = (role == "buy" and PAID_AMOUNT.fullmatch(text[start:end]) and numbers
                       and not re.search(r"\bfor\s*$", clause[:numbers[0].start()], re.I))
        values[role].extend((part, clause, bool(direct_cost and index == 0))
                            for index, part in enumerate(numbers))
    if len(values["sell"]) != 1 or covered_digits != len(DIGIT.findall(text)):
        return None
    sale, clause, _ = values["sell"][0]
    suffix = clause[sale.end():]
    if (NON_MONEY.match(suffix) or SELL_PRICE_CUE.search(suffix)
            or not (sale["currency"] or SELL_PRICE_CUE.search(clause[:sale.start()]) or PER_ITEM.search(suffix)
                    or re.match(r"\s*each\b", suffix, re.I))):
        return None
    price = cents(sale)
    if price is None or len(values["buy"]) > 2:
        return None
    quantity, cost = None, None
    for digit, clause, direct_cost in values["buy"]:
        prefix = clause[:digit.start()]
        if (direct_cost or digit["currency"] or "." in digit["value"] or re.search(r"\bat\s*$", prefix, re.I)
                or re.match(r"\s*(?:each|dollars?|bucks)\b", clause[digit.end():], re.I)
                or cost is None and re.search(r"\bfor\s*$", prefix, re.I)):
            if cost is not None:
                return None
            cost = cents(digit)
            if cost is None or NON_MONEY.match(clause[digit.end():]):
                return None
        elif re.fullmatch(r"[0-9]{1,6}", digit["value"]) and quantity is None:
            quantity = int(digit["value"])
        else:
            return None
    return quantity, cost, price
