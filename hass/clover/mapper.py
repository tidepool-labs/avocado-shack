"""HASS-CLOVER-1: the Clover item <-> Hass site product mapper, money in cents, and exact matching.

Pure functions, no I/O. Clover is the source of truth for price and stock; the site never shows either. A Clover item is read through a
whitelist (`parse_item`): fields not named here (cost, tax rates, modifiers, employee or customer data) are dropped on the way in.

Money is integer cents everywhere; a float never touches a price. Stock is a Decimal (Clover stock may be fractional for weighed items).

Matching (design question 2): all stored item IDs first, then the SKU recorded in a link whose ID is missing, then the exact name
(letter case, spacing and curly apostrophes ignored; nothing else) for unlinked products. Writes never use anything looser;
`suggest` is the looser read-only helper behind "Did you mean ...?".
"""
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from hass import voice
from hass.content_model import SELLING_PRICE_RE

CATEGORIES = ("fruit", "vegetables", "dairy", "eggs", "meat", "pantry", "drinks", "bread", "flowers", "general")  # hass.content_model.CATEGORIES
AVAILABILITY = ("yes", "limited", "no")                                                                # hass.content_model.AVAILABILITY
PRICE_TYPES = ("FIXED", "VARIABLE", "PER_UNIT")
MAX_PRICE_CENTS = 100_000          # $1,000.00: a typo guard (a misread number), changed in config, not a business rule
MAX_NAME = 100


class MapError(ValueError):
    """Bad input to the mapper. The message is plain words for the owner and never carries foreign text."""


# ---------------------------------------------------------------------------------------------------------- money
_MONEY = re.compile(r"\$?\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?")


def cents_from_text(text, max_cents=MAX_PRICE_CENTS):
    """'12.50', '$12.5', '12', '1,234.50' -> cents. More than two decimals, a sign, zero or a value above `max_cents` is refused."""
    m = _MONEY.fullmatch(text.strip()) if isinstance(text, str) else None
    if not m:
        raise MapError("I could not read that as a price. Say it like 12.50.")
    cents = int(m.group(1).replace(",", "")) * 100 + int((m.group(2) or "0").ljust(2, "0"))
    if cents <= 0:
        raise MapError("A price has to be more than $0.00.")
    if cents > max_cents:
        raise MapError(f"{format_money(cents)} looks too high for one item. Check the number and send it again.")
    return cents


def format_money(cents):
    if type(cents) is not int or cents < 0:
        raise MapError("not a price in cents")
    return f"${cents // 100:,}.{cents % 100:02d}"


def parse_selling_price(text):
    """Website sellingPrice -> (integer cents, Clover unit name or None)."""
    if not isinstance(text, str) or SELLING_PRICE_RE.fullmatch(text) is None:
        raise MapError("I could not read that as a price. Use a price like 12.50 each or 8.00 per lb.")
    amount = text.split(" ", 1)[0]
    return int(amount.replace(".", "")), "lb" if text.endswith(" per lb") else None


