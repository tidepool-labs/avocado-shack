"""Verify literal evidence, independently of the model's interpretation."""
from decimal import Decimal
import re

CENT_LIMIT = 1_000_000
PRIVACY = re.compile(
    r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|https?://"
    r"|\b(?:password|passkey|login|api[ _-]?key|token|secret)\s*(?:[:=]|\bis\b)\s*\S"
    r"|\bbearer\s+\S+|\bsk-[a-z0-9_-]{12,}\b|\beyJ[a-z0-9_-]+\.[a-z0-9_-]+\.[a-z0-9_-]+\b"
    r"|(?<!\d)(?:\+?1[ .-]?)?(?:\(\d{3}\)[ .-]?|\d{3}[ .-])\d{3}[ .-]\d{4}(?!\d)"
    r"|(?<![\w-])(?:\d[ -]?){13,19}(?![\w-])", re.I)
WORDS = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
         "fifteen sixteen seventeen eighteen nineteen").split()
NUMBERS = {word: i for i, word in enumerate(WORDS)}
NUMBERS.update(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10)))
NUMBER = r"(?:[0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?|\.[0-9]+)"
EACH = r"(?:each(?: (?:item|unit))?|for each(?: (?:item|unit))?|apiece|per (?:item|unit))"
# These boundaries prevent a quote from matching only part of a decimal,
# signed amount, fraction, SKU or longer amount in words.
AMOUNT_TOKEN = re.compile(r"(?<![\w])(?:\$?\s*" + NUMBER + r"|"
                          + "|".join(NUMBERS) + r"|hundred|thousand|dollars?|bucks?|cents?)\b", re.I)
RISKY_MATH = re.compile(r"[%€£¥₹+×÷=]|\b(?:minus|negative|plus|times|twice|double)\b"
                        r"|(?:\d|\$)\s*[-–−/]\s*(?:\d|\$)", re.I)
STOP = re.compile(
    r"\b(?:don['’]t|not|never|unless|if|maybe|between|tomorrow|tonight|later|next \w+|before|after|until"
    r"|monday|tuesday|wednesday|thursday|friday|saturday|sunday|starting|effective|scheduled"
    r"|january|february|march|april|may|june|july|august|september|october|november|december)\b", re.I)
REGISTER_CONFLICT = re.compile(
    r"\b(?:worth|currently|already|current price|old price|used to|online|website|whether"
    r"|should (?:i|we)|when|possibly|might)\b", re.I)
REGISTER_CHANGE = re.compile(
    r"\b(?:set|change|update|bump|raise|lower|adjust|mark|reduce|increase|drop|put|make)\b", re.I)
CORRECTION = re.compile(r"\b(?:actually|instead|scratch that|correction)\b", re.I)
MONEY_ROLE = re.compile(
    r"\b(?P<purchase>bought|buy|paid|purchas(?:e[ds]?|ing)|cost|wholesale|invoice|supplier|picked up|got)\b"
    r"|\b(?P<selling>sell(?:ing)?|retail|list|charge(?!\s+(?:me|us))|put (?:it|them) out)\b", re.I)
BARE_PRICE_WORDS = set("at for each please this that one make it now actually".split())
SELLING_LINK = set("at for it them these this one each a item price is should be of only".split())
REGISTER_LINK = set("to at down up the new register price is should be needs".split())
REGISTER_TAIL = set("each per for item unit the register till practice copy please now".split())
SELLING_TAIL = set("each per for item unit please now apiece retail".split())
PURCHASE_TAIL = set("it them at for each item unit items units pieces total of and a the cost was per".split())
RELATIVE_CHANGE = {"bump", "raise", "lower", "reduce", "increase", "drop"}
REQUEST_LEAD = {"hey", "hi", "please", "can", "could", "will", "would", "you", "we", "let's", "go", "ahead",
                "in", "the", "practice", "copy", "register", "actually", "instead", "correction"}
CORRECTION_WORDS = BARE_PRICE_WORDS | {"instead", "scratch", "correction", "sorry", "no"}
REGISTER_OBJECT = {"of", "on", "for", "sku", "item", "till", "it", "this", "that"}
CLAUSE = re.compile(r"[,;\n]|[.!?]\s+")


def mention(text, label):
    if not label or not label.strip():
        return None
    words = re.split(r"\s+", label.strip())
    return re.search(r"(?<![\w-])" + r"\s+".join(map(re.escape, words)) + r"(?![\w-])", text, re.I)


def integer(raw):
    if re.fullmatch(r"[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,7}", raw):
        return int(raw.replace(",", ""))
    words = raw.replace("-", " ").split()
    total = group = 0
    for word in words:
        if word in {"a", "an"} and not group:
            group = 1
        elif word == "and" and (group or total):
            continue
        elif word == "hundred" and 1 <= group <= 9:
            group *= 100
        elif word == "thousand" and group and not total:
            total, group = group * 1000, 0
        elif word in NUMBERS and (not group % 100 or 20 <= group % 100 <= 90
                                    and not group % 10 and NUMBERS[word] < 10):
            group += NUMBERS[word]
        else:
            return None
    return total + group if words else None


