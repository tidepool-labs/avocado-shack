"""Local-only finance provenance and number screens. Never serialize scan results in receipts."""
from dataclasses import dataclass, field
from decimal import Decimal
import re
import unicodedata

from hass.content_model import valid_selling_price
from hass.skills import item_intake as intake

_WORD = '(?:' + '|'.join((*intake.ONES, *intake.TENS)) + ')'
_NUMBER = re.compile(
    rf'half(?:[ -]+a)?[ -]+dozen|(?:{_WORD}[ -]+|a )?\bdozen\b|'
    rf'\d{{1,3}}(?:,\d{{3}})+(?:\.\d+)?|\d+(?:\.\d+)?|'
    rf'\b{_WORD}(?:[ -]+{_WORD})?\b', re.I)
_MONEY = re.compile(r'[$¢€£¥]|\b(?:cents?|dollars?|bucks?|usd)\b|(?<!\d)\d+\.\d{2}(?!\d)', re.I)
_UNCLEAR = re.compile(r'\b(?:or|maybe|about|around|roughly|approximately)\b', re.I)
_UNPLACED = re.compile(r'\b(?:half|halves|quarters?|couple|hundred|thousand|million|billion|trillion|point|grand|score|gross|pair)\b', re.I)
# A picture read is OCR of a printed label: its "Half & Half" ampersand also comes back as a guillemet (golden case 3
# reads "Half » Half" on the polished card). Only picture_problem accepts these marks, and only as the one character
# between the two halves; a slash, a math sign or a loose "half" still fails closed.
_OCR_HALF_AND_HALF = re.compile(r'(?<!\w)half\s*[»«]\s*half(?!\w)', re.I)


def _normalization_changes_numbers(text, normalized):
    """NFKC can shift offsets (ligatures, "™" -> "TM"), so permits are never carried through it. It is harmless only when
    it changes no number reading: no single character normalizes into a numeral (superscript, circled or fullwidth
    digit) and the normalized text reads the same amounts, unplaced number words and hedges as the original. It is
    read twice: as NFKC gives it, and with each expanded symbol set apart ("ﬁve™" is "five TM", not "fiveTM")."""
    if any(c != (n := unicodedata.normalize('NFKC', c)) and any(d.isnumeric() for d in n) for c in text):
        return True
    spaced = ''.join(f' {n} ' if n != c and not unicodedata.category(c).startswith('L') else n
                     for c in text for n in (unicodedata.normalize('NFKC', c),))

    def reading(value):
        return ([x.amounts for x in values(value)], [m[0].lower() for m in _UNPLACED.finditer(value)],
                [m[0].lower() for m in _UNCLEAR.finditer(value)])
    return reading(normalized) != reading(text) or reading(spaced) != reading(text)


@dataclass(frozen=True)
class Number:
    start: int
    end: int
    amounts: frozenset
    digits: bool


def values(text, *, finance_clause=False):
    """Read numbers with offsets; outside a finance clause, also screen ambiguous component readings."""
    found = []
    for m in _NUMBER.finditer(text):
        amounts: set[int | Decimal]
        token = m[0].lower()
        digits = token[0].isdecimal()
        if digits:
            amounts = {Decimal(token.replace(',', ''))}
        elif token.endswith('dozen'):
            count, _ = intake._parse_qty(token) or (None, None)
            amounts = {Decimal(str(count))} if count is not None else set()
        elif (number := intake._word_number(token)) is not None:
            amounts = {number}
        else:
            left, right = (intake._word_number(w) for w in re.split('[ -]+', token))
            amounts = set() if left is None or right is None else {left, right}
            if left is not None and right is not None and left < 10 and right >= 10:
                if finance_clause:
                    amounts.clear()  # a single shorthand money value, not independent quantities
                amounts.update({left * 100 + right, Decimal(left) + Decimal(right) / 100})
        found.append(Number(*m.span(), frozenset(amounts), digits))
    return tuple(found)


