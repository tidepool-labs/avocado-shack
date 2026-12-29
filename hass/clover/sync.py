"""HASS-CLOVER-2: one read-only pull of the till into the private cache. The caller (`cli.py sync`) owns the token and the client.

The pull asks ONLY: GET /items (expand itemStock,categories,tags; paged) and GET /item_stocks (paged): the client's allow-list refuses
every other path before a request exists, so no sales, orders, customers, payments or employees endpoint can be called. Each item
keeps, by whitelist: id, name, SKU, barcode code, price in cents, price type and unit, category ids and names, hidden, available, the
stock count (from /item_stocks where the merchant counts the item; else from the expanded itemStock; else none) and modified times.
Nothing else from a response is kept (no cost, no tax, no employee or order reference).
"""
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from hass.clover import mapper

MAX_STOCK_DIGITS = 12
MAX_STOCK_SCALE = 12   # most decimal places kept; bounds the fixed-point text (<= 12 + 1 + 12 chars) before it is built


def _ids(raw, key):
    block = raw.get(key)
    els = block.get("elements") if isinstance(block, dict) else None
    if not isinstance(els, list):
        return ()
    return tuple(sorted({e["id"] for e in els if isinstance(e, dict) and isinstance(e.get("id"), str)
                         and re.fullmatch(r"[A-Za-z0-9]{1,32}", e["id"])}))


def _stock_text(value):
    """A Clover quantity as exact text ('12', '1.5'), or None for anything that is not a finite, sane number."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        return None
    try:
        q = Decimal(str(value))
        if not q.is_finite() or abs(q) >= Decimal(10) ** MAX_STOCK_DIGITS:
            return None
        if q.as_tuple().exponent < -MAX_STOCK_SCALE:   # '1E-9999999' would otherwise expand to millions of characters
            return None
        text = format(q, "f")   # exact digits, never an exponent. NOT mapper.format_quantity: it rounds to 3 places (0.0004 -> '0')
        return text.rstrip("0").rstrip(".") if "." in text else text
    except (InvalidOperation, ArithmeticError):
        return None


_DATES = frozenset(("expiry", "expirydate", "expires", "expiresat", "expiration", "expirationdate",
                    "expirationtime", "bestbefore", "bestbeforedate", "bestby", "bestbydate",
                    "useby", "usebydate", "sellby", "sellbydate"))


def _expiry(record):
    """Two bits only. A field in the returned inventory is not evidence of a usable lot date."""
    seen = False
    if isinstance(record, dict):
        for key, value in record.items():
            if not isinstance(key, str) or key.lower().replace("_", "").replace("-", "") not in _DATES:
                continue
            seen = True
            if type(value) is int and 946684800000 <= value < 4102444800000:  # milliseconds, 2000–2099
                return True, True
            if isinstance(value, str) and re.fullmatch(r"(?:20\d\d)-\d\d-\d\d(?:T.{1,32})?", value):
                try:
                    date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value)
                except ValueError:
                    continue
                return True, True
    return seen, False


def stock_by_item(stock_elements, dates=None):
    """{item id: (quantity text or None, modifiedTime or None)} from GET /item_stocks elements."""
    out = {}
    for el in stock_elements:
        item = el.get("item") if isinstance(el, dict) else None
        iid = item.get("id") if isinstance(item, dict) else None
        if isinstance(iid, str) and re.fullmatch(r"[A-Za-z0-9]{1,32}", iid):
            mod = el.get("modifiedTime")
            mod = mod if type(mod) is int and mod >= 0 else None
            # a repeated item keeps the greater modifiedTime (None lowest); a tie keeps the first listed
            if iid not in out or (mod is not None and (out[iid][1] is None or mod > out[iid][1])):
                out[iid] = (_stock_text(el.get("quantity")), mod)
                if dates is not None:
                    dates[iid] = _expiry(el)
    return out


def rows(item_elements, stock_elements, partial=None, coverage=None):
    """(cache rows, skipped): one row per item id; a malformed element or a repeated id's dropped copy is counted, never fatal, never echoed.
    A repeated id (a paged list can return an item twice when it is edited mid-pull) keeps the greater modifiedTime, a tie the first listed.
    `partial`, a set, gets the ids whose kept copy came without its whole category list."""
    partial = set() if partial is None else partial
    dates, flags = {}, {}
    stocks = stock_by_item(stock_elements, dates)
    out, skipped, seen = [], 0, {}
    for raw in item_elements:
        try:
            item = mapper.parse_item(raw)
        except mapper.MapError:
            skipped += 1
            continue
        if item.id in stocks:
            stock, stock_modified = stocks[item.id]
        else:
            stock = None if item.stock is None else _stock_text(item.stock)
            stock_modified = item.stock_modified
        row = {"id": item.id, "name": item.name, "sku": item.sku, "code": item.code, "price_cents": item.price_cents,
               "price_type": item.price_type, "unit_name": item.unit_name, "category_ids": json.dumps(_ids(raw, "categories")),
               "categories": json.dumps(list(item.categories)), "hidden": int(item.hidden), "available": int(item.available),
               "stock": stock, "stock_modified": stock_modified, "modified_time": item.modified_time}
        # the validated raw time, None when absent or invalid: the row's modified_time normalises None to 0, which would tie a missing time with a real 0
        mod = raw.get("modifiedTime")
        mod = mod if type(mod) is int and mod >= 0 else None
        if item.id not in seen:
            seen[item.id] = (len(out), mod)
            out.append(row)
        else:
            skipped += 1
            at, kept = seen[item.id]
            if mod is None or (kept is not None and mod <= kept):
                continue
            out[at] = row
            seen[item.id] = (at, mod)
        (partial.add if item.category_ids is None else partial.discard)(item.id)
        if coverage is not None:
            # Use the exact same winning item and stock versions as the cache, never the discarded copy.
            item_date = _expiry(raw)
            stock_date = dates[item.id] if item.id in dates else _expiry(raw.get("itemStock"))
            flags[item.id] = (item.cost_cents is not None, bool(item.cost_cents),
                              item_date[0] or stock_date[0], item_date[1] or stock_date[1])
    if coverage is not None:
        coverage["examined"] = len(out)
        for i, name in enumerate(("costReported", "withCost", "expiryField", "withExpiry")):
            coverage[name] = sum(row[i] for row in flags.values())
    return out, skipped


def pull(client, coverage=None):
    """Ask the till for every item and every stock record. Raises the client's CloverError on any failure (nothing is half-written).
    Returns (cache rows, skipped, how many items came without their whole category list)."""
    items = client.list_items()
    stocks, partial = client.list_stocks(), set()
    return *rows(items, stocks, partial, coverage), len(partial)
