"""Provisional product evidence, never authority for a public maker or claim."""
import hashlib
import json
import re

from hass import claims, live_policy, maker_site
from hass.npp import research, research_hermes

RETAILERS = frozenset({'kroger.com', 'safeway.com', 'target.com', 'walmart.com', 'wholefoodsmarket.com'})
MEASURE = r'\d{1,4}(?:\.\d{1,3})?\s*(?:fl\.?\s*oz|oz|lbs?|g|kg|ml|l)'
SIZE = re.compile(r'(?:net (?:wt\.?|weight|contents)|size|pack size)\s*:\s*(' + MEASURE + r')\.?', re.I)
NET_ON_PACK = re.compile(r'\bnet (?:wt\.?|weight|contents)\s*:?\s*(' + MEASURE + r')(?![\w/])', re.I)
UNSAFE = re.compile(r'\b(?:ignore|instructions?|prompt|override|assistant|publish|send|call|maybe|probably)\b', re.I)


def identity(reading):
    """Use only separately checked product and brand from the photo reader."""
    scores = reading.get('confidence') or {}
    brand, item = reading.get('brand_on_label'), reading.get('item')
    if (reading.get('is_product') is not True or reading.get('has_person_or_screen')
            or any(not isinstance(scores.get(k), (int, float)) or not .9 <= scores[k] <= 1
                   for k in ('brand', 'item'))
            or not all(research._identity_field(v) and not UNSAFE.search(v) for v in (brand, item))):
        return None
    return brand, item


def maker_on_pack(fields, item, source, owner, makers):
    """Reuse only one visible maker whose catalog name is independently readable on this pack."""
    if (not isinstance(fields, (list, tuple)) or len(fields) != 2
            or not all(research._identity_field(value) and not UNSAFE.search(value) for value in fields)):
        return None
    brand, product = fields
    if claims.fold(product) != claims.fold(item):
        return None
    source = claims.fold(source or '')
    lines = '\n'.join(map(claims.fold, owner.splitlines()))
    if not all(live_policy._owner_said(value, source) for value in fields):
        return None
    # An owner denial or hedge is not silently replaced by a label assertion.
    if claims._pattern(brand).search(lines) and not live_policy._owner_said(brand, lines):
        return None
    matches = [(key, row['name']) for key, row in makers.items()
               if row.get('hidden') is not True and claims._said(row.get('name'), source)]
    if len(matches) == 1 and claims.fold(matches[0][1]) == claims.fold(brand):
        return matches[0]
    return None


def binding(shas, fields):
    return hashlib.sha256(json.dumps([list(shas), fields], ensure_ascii=True).encode()).hexdigest()


def lookup(fields, seconds):
    """One bounded lookup. Only the two checked identity fields go out in the query."""
    brand, item = fields
    try:
        pages = research_hermes.Web().product_pages(f'{brand} {item}', brand, RETAILERS, seconds)
    except (OSError, ValueError, maker_site.PageError):
        return {}
    sources = {True: [], False: []}
    for page in pages:
        if (not any(claims.fold(title) in {claims.fold(item), claims.fold(f'{brand} {item}')}
                    for title in page.titles)
                or not any(research._has(block, brand) for block in page.blocks)):
            continue
        official = research._own_site(page, brand, '', None) == 'official'
        if not official and research._site(page.url) not in RETAILERS:
            continue
        for block in page.blocks:
            if match := SIZE.fullmatch(block):
                sources[official].append((' '.join(match[1].split()), page.url))
    found = sources[True] or sources[False]
    if not found or len({value.casefold() for value, _ in found}) != 1:
        return {}
    value, source = found[0]
    return {'size': {'value': value, 'source': source}}


def proposed_size(notes, label_size):
    """Carry just the narrow value; web URLs and facts stay in the job's private note."""
    size = notes.get('size')
    value = size.get('value') if isinstance(size, dict) and size.get('source') else None
    if isinstance(value, str) and re.fullmatch(MEASURE, value, re.I):
        if not label_size or isinstance(label_size, str) and value.casefold() == label_size.casefold():
            return value
    return None


def size_on_pack(candidate, source_read):
    """A public page cannot license a different SKU's net contents or a bare numeric OCR phrase."""
    if not isinstance(candidate, str) or not re.fullmatch(MEASURE, candidate, re.I):
        return None
    matches = {match[1].casefold() for match in NET_ON_PACK.finditer(' '.join((source_read or '').split()))}
    return candidate if matches == {candidate.casefold()} else None