def money_value(raw):
    if re.fullmatch(r"\$?\s*" + NUMBER + r"(?: (?:dollars?|bucks?))?", raw):
        digits = raw.removeprefix("$").strip().split()[0].replace(",", "")
        if len(digits) <= 10 and len(digits.partition(".")[2]) <= 2:
            return int(Decimal(digits) * 100)
    match = re.fullmatch(r"(?:(.+?) (?:dollars?|bucks?))(?: (?:and )?(.+?) cents?)?", raw)
    if match:
        dollars = integer(match[1])
        coins = integer(match[2]) if match[2] else 0
        return dollars * 100 + coins if dollars is not None and coins is not None and coins < 100 else None
    if raw.endswith((" cents", " cent")):
        return integer(raw.rsplit(" ", 1)[0])
    if raw in {"a buck", "one buck"}:
        return 100
    dollars, separator, fraction = raw.partition(" point ")
    if separator and (dollars := integer(dollars)) is not None:
        digits = [NUMBERS.get(word) for word in fraction.split()]
        if 1 <= len(digits) <= 2 and all(digit is not None and digit <= 9 for digit in digits):
            return dollars * 100 + (digits[0] * 10 + digits[1] if len(digits) == 2 else digits[0] * 10)
    dollars, _, fractional = raw.partition(" ")
    if dollars in NUMBERS and 20 <= (coins := integer(fractional) or 0) <= 99:
        if NUMBERS[dollars] < 10:
            return NUMBERS[dollars] * 100 + coins
    dollars = integer(raw)
    return dollars * 100 if dollars is not None else None


def evidence(text, entry, *, kind, unit=None):
    """Match one unambiguous quote and parse its value without the model."""
    if entry is None:
        return None
    quote, expected = entry
    span = mention(text, quote)
    if not span or mention(text[span.end():], quote):
        return None
    raw = " ".join(span[0].casefold().split())
    value = money_value(raw) if kind == "money" else integer(raw)
    tail = text[span.end():]
    prefix = text[:span.start()]
    if (value != expected or prefix.endswith(("$", "+", "-", "/", "−"))
            or re.search(r"\d[.,]\s*$", prefix)
            or re.match(r"[.,]\d|[/%€£¥₹]|\s+cents?\b", tail, re.I)):
        return None
    if measure := re.match(r"\s+(?:per\s+|/\s*)([a-z]+)", tail, re.I):
        if not re.match(r"\s+" + EACH + r"\b", tail, re.I) and measure[1].casefold() != (unit or "").casefold():
            return None
    if raw.startswith("$") and kind != "money":
        return None
    return span


def redact_quotes(text, spans):
    residue = list(text)
    for span in spans:
        if span:
            residue[span.start():span.end()] = " " * len(span[0])
    return "".join(residue)


def without_quotes(text, spans):
    return re.sub(r"\b(?:each|one) (?:item|jar|bottle|bag|pack|bar|piece)\b|\b(?:each|this|that) one\b",
                  " ", redact_quotes(text, spans), flags=re.I)


def uncovered(remainder):
    return bool(AMOUNT_TOKEN.search(remainder) or RISKY_MATH.search(remainder) or STOP.search(remainder))


def words(text):
    return set(re.findall(r"\w+(?:'\w+)?", text.casefold().replace("’", "'")))


def register_change(text, price, item_spans, unit, pending):
    """Require a direct request or an unambiguous correction of a pending price."""
    owner_words = redact_quotes(text, item_spans)
    suffix = words(owner_words[price.end():])
    if not suffix <= (REGISTER_TAIL | words(unit or "")):
        return False
    preceding_items = [span for span in item_spans if span.end() <= price.start()]
    link = words(owner_words[preceding_items[-1].end() if preceding_items else 0:price.start()])
    if preceding_items and not link <= REGISTER_LINK:
        return False
    remainder = without_quotes(text, [price, *item_spans])
    if REGISTER_CONFLICT.search(remainder) or uncovered(remainder):
        return False
    preceding = set()
    for clause in CLAUSE.split(remainder):
        if cue := REGISTER_CHANGE.search(clause):
            prefix = words(clause[:cue.start()])
            rest = words(clause[cue.end():])
            if (prefix <= REQUEST_LEAD and preceding <= (REQUEST_LEAD | CORRECTION_WORDS)
                    and (cue[0].casefold() not in RELATIVE_CHANGE or link & {"to", "at"})
                    and rest <= (REQUEST_LEAD | REGISTER_OBJECT | REGISTER_LINK | REGISTER_TAIL | words(unit or ""))):
                return True
        preceding.update(words(clause))
    return bool(pending and CORRECTION.search(remainder) and words(remainder) <= CORRECTION_WORDS)


def money_role(text, span):
    """Recognize adjacent role evidence so a quoted purchase cannot be used as retail."""
    role = None
    clause = CLAUSE.split(text[:span.start()])[-1]
    for cue in MONEY_ROLE.finditer(clause):
        role = cue.lastgroup
        if role == "selling" and not words(clause[cue.end():]) <= SELLING_LINK:
            role = "unverified"
    suffix = re.match(r"\s+(retail|wholesale|(?:purchase )?cost)\b", text[span.end():], re.I)
    if suffix:
        return "selling" if suffix[1].casefold() == "retail" else "purchase"
    return role


def selling_amount(text, price, remainder, waiting, purchases):
    role = money_role(text, price)
    if role is None:
        return (words(remainder) <= BARE_PRICE_WORDS
                or waiting and CORRECTION.search(remainder) and words(remainder) <= CORRECTION_WORDS)
    if role != "selling":
        return False
    start = price.end()
    purchase_text = redact_quotes(text, purchases)
    breaks = [split.span() for split in CLAUSE.finditer(purchase_text, start)]
    for end, next_start in [*breaks, (len(text), len(text))]:
        clause = text[start:end]
        if not words(clause) <= SELLING_TAIL:
            cue = MONEY_ROLE.search(clause)
            if (not cue or cue.lastgroup != "purchase" or words(clause[:cue.start()]) - {"and", "we", "i", "also"}
                    or not words(purchase_text[start + cue.end():end]) <= PURCHASE_TAIL
                    or not any(span and start + cue.end() <= span.start() < span.end() <= end
                               for span in purchases)):
                return False
        start = next_start
    return True