def problem(text, private=(), *, permitted=(), digits_allowed=False, idioms=()):
    """Return a fixed reason, never the detected text or amount. Permits and extra `idioms` are exact character ranges
    of `text` (picture_problem passes its OCR spellings of "Half & Half" as idioms)."""
    normalized = unicodedata.normalize('NFKC', text)
    if _MONEY.search(normalized):
        return 'money'
    # Do not transfer character offsets through normalization (ligatures etc.): it may only differ where it changes no
    # number reading. "™" next to a printed digit is no longer refused; a superscript, fullwidth or ligature-hidden
    # number still is.
    if normalized != text and _normalization_changes_numbers(text, normalized):
        return 'number-unclear'
    numbers = values(text)
    idioms = (*idioms, *(m.span() for m in intake.HALF_AND_HALF.finditer(text)))
    if ((numbers and _UNCLEAR.search(text)) or any(not n.amounts for n in numbers)
            or any(not any(a <= m.start() < b for a, b in (*idioms, *((n.start, n.end) for n in numbers)))
                   for m in _UNPLACED.finditer(text))
            or any(c.isnumeric() and not c.isdecimal() for c in text)):
        return 'number-unclear'
    for n in numbers:
        if any(a <= n.start and n.end <= b for a, b in permitted):
            continue
        if n.amounts.intersection(private):
            return 'private-number'
        if n.digits and not digits_allowed:
            return 'unsupported-number'
    return None


def literal_spans(text, literals):
    """Exact normalized OCR phrases, never a substring of another token."""
    return tuple(m.span() for value in literals if value for m in re.finditer(
        r'(?<!\w)' + re.escape(value) + r'(?!\w)', text, re.I))


def picture_problem(read, source_read, label_words, private=()):
    """Unchanged label tokens can be public; a sticker or unreadable picture cannot qualify."""
    if not isinstance(read, str) or not isinstance(source_read, str):
        return 'picture-unreadable'
    read, source_read = (' '.join(text.split()) for text in (read, source_read))
    confirmed = [' '.join(word.split()) for word in label_words if isinstance(word, str)
                 and literal_spans(source_read, [' '.join(word.split())])]
    return problem(read, private, permitted=literal_spans(read, confirmed), digits_allowed=True,
                   idioms=tuple(m.span() for m in _OCR_HALF_AND_HALF.finditer(read)))


@dataclass(frozen=True)
class Finance:
    public_words: str = field(repr=False)
    selling_price: str | None = None
    price_span: tuple[int, int] | None = None
    private: frozenset = field(default=frozenset(), repr=False)
    has_cost: bool = False
    has_qty: bool = False
    # The owner's one unambiguous typed cost and count, labelled (has_cost/has_qty without a value = mentioned but not established), for his private intake record only (never public text).
    cost: str | None = field(default=None, repr=False)
    qty: int | None = field(default=None, repr=False)


_BASIS = re.compile(r'(?:(?:/\s*|\s+(?:per|a)\s+)([a-z]+)|\s+(each|apiece|items?|lbs?|pounds?|baskets?))$', re.I)
_COST_CUE = re.compile(r'\b(?:bought|purchased|paid|costs?|wholesale)\b', re.I)
_SPOKEN_MONEY = re.compile(r'(costs?|sell(?:ing)?)\s+([a-z -]+?)(?:\s+(each|per (?:lb|pound)))?', re.I)


_QTY_CUE = re.compile(r'\b(?:bought|got|have|purchased|qty|quantity|stock)\b', re.I)
_MONEY_AMOUNT = re.compile(
    rf'[$¢€£¥]\s*\d[\d,.]*|\d[\d,.]*\s*(?:cents?|dollars?|bucks?|usd)\b|'
    rf'\b(?:{_WORD}[ -]+)?{_WORD}\s+(?:cents?|dollars?|bucks?)\b', re.I)


_PAID_CUE = re.compile(r'\b(?:paid|costs?|wholesale)\b', re.I)
_FOR_AMOUNT = re.compile(r'(?:\b(?:for|at)\b|@)(.*)', re.I)


def _names_cost(part):
    """The clause talks about what the owner paid, with an amount or a word, whether or not it can be read.

    paid/cost/wholesale plus any number name a cost. "bought"/"purchased" also name how many, so on their own
    ("bought 5") they are a count only; they name a cost only beside money or an amount after "for"/"at".
    """
    if not _COST_CUE.search(part):
        return False
    if _PAID_CUE.search(part):
        return bool(_MONEY_AMOUNT.search(part) or _MONEY.search(part) or values(part))
    return bool(_MONEY_AMOUNT.search(part) or _MONEY.search(part)
                or ((after := _FOR_AMOUNT.search(part)) and values(after[1])))