def pct_change(old_cents, new_cents):
    """Percentage change as a Decimal rounded half-up to one decimal place, by integer arithmetic (no floats)."""
    if type(old_cents) is not int or old_cents <= 0:
        raise MapError("there is no earlier price to compare with")
    return (Decimal(new_cents - old_cents) * 100 / Decimal(old_cents)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def format_quantity(q):
    """12, 12.5 (never 12.0, never an exponent)."""
    return format(Decimal(q).quantize(Decimal("0.001")).normalize(), "f")


# ---------------------------------------------------------------------------------------------------------- names
def norm_name(text):
    """The comparison form of a name: NFKC, curly quotes straightened, case folded, spaces collapsed. Accents stay significant."""
    t = unicodedata.normalize("NFKC", text or "").replace("\u2019", "'").replace("\u2018", "'").replace("\u02bc", "'")
    return " ".join(t.casefold().split())


def clean_name(text):
    """A name Hass may send to Clover: 1 to MAX_NAME characters, one line (line breaks and tabs become one space), no markup, no invisible characters."""
    t = " ".join((text or "").split()) if isinstance(text, str) else ""
    if not t or len(t) > MAX_NAME:
        raise MapError(f"An item name has to be 1 to {MAX_NAME} characters.")
    if re.search(r"[<>{}\\]", t) or any(unicodedata.category(c).startswith(("C", "Z")) and c != " " for c in t):
        raise MapError("An item name cannot contain markup or hidden characters.")
    return t


def barcode(text):
    """A retail barcode as the till keeps it: 8, 12 or 13 digits with a right check digit, else "". A UPC read in its EAN-13 form loses
    the extra leading zero."""
    t = text.strip() if isinstance(text, str) else ""
    if not re.fullmatch(r"[0-9]{8}|[0-9]{12,13}", t) or sum(int(c) * (3 if n % 2 else 1) for n, c in enumerate(reversed(t))) % 10:
        return ""
    return t[1:] if len(t) == 13 and t[0] == "0" else t


# ---------------------------------------------------------------------------------------------------------- items
@dataclass(frozen=True)
class CloverItem:
    id: str
    name: str
    sku: str                    # "" when none
    code: str                   # barcode (UPC/EAN); Hass fills an empty one from an approved list (batch.py), never replaces one
    price_cents: "int | None"   # None for a VARIABLE-price item
    price_type: str
    unit_name: str              # "" unless PER_UNIT
    categories: tuple           # names
    tags: tuple                 # names
    stock: "Decimal | None"     # None = Clover keeps no count for this item
    stock_modified: "int | None"
    hidden: bool
    available: bool
    modified_time: int          # ms since the epoch
    auto_manage: bool = False   # AGE-2237: Clover turns `available` on/off by stock when true; a take-off saves it and turns it off
    cost_cents: "int | None" = field(default=None, repr=False)   # what the shop pays: the owner's chat only; never printed, cached or sent to a model
    selling_known: bool = False  # the till itself named its price type, and the unit when sold by one: `price_type` may be a default, which proves nothing
    category_ids: "tuple | None" = None   # every category link by id; None when the till's answer left them out or was not whole: no proof of "none"
    tag_ids: "tuple | None" = None   # every label by id, with the same rule
    removal_flags_known: bool = False  # display defaults and the read-only cache cannot prove a removal or its undo


def _text(raw, key, limit=200):
    v = raw.get(key)
    return v.strip()[:limit] if isinstance(v, str) else ""


def _names(raw, key):
    block = raw.get(key)
    els = block.get("elements") if isinstance(block, dict) else None
    return tuple(sorted({_text(e, "name", 100) for e in els if isinstance(e, dict) and _text(e, "name", 100)})) if isinstance(els, list) else ()


def whole_list(block):
    """The elements of a list inside another record, or None when it may not be all of them. Clover cuts such a list off after 100 without a
    word and it can't be paged (https://docs.clover.com/docs/paginating-elements); any field but `elements` and `href` could say there is more."""
    els = block.get("elements") if isinstance(block, dict) and set(block) <= {"elements", "href"} else None
    return els if isinstance(els, list) and len(els) < 100 else None


def _links(raw, key):
    els = whole_list(raw.get(key))
    if els is None or not all(isinstance(e, dict) and isinstance(e.get("id"), str) and e["id"] and _text(e, "name", 100) for e in els):
        return None
    return tuple(sorted(e["id"] for e in els))


def _int(raw, key):
    v = raw.get(key)
    return v if type(v) is int and v >= 0 else None


def _decimal(v):
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        return None
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def parse_item(raw):
    """A Clover item object -> CloverItem, by whitelist. Raises MapError when it has no usable id or name."""
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9]{1,32}", raw["id"]) or not _text(raw, "name"):
        raise MapError("I couldn't read that item from the till, so nothing was changed.")
    price_type = raw.get("priceType")
    if price_type not in PRICE_TYPES:
        price_type = "FIXED"
    stock_obj = raw.get("itemStock") if isinstance(raw.get("itemStock"), dict) else None
    return CloverItem(
        id=raw["id"], name=_text(raw, "name"), sku=_text(raw, "sku", 64), code=_text(raw, "code", 64),
        price_cents=None if price_type == "VARIABLE" else _int(raw, "price"), price_type=price_type,
        unit_name=_text(raw, "unitName", 30) if price_type == "PER_UNIT" else "",
        categories=_names(raw, "categories"), tags=_names(raw, "tags"),
        stock=_decimal(stock_obj.get("quantity")) if stock_obj else None,
        stock_modified=_int(stock_obj, "modifiedTime") if stock_obj else None,
        hidden=raw.get("hidden") is True, available=raw.get("available") is not False,
        modified_time=_int(raw, "modifiedTime") or 0, auto_manage=raw.get("autoManage") is True, cost_cents=_int(raw, "cost"),
        selling_known=raw.get("priceType") in PRICE_TYPES and (price_type != "PER_UNIT" or bool(_text(raw, "unitName", 30))),
        category_ids=_links(raw, "categories"), tag_ids=_links(raw, "tags"),
        removal_flags_known=all(type(raw.get(k)) is bool for k in ("hidden", "available", "autoManage")))


