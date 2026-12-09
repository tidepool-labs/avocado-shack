"""AGE-2036 (review RETURN at 80d08b0e and 42ad001a): the private-facts boundary for a model-filled listing.

It is independent of how the model labels the fields. The private numbers and supplier names come from the model's
private fields AND from the owner's own words: every number he wrote in a buying, stock or supplier clause, and every
other number of 10 or more he wrote that is not a size. The sale price is the one public number. A public text that
carries any of them (digits or words: "50", "fifty", "a hundred"), a supplier name, or a money word fails closed.
Pure functions; no state.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

ONES = {w: i for i, w in enumerate(("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
                                    "sixteen seventeen eighteen nineteen").split())}
TENS = {w: 10 * i for i, w in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()) if i >= 2}
SCALES = {"hundred": 100, "thousand": 1000}
BUYING = re.compile(r"\b(?:bought|buy|paid|pay|cost|costs|costing|purchased?|got|have|has|had|stock(?:ed)?|received|ordered|left|"
                    r"wholesale|wholesaler|supplier|vendor|distributor|inventory|cases?|boxes|on\s+hand|in\s+stock)\b", re.I)
SUPPLIER_CUE = re.compile(r"\b(from|supplier|vendor|distributor|wholesaler)\s+(?:is\s+)?(?:the\s+)?", re.I)
STOP = {"a", "an", "the", "each", "piece", "apiece", "them", "these", "those", "it", "per", "for", "and", "at", "to", "i", "we",
        "will", "sell", "selling", "dollar", "dollars", "bucks", "price", "cost", "of", "on", "in", "my", "our", "here", "there", "today"}
SIZE_AFTER = re.compile(r"\s*(?:%|oz\b|ounces?\b|lbs?\b|pounds?\b|g\b|grams?\b|kg\b|ml\b|l\b|liters?\b|litres?\b|fl\b|in\b(?=\s*(?:$|[^\sa-z]|x\b))|inch(?:es)?\b|"
                        r"ft\b|feet\b|cm\b|mm\b|ct\b|count\b|pack\b|pk\b|gal(?:lons?)?\b|quarts?\b|pints?\b|sq\b|ply\b)", re.I)
MONEY_TEXT = re.compile(r"[$€£¢]|\b(?:prices?|costs?|dollars?|bucks?|usd|cents?|paid|bought|wholesale|supplier)\b", re.I)  # stock words are not money; counts are caught as numbers


def _amount(value) -> str | None:
    try:
        return str(Decimal(value).quantize(Decimal("0.01")))
    except (InvalidOperation, ValueError, TypeError):
        return None


def numbers(text, skip_sizes=False, lone_one=False) -> set:
    """Every number written in ``text``, in digits or words ("50", "2.50", "fifty", "fifty-two", "a hundred", "a dozen"), as
    "N.NN" strings. ``skip_sizes``: a number followed by a size unit ("12 oz", "2%") is not counted."""
    out, low = set(), (text or "").lower()
    for m in re.finditer(r"(?<![\w.])(\d{1,7}(?:\.\d{1,2})?)(?![\d])", low):
        if skip_sizes and SIZE_AFTER.match(low, m.end()):
            continue
        if (a := _amount(m[1])) is not None:
            out.add(a)
    for segment in re.split(r"[,.;:!?()\n]+", low):
        _words(re.findall(r"[a-z]+", segment), out, lone_one)
    out.discard(None)
    return out


def _words(words, out, lone_one=False):
    """Number words of one punctuation-free segment ("two hundred fifty", "fifty-two", "a dozen") into ``out``."""
    value, current, any_word, said = 0, 0, False, []

    def flush():
        nonlocal value, current, any_word, said
        if any_word and (lone_one or said not in (["one"], ["zero"])):  # a lone "one" is prose ("one of our favourites"), except for a count
            out.add(_amount(value + current))
        value, current, any_word, said = 0, 0, False, []
    for i, w in enumerate(words):
        nxt = words[i + 1] if i + 1 < len(words) else ""
        if w in ONES or w in TENS or w in SCALES or w == "dozen":
            said.append(w)
        if w in ONES:
            current += ONES[w]
            any_word = True
        elif w in TENS:
            current += TENS[w]
            any_word = True
        elif w in SCALES:
            current = max(current, 1) * SCALES[w]
            if w == "thousand":
                value, current = value + current, 0
            any_word = True
        elif w == "dozen":
            current = max(current, 1) * 12
            any_word = True
        elif w in ("a", "an") and nxt in ("hundred", "thousand", "dozen"):
            continue
        elif w == "and" and any_word and (nxt in ONES or nxt in TENS):
            continue
        else:
            flush()
    flush()
    out.discard(None)
    return out


def clauses(text):
    # AGE-2149: a point or comma between digits is part of the number ("paid 1.25 each", "1,000"), never a clause break: the
    # break made "paid 1" a count of one, so "pull one from the box" in a description was refused as a private number.
    return [c for c in re.split(r"[;!?\n]+|(?<!\d)[.,]|[.,](?!\d)|\band\b|\bbut\b", text or "", flags=re.I) if c.strip()]


def private_numbers(owner_words, price, cost=None, qty=None) -> tuple:
    """(counts, amounts). Counts: the model's qty and every number in a buying/stock clause, a lone "one" included; they stay
    private even when one equals the sale price. Amounts: the cost and any other number of 10 or more he wrote that is not a
    size or the sale price."""
    counts = {_amount(qty) if qty is not None else None}
    amounts = {_amount(cost) if cost is not None else None}
    for clause in clauses(owner_words):
        if BUYING.search(clause):
            counts |= numbers(clause, skip_sizes=True, lone_one=True)
        else:
            amounts |= {n for n in numbers(clause, skip_sizes=True) if Decimal(n) >= 10 and n != _amount(price)}
    counts.discard(None)
    amounts.discard(None)
    return counts, amounts


def supplier_names(owner_words, supplier=None) -> set:
    names = {supplier.strip().casefold()} if isinstance(supplier, str) and supplier.strip() else set()
    for clause in clauses(owner_words):
        for m in SUPPLIER_CUE.finditer(clause):
            if m[1].lower() == "from" and not BUYING.search(clause):
                continue  # "turkey from the farm" names no supplier; "got these from Acme" does
            words = []
            for w in clause[m.end():].split()[:4]:
                bare = w.strip("'\"()").casefold()
                if not bare or bare in STOP or re.fullmatch(r"[\d$.,]+", bare):
                    break
                words.append(bare)
            if words and len(" ".join(words)) >= 3:
                names.add(" ".join(words))
    return names


def leak(public, owner_words, price, cost=None, qty=None, supplier=None) -> str | None:
    """Why ``public`` (the listing's public words) would carry a private fact, or None."""
    if MONEY_TEXT.search(public or ""):
        return "money words"
    counts, amounts = private_numbers(owner_words, price, cost, qty)
    if numbers(public, lone_one=True) & counts or numbers(public) & amounts:
        return "a private number"
    low = (public or "").casefold()
    if any(re.search(r"(?<!\w)" + re.escape(n) + r"(?!\w)", low) for n in supplier_names(owner_words, supplier)):
        return "the supplier"
    return None


ID_ARGS = {"id", "photo", "page", "product", "special", "changeId", "key", "available", "category"}


def op_text(ops) -> str:
    """The public words of a non-listing change: every text argument of its ops (ids and fixed choices left out)."""
    out = []
    for op in ops:
        for key, value in (op.get("args") or {}).items():
            if key in ID_ARGS:
                continue
            out += [v for v in (value if isinstance(value, list) else [value]) if isinstance(v, str)]
    return "\n".join(out)


def change_leak(ops, owner_words) -> str | None:
    """Any other change (a description edit, notice, FAQ, page words): a count from his buying/stock words or a supplier name
    in its public words fails closed too. Prices in public words are the live content gate's (protected sentences)."""
    public = op_text(ops)
    counts, _ = private_numbers(owner_words, None)
    if numbers(public, lone_one=True) & counts:
        return "a private number"
    low = public.casefold()
    if any(re.search(r"(?<!\w)" + re.escape(n) + r"(?!\w)", low) for n in supplier_names(owner_words)):
        return "the supplier"
    return None