def _names_qty(part):
    """The clause talks about how many he has, whether or not the count can be read (money amounts are not counts)."""
    rest = _MONEY_AMOUNT.sub(' ', part)
    return bool(_QTY_CUE.search(rest) or re.search(r'\bin\s+stock\b', rest, re.I)) and bool(values(rest))


_COUNT_TAIL = re.compile(r'\s+(?:in stock|of them|of these|on hand)$', re.I)
_COUNT_PREFIX = re.compile(r'(?:got|have|qty|quantity|stock)\s*:?\s+(.+)', re.I)
# The shared intake parser accepts units of measure for other callers; the NPP till count is unitless.
_MEASURE_UNITS = frozenset({'lb', 'oz', 'kg', 'g', 'gallon'})  # canonical measured units from intake
_PACKAGE_MEASURE = re.compile(
    rf'(\d+(?:[.,/]\d+)*(?:\s+\d+/\d+)?|(?:{_WORD}[ -]+)?{_WORD}|half(?:\s+a)?|an?)\s*'
    r'(?:fl\.?\s*oz|fluid\s+ounces?|lbs?|pounds?|oz|ounces?|mg|g|kg|(?:milli|kilo)?grams?|'
    r'ml|cl|dl|l|(?:milli|centi|deci)?lit(?:er|re)s?|gallons?|gal|quarts?|qt|pints?|pt|cups?)', re.I)


def count_answer(text):
    """A whole-turn reply to the count question ("12", "twelve", "12 jars", "12 in stock") as a Finance holding only
    that private count and no public words; None when the turn is anything else (it then goes the ordinary way)."""
    if _MONEY.search(text) or _UNCLEAR.search(text):
        return None
    core = _COUNT_TAIL.sub('', text.strip().rstrip('.!').strip())
    if '.' not in core and intake._parse_count(core) == 0:  # an explicit "0" / "zero (jars)": none in stock
        leading = intake._lead(intake._clean(core).lower())
        if leading is None or intake.UNIT_WORDS.get(leading[1]) in _MEASURE_UNITS:
            return None  # the shared parser also allows zero in a unit of measure
        return Finance('', has_qty=True, qty=0)  # 0 is not a distinctive number to screen out of public text
    got = intake._parse_qty(core)
    if not got or got[1] in _MEASURE_UNITS or type(got[0]) is not int or not 0 < got[0] <= 100000:
        return None
    return Finance('', private=frozenset({got[0]}), has_qty=True, qty=got[0])