def parse_items(elements):
    """(items, skipped): skipped counts malformed elements; one bad row never hides the rest."""
    items, skipped = [], 0
    for raw in elements:
        try:
            items.append(parse_item(raw))
        except MapError:
            skipped += 1
    return items, skipped


def parse_categories(elements):
    """[(id, name)] of the till's categories, or of its labels; one without a usable id or name is left out."""
    return [(raw["id"], _text(raw, "name", 100)) for raw in elements
            if isinstance(raw.get("id"), str) and re.fullmatch(r"[A-Za-z0-9]{1,32}", raw["id"]) and _text(raw, "name", 100)]


# ---------------------------------------------------------------------------------------------------------- site side
@dataclass(frozen=True)
class SiteProduct:
    id: str
    name: str
    brand: str
    producer_key: "str | None"
    category: str
    description: str
    availability: "str | None"   # yes | limited | no | None (no word on the card)
    status: str                  # active | hidden | held


def parse_site_product(record):
    """A hass/content product record -> SiteProduct. The record has no price, SKU or count, by the content model's design."""
    if not isinstance(record, dict) or not isinstance(record.get("id"), str) or not isinstance(record.get("name"), str):
        raise MapError("not a site product")
    word = record.get("available")
    return SiteProduct(record["id"], record["name"], str(record.get("brand") or ""), record.get("producerKey"),
                       str(record.get("category") or ""), str(record.get("description") or ""),
                       word if word in AVAILABILITY else None, str(record.get("status") or "active"))


def availability_hint(item, low_threshold):
    """The site word the till's count suggests, or None. A hint only: the site word changes only through an approved draft."""
    if item.hidden:
        return None
    if not item.available:
        return "no"
    if item.stock is None:
        return None
    return "no" if item.stock <= 0 else "limited" if item.stock <= low_threshold else "yes"


def clover_category(site_category, category_map):
    """Hass category word -> the Clover category name in `category_map` ({'pantry': 'Pantry'}), or None when not mapped."""
    return category_map.get(site_category) if site_category in CATEGORIES else None


def site_category(item, category_map):
    """The Hass category word for a Clover item (first mapped Clover category wins, in name order), or None."""
    reverse = {norm_name(v): k for k, v in category_map.items()}
    return next((reverse[norm_name(c)] for c in item.categories if norm_name(c) in reverse), None)


def create_payload(name, price_cents, sku, hidden=False):
    """The body of POST /items for a new item. Cents are integers; FIXED price; tax and everything else are the till's defaults.
    `hidden=True` (G08) adds the item hidden from the register: nobody sees it until an owner says `show <name> on the till`."""
    if type(price_cents) is not int or price_cents <= 0:
        raise MapError("not a price in cents")
    return {"name": clean_name(name), "price": price_cents, "priceType": "FIXED", "sku": sku, "hidden": hidden is True}


# ---------------------------------------------------------------------------------------------------------- matching
@dataclass(frozen=True)
class Pair:
    product_id: str
    item_id: str
    how: str          # link | sku | name


@dataclass(frozen=True)
class Matches:
    pairs: tuple
    ambiguous: tuple      # (product_id, (item_id, ...)) several till items share the exact name
    broken_links: tuple   # product ids whose stored link cannot claim an item
    site_only: tuple      # product ids with no till item
    clover_only: tuple    # item ids with no site product


def resolve_links(items, links):
    """Resolve stored links to {product id: Pair}. Reserve all extant IDs before trying any missing ID by its sole casefolded SKU.
    Within each pass product ID order breaks ties. A duplicate claim on an extant ID cannot fall back to SKU."""
    ids, by_sku = set(), {}
    for i in items:
        ids.add(i.id)
        if i.sku:
            by_sku.setdefault(i.sku.casefold(), []).append(i.id)
    ordered = sorted(links)
    found, held, missing = {}, set(), []
    for pid in ordered:
        link = links[pid]
        if not isinstance(link, dict):
            continue
        cid = link.get("cloverId")
        if cid is None or cid not in ids:
            missing.append(pid)
        elif cid not in held:
            found[pid] = Pair(pid, cid, "link")
            held.add(cid)
    for pid in missing:
        same = by_sku.get(str(links[pid].get("sku", "")).casefold(), [])
        if len(same) == 1 and same[0] not in held:
            found[pid] = Pair(pid, same[0], "sku")
            held.add(same[0])
    return {pid: found[pid] for pid in ordered if pid in found}


