"""HASS-CLOVER-1: draft builders for every Clover write. A builder only BUILDS a draft; nothing here sends anything.

A draft says in plain words the exact change (item, SKU, price, count), carries the exact Clover calls it would make, what the item looked like
before and will look like after (the journal record, so `undo` can restore it), and the stale-check values for the moment of approval. It needs
the owner's `yes <code>` bound to the asker, like a site change (the conversation layer owns codes, expiry and binding; `render` only adds
the line that names the code). Taking an item off the till is reversible. An explicit permanent delete is separate and has no undo.
Hass has no checkout, payment, refund, discount or order call.

Rules the builders enforce (design question 4): a daily cap on changes (undo exempt), every price move needs just one owner yes, prices are whole cents above zero and under the configured ceiling, counts are non-negative and bounded, a changed item must still
be the one the draft was made from (`is_stale`), and an undo refuses to overwrite a value that changed after the draft.
"""
import hashlib
import json
import re
from dataclasses import dataclass
from dataclasses import replace
from decimal import Decimal, InvalidOperation, localcontext
from types import SimpleNamespace

from hass import voice
from hass.clover import sku as skumod
from hass.clover.mapper import (CATEGORIES, MapError, clean_name, create_payload, format_money, format_quantity, norm_name, pct_change,
                                site_category)
from hass.clover.mapper import parse_selling_price

DATA_CLASS = "finance-local"   # prices and counts: local code only; no cloud model ever sees a draft or a Clover answer
KINDS = ("create_item", "set_price", "set_stock", "set_sku", "set_hidden", "take_off", "delete_item", "set_unit", "set_cost")
SITE_WORDS = {"yes": "Available today", "limited": "Limited", "no": "Sold out"}


class DraftRefused(MapError):
    """The change cannot be drafted. The message is the plain reply to the owner; nothing was prepared."""