def finance(caption, *, answer_unit=None, local_answers=None):
    """Keep private numbers local. A verified local fallback may add safety tokens, not establish a price span.

    For a direct reply to a price question, `answer_unit` is the already resolved each/per-lb basis.
    A numeric amount must still be present in that reply and readable by the real money parser.
    """
    _, parsed = intake.caption_answers(caption)
    extra = intake.commerce_answers(local_answers)
    costs = {a['cost'] for a in (parsed, extra) if 'cost' in a}
    typed_costs = {parsed['cost']} if 'cost' in parsed else set()
    typed_counts, measured_counts, measure_tokens = set(), set(), set()
    if 'qty' in parsed:
        (measured_counts if parsed.get('qty_unit') in _MEASURE_UNITS else typed_counts).add(parsed['qty'])
    reader_counts = {extra['qty']} if 'qty' in extra else set()
    prices, public_parts = [], []
    cost_said = qty_said = False  # a clause named the field, whether or not it could be read
    cost_unclear = qty_unclear = False  # a clause named the field but gave no one value for it
    for start, end, clause in intake.caption_spans(caption):
        part = clause.strip().rstrip('.!').strip()
        remainder, atoms = intake.caption_answers(part)
        if not atoms and (spoken := _SPOKEN_MONEY.fullmatch(part)):
            # Whole spoken dollars only, and only after a typed finance cue.
            # Add the currency locally for the same complete-value parser.
            cue, words, explicit_unit = spoken.groups()
            cost = cue.lower().startswith('cost')
            if (cost or explicit_unit) and (amount := intake._parse_money(words + ' dollars')):
                atoms['cost' if cost else 'price'] = amount
                remainder = ''
        quantity = _COUNT_PREFIX.fullmatch(part)
        if quantity:
            count = intake._parse_qty(quantity[1])
            if count and type(count[0]) is int and 0 <= count[0] <= 100000:
                atoms['qty'], atoms['qty_unit'] = count
                remainder = ''
        measured = 'qty' in atoms and atoms.get('qty_unit') in _MEASURE_UNITS
        if measured:
            measured_counts.add(atoms.pop('qty'))
        if measure := _PACKAGE_MEASURE.fullmatch(_COUNT_TAIL.sub('', quantity[1] if quantity else part)):
            measured, remainder = True, ''
            numbers = values(measure[1])
            amounts = {n for v in numbers for n in v.amounts}
            measure_tokens.update(amounts)
            if len(numbers) == 1 and len(amounts) == 1:
                measured_counts.update(amounts)
        names_cost, names_qty = _names_cost(part), _names_qty(part)
        cost_said, qty_said = cost_said or names_cost or 'cost' in atoms, qty_said or names_qty or 'qty' in atoms
        cost_unclear = cost_unclear or (names_cost and 'cost' not in atoms)
        qty_unclear = qty_unclear or (names_qty and 'qty' not in atoms and not measured)
        if 'cost' in atoms:
            costs.add(atoms['cost'])
            typed_costs.add(atoms['cost'])
        if 'qty' in atoms:
            typed_counts.add(atoms['qty'])
        priced = re.sub(r'\s+retail$', '', part, flags=re.I) if part.startswith('$') else part
        basis = _BASIS.search(priced)
        unit = answer_unit
        if basis:
            stated = (basis[1] or basis[2]).lower()
            unit = 'each' if stated == 'apiece' else {'item': 'each', 'pound': 'per lb'}.get(intake._parse_sold_by(stated) or '')
        amount = atoms.get('price')
        if start == 0 and end == len(caption) and answer_unit and not ({'price', 'cost'} & atoms.keys()):
            direct = part[:basis.start()].strip() if basis else part
            if found := intake._parse_money(direct):
                amount, remainder = found, ''
                if 'qty' not in extra:
                    typed_counts.clear()  # the entire turn is a direct answer to the price question
        if amount and unit in {'each', 'per lb'} and 'cost' not in atoms and not intake.unresolved_finance(remainder):
            prices.append((f'{amount} {unit}', (start, end)))
        if remainder:
            public_parts.append(remainder)

    # Reader and measurement numbers still screen public output. A reader repeating a typed measurement
    # does not conflict with a separate piece count; other mismatches fail closed as before.
    counts = typed_counts | (reader_counts - measured_counts)
    private = ({n for cost in costs for n in (Decimal(cost), Decimal(cost) * 100)}
               | typed_counts | reader_counts | measured_counts | measure_tokens)
    public = '; '.join(public_parts)
    unresolved = intake.unresolved_finance(public)
    if unresolved:
        # Unparsed finance is never a public span, even on reader failure.
        private.update(n for part in public_parts if intake.unresolved_finance(part)
                       for v in values(part, finance_clause=bool(_COST_CUE.search(part))) for n in v.amounts)
    price, span = prices[0] if len(prices) == 1 and not unresolved else (None, None)
    if price is None or not valid_selling_price(price) or (parsed.get('price') is not None and not price.startswith(parsed['price'] + ' ')):
        price, span = None, None
    # Labelled only when the owner's own words give exactly one value, no other clause of his leaves that field
    # unresolved, and no reader value disagrees with it.
    cost = next(iter(typed_costs)) if len(typed_costs) == 1 and costs == typed_costs and not cost_unclear else None
    qty = next(iter(typed_counts)) if len(typed_counts) == 1 and counts == typed_counts and not qty_unclear else None
    return Finance(intake.without_unresolved_finance(public), price, span, frozenset(private),
                   bool(costs) or cost_said, bool(counts) or qty_said, cost=cost, qty=qty)