def match(products, items, links=None):
    """Pair site products with till items. `links` is the private table {product_id: {"cloverId": id, "sku": sku}}.
    Resolve stored links before exact names. A name pairs only when one product and one unclaimed item hold it."""
    links = links or {}
    names = {}
    for i in items:
        names.setdefault(norm_name(i.name), []).append(i)
    product_names = {}
    for p in products:
        product_names.setdefault(norm_name(p.name), []).append(p)
    ordered = sorted(products, key=lambda x: x.id)
    # Every stored link is resolved, as links.holders does: a product not given here still holds its item.
    resolved = resolve_links(items, links)
    pairs, ambiguous = [resolved[p.id] for p in ordered if p.id in resolved], []
    broken = [p.id for p in ordered if links.get(p.id) and p.id not in resolved]
    claimed = {pair.item_id for pair in resolved.values()}
    # Exact names only for products with no stored link, among the items no link claimed.
    for p in ordered:
        if links.get(p.id):
            continue
        hits = [i for i in names.get(norm_name(p.name), []) if i.id not in claimed]
        if len(hits) == 1 and len(product_names[norm_name(p.name)]) == 1:
            pairs.append(Pair(p.id, hits[0].id, "name"))
            claimed.add(hits[0].id)
        elif hits:
            ambiguous.append((p.id, tuple(sorted(i.id for i in hits))))
    paired = {x.product_id for x in pairs}
    skip = paired | {pid for pid, _ in ambiguous} | set(broken)
    return Matches(tuple(pairs), tuple(ambiguous), tuple(broken), tuple(sorted(p.id for p in products if p.id not in skip)),
                   tuple(sorted(i.id for i in items if i.id not in claimed)))


class NotExact(MapError):
    """A write could not name exactly one till item. `candidates` are items to offer by SKU; nothing is guessed."""

    def __init__(self, reply, candidates=()):
        super().__init__(reply)
        self.candidates = tuple(candidates)


def ambiguous_reply(items):
    skus = [voice.quote(i.sku) for i in items[:5] if i.sku]
    missing = any(not i.sku for i in items[:5])
    return ("More than one item in the till is called that. Which one? "
            + ("Send its SKU: " + ", ".join(skus) + ". " if skus else "")
            + ("At least one has no SKU yet. " if missing else "")).rstrip()


def resolve_exact(query, items):
    """The one till item an owner phrase names, for a WRITE: an exact SKU (any visibility), else an exact name among visible items.
    Raises NotExact otherwise, listing at most five items by SKU."""
    q = norm_name(query)
    by_sku = [i for i in items if i.sku and i.sku.casefold() == q]
    if len(by_sku) == 1:
        return by_sku[0]
    hits = by_sku or [i for i in items if norm_name(i.name) == q and not i.hidden]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise NotExact(ambiguous_reply(hits), hits[:5])
    raise NotExact("I can't find an item with exactly that name in the till. I only change an exact match.",
                   suggest(query, items))


def _forms(word):
    """The word and its plausible singular/plural forms (suggestions only; never used for exact matching)."""
    forms = {word}
    if len(word) > 3 and word.endswith("ies"):
        forms.add(word[:-3] + "y")
    if len(word) > 3 and word.endswith("es"):
        forms.add(word[:-2])
    if len(word) > 2 and word.endswith("s"):
        forms.add(word[:-1])
    if word.endswith("y"):
        forms.add(word[:-1] + "ies")
    forms.update((word + "s", word + "es"))
    return forms


def suggest(query, items, limit=5):
    """Read-only 'Did you mean' help: visible items whose name holds every word of the query, in its singular or plural form.
    Never used to pick a write target."""
    words = [_forms(w) for w in norm_name(query).split()]
    if not words or limit <= 0:
        return ()
    return tuple(sorted((i for i in items if not i.hidden and all(any(f in norm_name(i.name) for f in fs) for fs in words)),
                        key=lambda i: i.name)[:limit])
