"""Independently bind proposed values to the owner's words."""

from decimal import Decimal
import re

CENT_LIMIT = 1_000_000
NUMBER = re.compile(r"(?<![\w$.,+/\-])(?P<currency>\$\s*)?(?P<value>[0-9]+(?:[.,][0-9]+)*)(?![\w/+-]|[.,]\d)")
PRICE_ACTION = re.compile(r"\b(?:set|change|make|update|bump(?:ed)?|raise|lower|drop|adjust|mark|reduce|increase|bring)\b"
                          r"|\bput\s+(?:the\s+)?price\b"
                          r"|^\s*(?:(?:please|can you|could you)\s+)?price\b", re.I)
UNSAFE = re.compile(r"\b(?:don['’]?t|do not|never|not|instead of|maybe|if|unless|or|between|tomorrow|percent)\b|%", re.I)
OTHER_PRICE = re.compile(r"^\s*(?:what|how much|is|do we|are we|check|compare)\b|\b(?:website|web\s+price|online)\b", re.I)
PRICE_CUE = re.compile(r"(?:\b(?:to|at|for|price|priced)\s*[:=]?|[:=])\s*$", re.I)
RELATIVE = re.compile(r"\b(?:by|from|between|up to|at most|at least|no more than)\b", re.I)
NON_MONEY = re.compile(r"\s*(?:am|pm|oz|lbs?|kg|units?|cases?|packs?|cents?|%)\b", re.I)
BUY = re.compile(r"\b(?:bought|paid|spent|purchase[ds]?|picked up|got|ordered|cost(?:s| me)?|wholesale)\b", re.I)
SELL = re.compile(r"\b(?:sell(?:ing)?(?:\s+price)?|retail(?:\s+price)?|price(?: it| them)?|charge|put (?:it|them) out|list(?: it| them)?|offer)\b", re.I)
CLAUSE = re.compile(r"[;!?\n]|,(?!\d)|\.(?!\d)")
DIGIT = re.compile(r"[0-9]")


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
            or OTHER_PRICE.search(outside_item) or RELATIVE.search(outside_item)):
        return None
    value = numbers[0]
    suffix = outside_item[value.end():]
    unit = re.match(r"\s*(?:per\s+|/\s*)([a-zA-Z]+)", suffix, re.I)
    if (unit and unit[1].casefold() != (item_unit or "").casefold()) or NON_MONEY.match(suffix):
        return None
    bare_after_item = value.start() >= item_span.end() and not text[item_span.end():value.start()].strip()
    if not bare_after_item and not PRICE_CUE.search(outside_item[:value.start()]):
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
    values = {"buy": [], "sell": []}
    covered_digits = 0
    for i, (_, end, role) in enumerate(markers):
        stop = markers[i + 1][0] if i + 1 < len(markers) else len(text)
        clause = CLAUSE.split(text[end:stop], maxsplit=1)[0]
        numbers = list(NUMBER.finditer(clause))
        covered_digits += sum(len(DIGIT.findall(part["value"])) for part in numbers)
        values[role].extend((part, clause) for part in numbers)
    if len(values["sell"]) != 1 or covered_digits != len(DIGIT.findall(text)):
        return None
    sale, clause = values["sell"][0]
    price = None if NON_MONEY.match(clause[sale.end():]) else cents(sale)
    if price is None or len(values["buy"]) > 2:
        return None
    quantity, cost = None, None
    for digit, clause in values["buy"]:
        prefix = clause[:digit.start()]
        if (digit["currency"] or "." in digit["value"] or re.search(r"\bat\s*$", prefix, re.I)
                or re.match(r"\s*(?:each|per)\b", clause[digit.end():], re.I)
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