@dataclass(frozen=True)
class Draft:
    kind: str
    item_id: "str | None"          # None until a create has run
    label: str                     # the item as the owner knows it
    lines: tuple                   # plain-words description of the exact change
    before: dict                   # journal: values before ({} for a create)
    after: dict                    # journal: values after
    requests: tuple                # the exact Clover calls: {"method", "path", "json"}; {newItemId} is filled from the create's answer
    base: dict                     # stale check: the item's modifiedTime and stock modifiedTime when the draft was made
    second_confirmation: bool = False
    warnings: tuple = ()
    site_ops: tuple = ()           # typed ops for the EXISTING site path ({"op": "product.set_availability", ...}); never a price or a count
    undo_of: "str | None" = None   # change_id of the draft this one reverses

    def core(self):
        return {"kind": self.kind, "item_id": self.item_id, "before": self.before, "after": self.after, "requests": list(self.requests),
                "base": self.base, "second_confirmation": self.second_confirmation, "site_ops": list(self.site_ops), "undo_of": self.undo_of}

    @property
    def draft_hash(self):
        return hashlib.sha256(json.dumps(self.core(), sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()

    @property
    def change_id(self):
        return "clv-" + self.draft_hash[:12]

    def to_dict(self):
        return {**self.core(), "label": self.label, "lines": list(self.lines), "warnings": list(self.warnings), "data_class": DATA_CLASS,
                "change_id": self.change_id, "draft_hash": self.draft_hash}

    def render(self, code):
        """The owner-facing text: the change, any warnings, and the one line that names the code."""
        out = list(self.lines) + [f"Note: {w}" for w in self.warnings] + ([same_second(self.kind)] if same_second(self.kind) else [])
        out.append(f"Reply yes {code} to do this, or no {code} to drop it. Nothing changes until you say yes.")
        return "\n".join(out)


# ---------------------------------------------------------------------------------------------------------- shared helpers
def _label(item):
    return f"{voice.quote(item.name)} (SKU {voice.quote(item.sku)})" if item.sku else f"{voice.quote(item.name)} (no SKU yet)"


def _base(item):
    return {"modifiedTime": item.modified_time, "stockModifiedTime": item.stock_modified}


def same_second(kind):
    """The one round trip Clover leaves open (CLOVER.md, "Stale check at apply"), as the owner reads it in the preview of this kind and of its
    undo; None for a kind it does not touch. Clover takes a count as a whole number of its own, never as "12 more", so a sale can get lost."""
    if kind == "set_stock":
        return "If one is sold, or its count is changed in Clover, in the very second I write, that is missing from the count."
    return "If somebody changes the same thing on this item in Clover in the very second I write, theirs is replaced." if kind in _OWN or kind == "take_off" else None


# What a change that leaves the count alone reads and writes. A sale moves only the stock's own time, so for these kinds it is no edit: a busy
# item's price could otherwise never be approved, or undone, once one was sold. An edit in Clover moves the item's time.
_OWN = {"set_price": lambda i: {"price": i.price_cents}, "set_sku": lambda i: {"sku": i.sku}, "set_hidden": lambda i: {"hidden": i.hidden},
        "set_unit": lambda i: _unit_values(i), "set_cost": lambda i: {"cost": i.cost_cents}}   # None: the till did not say; that equals no value we showed


def _touched(kind, base, item):
    """The item was changed since `base` was read, as far as this kind of change cares."""
    now = _base(item)
    return base.get("modifiedTime") != now["modifiedTime"] if kind in _OWN else base != now


def is_stale(draft, fresh_item):
    """True when the till item changed after the draft was made (price, SKU, hidden; the count too, where the change is about it): approval must not apply it.
    A create has no item to compare; its guard is the live SKU check (`CloverClient.find_by_sku`) right before the call."""
    if draft.kind == "create_item":
        return False
    if fresh_item is None or _touched(draft.kind, draft.base, fresh_item):
        return True
    if draft.kind in _OWN and _OWN[draft.kind](fresh_item) != draft.before:
        return True
    # A missing or unchanged modification time is not proof that a removal is still the one previewed.
    if draft.kind in ("delete_item", "take_off") and not fresh_item.removal_flags_known:
        return True
    if draft.kind == "delete_item":
        return not fresh_item.hidden or draft.before != _delete_snapshot(fresh_item)
    if draft.kind == "take_off":
        return _flags(fresh_item) != {**TAKEN_OFF, **draft.before}
    return False


def _gate(config, writes_today):
    if writes_today >= config.daily_write_cap:
        raise DraftRefused(f"I have already made {writes_today} changes to the till today, which is my daily limit. Nothing was changed. "
                           "The count starts again at midnight Pacific.")


def _per(item):
    return f" per {voice.quote(item.unit_name)}" if item.price_type == "PER_UNIT" and item.unit_name else " each"


_PLAIN_COUNT = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)", re.ASCII)


def _qty(value, item, config):
    """A typed count -> Decimal, or DraftRefused. Whole numbers, except weighed (PER_UNIT) items, which allow three decimals."""
    try:
        q = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation:
        raise DraftRefused("I could not read that as a count. Send a number like 12.") from None
    if isinstance(value, str) and q.is_finite() and not _PLAIN_COUNT.fullmatch(value.strip()):   # '1_0', '1e1', '1e100', '-1e1', Arabic-Indic digits: Decimal reads them, a count must not; read the text BEFORE any bound
        raise DraftRefused("I could not read that as a count. Send a number like 12.")
    if not q.is_finite() or q < 0:
        raise DraftRefused("A count cannot be less than 0.")
    if q > config.max_stock:
        try:
            with localcontext():  # display must not change the caller's decimal flags
                shown = f"{format_quantity(q)} "
        except InvalidOperation:  # too large to display: refuse without echoing it
            shown = "That count "
        raise DraftRefused(f"{shown}looks too high for one item. Check the number and send it again.")
    if q == 0:
        q = Decimal(0)   # '-0' is 0: lines, journal and undo all say 0
    if item.price_type != "PER_UNIT" and q != q.to_integral():
        raise DraftRefused(f"{voice.quote(item.name)} is counted in whole items, so {format_quantity(q)} is not a count I can set.")
    if q != q.quantize(Decimal("0.001")):
        raise DraftRefused("I keep counts to three decimal places at most.")
    return q


def _site_op(site_product, after, config):
    """The one site availability change that goes with a count, or None. The site never shows a count: only the word Sold out, Limited or Available.
    In 'limited' mode the word is exactly the one the stock sync publishes (hass.stock_site word()), including for a product that has no word yet."""
    if site_product is None or site_product.status != "active":
        return None
    if config.site_stock_words == "limited":
        word = "no" if after <= 0 else "limited" if after <= config.low_stock_threshold else "yes"
        return None if site_product.availability == word else word   # a product with no word gets the sync's word too (limited or yes), not nothing
    if after == 0 and site_product.availability != "no":
        return "no"
    if after > 0 and site_product.availability == "no":
        return "yes"
    return None


def _number(q):
    return int(q) if q == q.to_integral() else float(q)


# ---------------------------------------------------------------------------------------------------------- the five builders
def build_create_item(name, price_cents, category, items, config, *, categories=(), writes_today=0, hidden=False):
    """'new item: Sunshine olive oil, 12.50, pantry' -> a draft to add a till item with a fresh SKU. `categories` is [(clover_id, name)].
    `hidden=True` ('new hidden item: ...', G08): the item is added hidden from the register - nobody sees it until the owner says
    `show <name> on the till`; the draft's undo then has nothing to take off (nothing is ever deleted)."""
    _gate(config, writes_today)
    name = clean_name(name)
    if category is not None and category not in CATEGORIES:
        raise DraftRefused("I know these categories: " + ", ".join(CATEGORIES) + ". Which one is it?")
    if type(price_cents) is not int or not 0 < price_cents <= config.max_price_cents:
        raise DraftRefused(f"A price has to be between $0.01 and {format_money(config.max_price_cents)}.")
    try:
        sku = skumod.generate_sku(name, category, items)
    except skumod.DuplicateItem as dup:
        have = dup.item
        raise DraftRefused(f"{voice.quote(have.name)} is already in the till" + (f" (SKU {voice.quote(have.sku)})" if have.sku else "")
                           + ". Did you mean to change its price or its count?") from None
    wanted = config.category_map.get(category) if category else None
    cat_id = next((cid for cid, cname in categories if wanted and norm_name(cname) == norm_name(wanted)), None)
    warnings = []
    if category and cat_id is None:
        warnings.append(f"the till has no category called {voice.quote(wanted or category)}, so the item is added with no category")
    payload = create_payload(name, price_cents, sku, hidden)
    requests = [{"method": "POST", "path": "/items", "json": payload}]
    if cat_id:
        requests.append({"method": "POST", "path": "/category_items",
                         "json": {"elements": [{"category": {"id": cat_id}, "item": {"id": "{newItemId}"}}]}})
    shown_name = voice.quote(name)
    register = (f"  On the register: hidden (nobody sees it until you say show {shown_name} on the till; its SKU still names it)",) if hidden else ()
    lines = ("Did you mean to add this to the till?",
             f"  Item: {shown_name}",
             f"  SKU: {sku} (made up by me, the next free number)",
             f"  Price: {format_money(price_cents)} each",
             f"  Category: {voice.quote(wanted) if cat_id else 'none'}",
             "  Count: not counted yet (say 'received 12 " + shown_name + "' to start counting)",
             "  Tax: your till's usual setting; I set none",
             *register,
             "Nothing goes on the website.")
    return Draft("create_item", None, name, lines, {}, {"name": name, "sku": sku, "price": price_cents, "hidden": hidden is True},
                 tuple(requests), {}, warnings=tuple(warnings))


def build_create_counted(name, price_text, category, quantity, items, config, *, categories=(), writes_today=0):
    """Draft a new item and its first count for a single bundle approval."""
    try:
        cents, unit = parse_selling_price(price_text)
    except MapError as exc:
        raise DraftRefused(str(exc)) from None
    create = build_create_item(name, cents, category, items, config, categories=categories, writes_today=writes_today)
    first, *category_requests = create.requests
    price_basis = {"priceType": "PER_UNIT", "unitName": unit} if unit else {}
    if price_basis:
        first = {**first, "json": {**first["json"], **price_basis}}
    item = SimpleNamespace(name=create.label, price_type=first["json"]["priceType"], unit_name=unit)
    count = _qty(quantity, item, config)
    stock = format_quantity(count)
    headline, item_line, sku_line, _, category_line, *_ = create.lines
    lines = (headline, item_line, sku_line, f"  Price: {format_money(cents)}{_per(item)}", category_line,
             f"  Count: {stock}", "  On the register: showing")
    # The bundle removes this placeholder from the first step and builds a literal-ID stock draft after creation.
    stock_request = {"method": "PUT", "path": "/item_stocks/{newItemId}", "json": {"quantity": _number(count)}}
    return replace(create, lines=lines, after={**create.after, **price_basis, "stock": stock},
                   requests=(first, *category_requests, stock_request))


def build_set_price(item, new_cents, config, *, writes_today=0):
    """'change price of X to 14.00'. Refuses a variable-price item, no change or a bad number; one owner yes for any price move."""
    _gate(config, writes_today)
    if item.price_type == "VARIABLE" or item.price_cents is None:
        raise DraftRefused(f"{voice.quote(item.name)} is priced at the register each time, so there is no price for me to change.")
    if type(new_cents) is not int or not 0 < new_cents <= config.max_price_cents:
        raise DraftRefused(f"A price has to be between $0.01 and {format_money(config.max_price_cents)}.")
    if new_cents == item.price_cents:
        raise DraftRefused(f"{voice.quote(item.name)} is already {format_money(item.price_cents)}. Nothing to change.")
    pct = pct_change(item.price_cents, new_cents)
    big = abs(new_cents - item.price_cents) * 100 > config.price_confirm_pct * item.price_cents   # exact integer test, not the rounded percentage
    warnings = [f"that is a {abs(pct)}% {'increase' if pct > 0 else 'decrease'}"] if big else []
    if item.hidden:
        warnings.append("this item is hidden on the till")
    lines = (f"Change the price of {_label(item)}?",
             f"  Price: {format_money(item.price_cents)} -> {format_money(new_cents)}{_per(item)} ({'+' if pct > 0 else ''}{pct}%)")
    return Draft("set_price", item.id, item.name, lines, {"price": item.price_cents}, {"price": new_cents},
                 ({"method": "POST", "path": f"/items/{item.id}", "json": {"price": new_cents}},), _base(item),
                 warnings=tuple(warnings))


def _cost_draft(item, new_cents, headline, *, warnings=(), undo_of=None):
    before = item.cost_cents   # Clover keeps 0 for "never filled in"
    if before is None:   # not said, or not a whole number of cents: nothing to show him now and nothing to put back later
        raise DraftRefused(f"The till didn't tell me what {voice.quote(item.name)} costs you now, so nothing was prepared. Please look at it in Clover.")

    def said(cents):
        return f"{format_money(cents)}{_per(item)}" if cents else "not filled in"
    return Draft("set_cost", item.id, item.name, (headline, f"  Your cost: {said(before)} -> {said(new_cents)}",
                 "  The price at the register stays as it is. Your cost never goes on the website."),
                 {"cost": before}, {"cost": new_cents},
                 ({"method": "POST", "path": f"/items/{item.id}", "json": {"cost": new_cents}},), _base(item), warnings=tuple(warnings), undo_of=undo_of)


def build_set_cost(item, new_cents, config, *, writes_today=0):
    """'X costs us 6.20': what the shop pays for one (or one pound), for margins. Never the price."""
    _gate(config, writes_today)
    if type(new_cents) is not int or not 0 < new_cents <= config.max_price_cents:
        raise DraftRefused(f"A cost has to be between $0.01 and {format_money(config.max_price_cents)}.")
    if new_cents == item.cost_cents:
        raise DraftRefused(f"The till already has {format_money(new_cents)} as your cost for {voice.quote(item.name)}. Nothing to change.")
    warnings = [f"you sell it for {format_money(item.price_cents)}, so you would earn nothing on it"] if item.price_cents and new_cents >= item.price_cents else []
    return _cost_draft(item, new_cents, f"Change what {_label(item)} costs you?", warnings=warnings)


def _unit_values(item):
    """How the till sells it. A price type or unit the till did not name is None: it equals no value we ever sent or showed."""
    return {"price": item.price_cents, "priceType": item.price_type if item.selling_known else None, "unitName": item.unit_name}


def _unit_request(item, after):
    """One call with the whole way of selling: a price without its unit, or the other way round, would ring up wrong in between. A price typed
    at the register has no price to send, and a unit goes along only with a price by weight."""
    body = {k: v for k, v in after.items() if not (k == "price" and v is None or k == "unitName" and after["priceType"] != "PER_UNIT")}
    return ({"method": "POST", "path": f"/items/{item.id}", "json": body},)


def sold_as(v):
    """How the register sells it, in plain words, from the journal's values (_unit_values)."""
    if v["priceType"] == "VARIABLE" or v["price"] is None:
        return "at a price typed at the register"
    return format_money(v["price"]) + (f" per {voice.quote(v['unitName'] or 'unit')}" if v["priceType"] == "PER_UNIT" else " each")


def _unit_draft(item, after, headline, *, warnings=(), undo_of=None):
    before = _unit_values(item)
    return Draft("set_unit", item.id, item.name, (headline, f"  Now: {sold_as(before)}", f"  After: {sold_as(after)}"), before, after,
                 _unit_request(item, after), _base(item), warnings=tuple(warnings), undo_of=undo_of)


def build_set_unit(item, new_cents, unit, config, *, writes_today=0):
    """'sell X by the pound at 3.99' (`unit` "lb") or 'sell X each at 3.99' (None). Already sold that way: only the price changes,
    and it still goes out with its unit, so a unit changed in between can't make it a price for something else."""
    if not item.selling_known:   # nothing to put back later
        raise DraftRefused(f"I couldn't check how the till sells {voice.quote(item.name)} now, so nothing was prepared. Please look at it in Clover.")
    after = {"price": new_cents, "priceType": "PER_UNIT" if unit else "FIXED", "unitName": unit or ""}
    if (item.price_type, item.unit_name) == (after["priceType"], after["unitName"]):
        price = build_set_price(item, new_cents, config, writes_today=writes_today)
        return replace(price, kind="set_unit", before=_unit_values(item), after=after, requests=_unit_request(item, after))
    _gate(config, writes_today)
    if type(new_cents) is not int or not 0 < new_cents <= config.max_price_cents:
        raise DraftRefused(f"A price has to be between $0.01 and {format_money(config.max_price_cents)}.")
    warnings = []
    if item.stock is not None:
        warnings.append(f"the count stays {format_quantity(item.stock)}, and from then on it means {'pounds' if unit else 'single items'}")
    if item.hidden:
        warnings.append("this item is hidden on the till")
    return _unit_draft(item, after, f"Change how {_label(item)} is sold?", warnings=warnings)


CLEAR = "clear"   # _site_restore's answer for "the product had no word before": the undo takes the word off (product.clear_availability)
UNKNOWN_SITE = ("I can't tell what the website said before that change, so I can't undo it safely. Nothing was changed. "
                "Tell me the count you want, and the website word if it needs one.")


def _site_restore(entry, site_product):
    """What puts the site back EXACTLY as it was before `entry`: a word from SITE_WORDS, CLEAR when the product had no word (the undo takes
    the word off; it never invents 'Available today'), or None for no site change. The journal (`before`/`after` "site") names the product
    and both words; the site is restored only while the product still shows the word that draft set, so a newer site change is never
    overwritten. A journal that does not say what the site showed raises DraftRefused: an undo that cannot restore it does not run."""
    mine = (entry.get("before") or {}).get("site"), (entry.get("after") or {}).get("site")
    if not all(isinstance(x, dict) for x in mine) or site_product is None or site_product.status != "active":
        return None
    prior, applied = mine
    if site_product.id != applied.get("id") or site_product.availability != applied.get("available"):
        return None
    if "available" not in prior or (prior["available"] is not None and prior["available"] not in SITE_WORDS):
        raise DraftRefused(UNKNOWN_SITE)
    word = prior["available"]
    if word == site_product.availability:
        return None
    return CLEAR if word is None else word


def _stock_draft(item, after, config, *, headline, extra, site_product, undo_of=None, site_word=None):
    before = item.stock
    if before == after:
        raise DraftRefused(f"{voice.quote(item.name)} already shows {format_quantity(after)}. Nothing to change.")
    word = site_word if undo_of else _site_op(site_product, after, config)    # an undo restores the journalled word; it never recomputes one
    lines = [headline, f"  Count: {format_quantity(before) if before is not None else 'not counted'} -> {format_quantity(after)}"] + extra
    warnings = []
    if before is None:
        warnings.append("the till was not counting this item; this starts the count")
    if item.hidden:
        warnings.append("this item is hidden on the till")
    site_ops, journal_before, journal_after = (), {"stock": None if before is None else format_quantity(before)}, {"stock": format_quantity(after)}
    if word == CLEAR:   # only an undo gets here: the product had no word before, so the word comes off again
        lines.append(f"  Website: takes the stock word off {voice.quote(site_product.name)}, as it was before (same yes; the site shows a word, never a count)")
        site_ops = ({"op": "product.clear_availability", "args": {"id": site_product.id}},)
        journal_before["site"] = {"id": site_product.id, "available": site_product.availability}
        journal_after["site"] = {"id": site_product.id, "available": None}
    elif word:
        lines.append(f"  Website: marks {voice.quote(site_product.name)} as {SITE_WORDS[word]} (same yes; the site shows a word, never a count)")
        site_ops = ({"op": "product.set_availability", "args": {"id": site_product.id, "available": word}},)
        # the journal keeps the word the site showed before, so an undo restores it instead of recomputing one
        journal_before["site"] = {"id": site_product.id, "available": site_product.availability}
        journal_after["site"] = {"id": site_product.id, "available": word}
    return Draft("set_stock", item.id, item.name, tuple(lines), journal_before, journal_after,
                 ({"method": "PUT", "path": f"/item_stocks/{item.id}", "json": {"quantity": _number(after)}},),
                 _base(item), warnings=tuple(warnings), site_ops=site_ops, undo_of=undo_of)


def build_set_stock(item, quantity, config, *, site_product=None, writes_today=0):
    """'set Sunshine olive oil to 7'. `quantity` 0 is 'sold out'."""
    _gate(config, writes_today)
    q = _qty(quantity, item, config)
    head = f"Mark {_label(item)} as sold out?" if q == 0 else f"Set the count of {_label(item)}?"
    return _stock_draft(item, q, config, headline=head, extra=[], site_product=site_product)


def build_received(item, received, config, *, site_product=None, writes_today=0):
    """'received 12 Sunshine olive oil' -> the new count is the till's current count plus 12, shown as both numbers."""
    _gate(config, writes_today)
    got = _qty(received, item, config)
    if got == 0:
        raise DraftRefused("Received how many? The number has to be more than 0.")
    if item.stock is None:
        raise DraftRefused(f"The till is not counting {voice.quote(item.name)} yet, so I cannot add to a count. "
                           f"Say how many there are now, like this: set {voice.quote(item.name)} to 12.")
    after = _qty(item.stock + got, item, config)
    return _stock_draft(item, after, config, headline=f"Add stock to {_label(item)}?", extra=[f"  Received: {format_quantity(got)}"],
                        site_product=site_product)


def build_set_sku(item, items, config, *, category=None, writes_today=0):
    """'give Sunshine olive oil a SKU': only for an item with no SKU. An item that has one keeps it for good."""
    _gate(config, writes_today)
    if item.sku:
        raise DraftRefused(f"{voice.quote(item.name)} already has the SKU {voice.quote(item.sku)}. I never change a SKU once it is set.")
    cat = category or site_category(item, config.category_map)
    try:
        sku = skumod.generate_sku(item.name, cat, [i for i in items if i.id != item.id])
    except skumod.DuplicateItem as dup:
        raise DraftRefused(f"The till has another item also called {voice.quote(dup.item.name)}. Rename one of them first, then ask me again.") from None
    return Draft("set_sku", item.id, item.name, (f"Give {voice.quote(item.name)} a SKU?", f"  SKU: {sku} (made up by me, the next free number; it had none)"),
                 {"sku": ""}, {"sku": sku}, ({"method": "POST", "path": f"/items/{item.id}", "json": {"sku": sku}},), _base(item))


def build_set_hidden(item, hidden, config, *, writes_today=0, undo_of=None):
    """Hide or show an item on the till (the register only; `take_off` also stops its sale everywhere)."""
    if undo_of is None:
        _gate(config, writes_today)
    if item.hidden == hidden:
        raise DraftRefused(f"{voice.quote(item.name)} is already {'hidden' if hidden else 'showing'} on the till.")
    verb = "Hide" if hidden else "Show"
    return Draft("set_hidden", item.id, item.name, (f"{verb} {_label(item)} on the till?",
                 f"  On the till: {'showing' if item.hidden else 'hidden'} -> {'hidden' if hidden else 'showing'}",
                 "  Nothing is deleted; you can show it again."), {"hidden": item.hidden}, {"hidden": hidden},
                 ({"method": "POST", "path": f"/items/{item.id}", "json": {"hidden": hidden}},), _base(item), undo_of=undo_of)


# ---------------------------------------------------------------------------------------------------------- take off / delete
# AGE-2237 (reports/pilot/hass/research/CLOVER-ITEM-SAFETY.md section 8): Clover's DELETE is permanent - no restore, and a
# re-created item gets a new id. So "take it off the till" is a SOFT delete: hidden on the register AND not for sale on any
# channel, with `autoManage` saved and turned off so a stock change can't switch it back on. One call, only those fields; the
# values before are journalled, and the undo writes exactly them back. A real DELETE is only for an item Hass itself added
# hidden and that was never shown since (so it was never rung up), when the owner says "permanently" (build_delete_item).
TAKEN_OFF = {"hidden": True, "available": False, "autoManage": False}
SHOW_ONLINE = ("If you sell online, also check that Show online is off for it in the Clover dashboard; "
               "I can't change that one.")


def _flags(item):
    if not item.removal_flags_known:
        raise DraftRefused("I couldn't check all the sale settings for this item. Please check it in Clover. Nothing was changed.")
    return {"hidden": item.hidden, "available": item.available, "autoManage": item.auto_manage}


def _flags_line(flags):
    return (f"on the register: {'hidden' if flags['hidden'] else 'showing'}; for sale: {'no' if not flags['available'] else 'yes'}"
            + ("; availability follows the count" if flags["autoManage"] else ""))


def build_take_off(item, config, *, writes_today=0):
    """'take X off the till' / 'remove X from the till': hidden + available=false (+ autoManage off), nothing deleted."""
    _gate(config, writes_today)
    before = _flags(item)
    after = TAKEN_OFF
    change = {k: v for k, v in after.items() if before[k] != v}
    if not change:
        raise DraftRefused(f"{voice.quote(item.name)} is already off the till (hidden and not for sale). Nothing to change.")
    lines = (f"Take {_label(item)} off the till?",
             f"  Now: {_flags_line(before)}",
             f"  After: {_flags_line(after)}",
             "  Nothing is deleted: its name, price, SKU and count stay, and undo puts it back exactly as it is now.")
    return Draft("take_off", item.id, item.name, lines, {k: before[k] for k in change}, change,
                 ({"method": "POST", "path": f"/items/{item.id}", "json": change},), _base(item), warnings=(SHOW_ONLINE,))


def _undo_take_off(entry, current, cid):
    now = _flags(current)
    if now != {**TAKEN_OFF, **entry["after"]}:
        raise DraftRefused(f"{voice.quote(current.name)} was changed again after that, so I will not undo over the newer value. "
                           "Tell me what you want it to be.")
    back = dict(entry["before"])
    restored = {**now, **back}
    return Draft("take_off", current.id, current.name,
                 (f"Undo: put {_label(current)} back on the till as it was?",
                  f"  Now: {_flags_line(now)}", f"  After: {_flags_line(restored)}"),
                 {k: now[k] for k in back}, back, ({"method": "POST", "path": f"/items/{current.id}", "json": back},),
                 _base(current), undo_of=cid)


PERMANENT_ONLY_MINE = ("I only delete a till item for good when I added it myself, hidden, and have no record of showing it. "
                       "Clover can't bring back a deleted item. I can take {name} off the till "
                       "instead (hidden and not for sale; undo brings it back): say take {name} off the till.")


def _delete_snapshot(item):
    return {"name": item.name, "sku": item.sku, "price": item.price_cents, "priceType": item.price_type, "unitName": item.unit_name,
            "categories": list(item.categories), "stock": None if item.stock is None else format_quantity(item.stock), **_flags(item)}


def build_delete_item(item, created, config, *, writes_today=0):
    """'delete X from the till permanently': ONE single-item DELETE, never the bulk form. Only for an item Hass created
    hidden (`created` = that create's applied journal result: same item id and SKU), still hidden now, never shown since
    (the caller passes created=None when the journal shows it was shown). The full item as read now is the journal's
    `before` snapshot. There is no undo: the preview says so."""
    _gate(config, writes_today)
    mine = (isinstance(created, dict) and created.get("kind") == "create_item" and created.get("result_item_id") == item.id
            and bool(item.sku) and (created.get("after") or {}).get("sku") == item.sku and (created.get("after") or {}).get("hidden") is True)
    if not mine or not item.hidden:
        raise DraftRefused(PERMANENT_ONLY_MINE.format(name=voice.quote(item.name)))
    snapshot = _delete_snapshot(item)
    lines = (f"Delete {_label(item)} from the till for good?",
             f"  Price: {format_money(item.price_cents) if item.price_cents is not None else 'not available'}{_per(item) if item.price_cents is not None else ''}",
             "  Clover can't undo a delete: the item is gone for good. I keep a copy of what it was in my notes.",
             "  I added it hidden. Please check it has never been sold before you say yes.")
    return Draft("delete_item", item.id, item.name, lines, snapshot, {"deleted": True},
                 ({"method": "DELETE", "path": f"/items/{item.id}", "json": None},), _base(item))


# ---------------------------------------------------------------------------------------------------------- undo
def undoable(entry):
    """False for a journalled change that build_undo never takes back, whatever the till shows now."""
    kind = entry["kind"]
    return not (kind == "delete_item" or kind == "create_item" and entry["after"].get("hidden") is True
                or kind == "set_stock" and entry["before"].get("stock") is None)


def build_undo(entry, current, config, *, site_product=None):
    """The draft that restores the values before `entry` (a journalled Draft.to_dict(), plus `result_item_id` for a create).
    `current` is the till item read right now. Undo is exempt from the daily cap and from the big-change second yes, because it only
    puts back what was there; it still needs its own yes. It refuses when the item changed after the draft: it never overwrites newer values."""
    if entry.get("result_base") is not None and (current is None or _touched(entry["kind"], entry["result_base"], current)):
        raise DraftRefused("The item was changed again; I will not undo over a newer value.")
    kind, cid = entry["kind"], entry["change_id"]
    if kind == "delete_item":   # AGE-2237: Clover has no restore; checked before any read (the item is gone)
        raise DraftRefused("That deleted the item from the till for good, and Clover can't bring a deleted item back. "
                           "I can add it again as a new item if you want: say new hidden item: and its name and price.")
    if current is None:
        raise DraftRefused("I can't find that item in the till any more, so I can't undo the change.")
    moved = DraftRefused(f"{voice.quote(current.name)} was changed again after that, so I will not undo over the newer value. Tell me the value you want.")
    if kind == "take_off":
        return _undo_take_off(entry, current, cid)
    if kind == "create_item":   # bound to the create's receipt: its item id AND its SKU, both read live just now
        if current.id != entry.get("result_item_id") or not current.sku or current.sku != entry["after"].get("sku"):
            raise moved
        if entry["after"].get("hidden") is True:   # G08: added hidden - there is nothing to take off the register
            if current.hidden:
                raise DraftRefused(f"{voice.quote(current.name)} was added hidden, so it is not on the register and there is nothing to take off. "
                                   "Nothing is deleted and its count stays.")
            raise moved   # shown since the create: a newer value, never overwritten
        if current.hidden:
            raise moved
        return build_set_hidden(current, True, config, undo_of=cid)
    if kind == "set_price":
        if current.price_cents != entry["after"]["price"]:
            raise moved
        return _undo_price(current, entry["before"]["price"], cid)
    if kind == "set_cost":
        if current.cost_cents != entry["after"]["cost"]:
            raise moved
        return _cost_draft(current, entry["before"]["cost"], f"Undo: put your cost of {_label(current)} back?", undo_of=cid)
    if kind == "set_unit":
        if _unit_values(current) != entry["after"]:
            raise moved
        return _unit_draft(current, entry["before"], f"Undo: sell {_label(current)} as before?", undo_of=cid)
    if kind == "set_stock":
        if current.stock is None or format_quantity(current.stock) != entry["after"]["stock"]:
            raise moved
        if entry["before"]["stock"] is None:
            raise DraftRefused("That change started the count for this item, and I never delete a count. "
                               f"To change it, say set {voice.quote(current.name)} to and the number you want.")
        return _stock_draft(current, Decimal(entry["before"]["stock"]), config, headline=f"Undo: put the count of {_label(current)} back?",
                            extra=[], site_product=site_product, undo_of=cid, site_word=_site_restore(entry, site_product))
    if kind == "set_sku":
        if current.sku != entry["after"]["sku"]:
            raise moved
        return Draft("set_sku", current.id, current.name, (f"Undo: take the SKU off {voice.quote(current.name)}?", f"  SKU: {voice.quote(current.sku)} -> none"),
                     {"sku": current.sku}, {"sku": ""}, ({"method": "POST", "path": f"/items/{current.id}", "json": {"sku": ""}},),
                     _base(current), undo_of=cid)
    if kind == "set_hidden":
        if current.hidden != entry["after"]["hidden"]:
            raise moved
        return build_set_hidden(current, entry["before"]["hidden"], config, undo_of=cid)
    raise DraftRefused("I do not know how to undo that kind of change.")


def _undo_price(item, old_cents, undo_of):
    return Draft("set_price", item.id, item.name, (f"Undo: put the price of {_label(item)} back?",
                 f"  Price: {format_money(item.price_cents)} -> {format_money(old_cents)}{_per(item)}"),
                 {"price": item.price_cents}, {"price": old_cents},
                 ({"method": "POST", "path": f"/items/{item.id}", "json": {"price": old_cents}},), _base(item), undo_of=undo_of)
