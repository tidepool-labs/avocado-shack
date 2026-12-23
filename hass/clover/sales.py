"""Clover orders as sales events for the owner dashboard (AGE-7674; contract docs/hass/OWNER-DASHBOARD-SALES.md). Built, connected to nothing:
no key, no settings, no timer and no page use it yet.

SalesClient can GET one path, /orders, with its own key (one that can't write). It asks for line items and refunds only: never customers,
employees, payments or cards. `records` keeps the fields of sales_source.FIELDS and drops the rest of the answer unread.

What Clover says, and what is done with it (docs.clover.com/dev/reference/ordergetorders):
- Each line item is one piece, or `unitQty` thousandths of a unit; a unit without a quantity is an unknown amount, never one piece. `priceWithModifiers` less `priceWithModifiersAndItemAndOrderDiscounts` is
  the line's share of all discounts; both are used only when they agree with the price and the weight, because the pages don't say whether
  they already contain the weight. Lines that don't count as revenue (gift cards) are left out.
- A refund's `amount` includes tax and tip, so both come off. It belongs to its own time, not to the sale's. Clover
  names the line but not how much of it came back, so the returned units are known only when the refund is exactly what that line cost.
- A sale's time is when the order was opened at the register (`clientCreatedTime`): the time it was paid is only on the payment.
An amount that can't be proven is None: the dashboard then shows that total as not available, never as zero and never a little too low.
A caller that keeps records replaces an order's records as a whole: a line taken off an order is simply gone from the next answer.
An order that can't be read at all refuses the whole batch (Unreadable, a fixed word, no value).
"""
import re
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

from hass.clover.client import CloverClient, CloverRefused

SOURCE = "clover-orders"
EXPAND = "lineItems,refunds"      # Clover allows three at most
PAGE = 100                        # an order carries its lines: 1000 of them would not fit the client's body limit
DAY_MS = 86_400_000
MAX_DAYS = 31                     # Clover silently cuts a longer range to its last 90 days, so a range is never near that
MAX_READS = 500                   # a month of a busy shop is well under this; more is a bug
TIMES = ("clientCreatedTime", "modifiedTime")   # sold in a range; changed in a range (a later refund changes the order)
STATUS = {"PAID": "final", "REFUNDED": "final", "PARTIALLY_REFUNDED": "final", "CREDITED": "final", "OPEN": "open", "PARTIALLY_PAID": "open"}


class Unreadable(ValueError):
    """An order this reader does not understand. The message is one fixed word, never a value from the order."""


class SalesClient(CloverClient):
    """Reads orders and nothing else. It has no write method and its key has no write box."""
    _paths = (re.compile(r"/orders"),)

    def __init__(self, *args, page_size=PAGE, **kwargs):
        super().__init__(*args, page_size=page_size, **kwargs)

    def orders(self, start_ms, end_ms, by="clientCreatedTime"):
        """Every order whose time `by` is in [start, end), with its line items and refunds. Never by page number: a register that changes an
        order between two pages would shift the rest, and one would be missed unseen. A range that fills a page is halved instead, so every
        part is one whole answer. (An order changed meanwhile leaves a `modifiedTime` range for a later one, where the next read finds it.)"""
        if by not in TIMES or type(start_ms) is not int or type(end_ms) is not int or not 0 <= start_ms < end_ms or end_ms - start_ms > MAX_DAYS * DAY_MS:
            raise CloverRefused("bad range")
        found, todo = [], [(start_ms, end_ms)]
        for _ in range(MAX_READS):
            if not todo:
                break
            low, high = todo.pop()
            got = self._elements(self._get("/orders", {"expand": EXPAND, "limit": self._page_size, "filter": [f"{by}>={low}", f"{by}<{high}"]}))
            if any(type(o.get(by)) is not int or not low <= o[by] < high for o in got):
                raise Unreadable("range")   # the filter was not applied
            if len(got) < self._page_size:
                found += got
            elif high - low == 1:
                raise Unreadable("range")   # a full page in one millisecond: whether there are more can't be known
            else:
                todo += [((low + high) // 2, high), (low, (low + high) // 2)]
        if todo or len({o.get("id") for o in found}) != len(found):
            raise Unreadable("range")
        return found


def _need(raw, key, kind):
    if type(raw.get(key)) is not kind or kind is str and not raw[key]:
        raise Unreadable(key)
    return raw[key]


def _rows(raw, key):
    rows = raw[key].get("elements") if isinstance(raw.get(key), dict) else None
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise Unreadable(key)
    return rows


def _at(ms):
    return datetime.fromtimestamp(ms // 1000, timezone.utc).replace(microsecond=ms % 1000 * 1000)


def _cents(raw, key):
    return raw[key] if type(raw.get(key)) is int and raw[key] >= 0 else None


def _amounts(line, units, weighed):
    """(merchandise, discount) of a line in cents, or (None, None) when its own numbers don't prove them."""
    price, gross, net = (_cents(line, k) for k in ("price", "priceWithModifiers", "priceWithModifiersAndItemAndOrderDiscounts"))
    if None in (units, price, gross, net) or net > gross or line.get("exchanged") is not False:
        return None, None
    base = int((price * units).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    if abs(gross - base) > 1 if weighed else gross < base:   # by weight: only when it is clear that the weight is in it
        return None, None
    parts = [line.get("discountAmount"), line.get("orderLevelDiscountAmount")]
    if all(type(p) is int for p in parts) and abs(sum(abs(p) for p in parts) - (gross - net)) > 1:
        return None, None
    return gross, gross - net


def _quantity(line):
    """(units, unit, weighed): one piece, or the weight with its unit's name. A unit without a quantity is an unknown weight: None."""
    qty, unit = line.get("unitQty"), line.get("unitName")
    if qty is not None and (type(qty) is not int or qty < 0):
        raise Unreadable("unitQty")
    if not unit and qty in (None, 0, 1000):   # Clover: "ignored" on an item that is not sold by a unit
        return Decimal(1), "each", False
    return Decimal(qty) / 1000 if qty else None, unit if isinstance(unit, str) and unit else "unit", True


def _order(raw):
    """The records of one order."""
    order, version, sold = _need(raw, "id", str), _need(raw, "modifiedTime", int), _at(_need(raw, "clientCreatedTime", int))
    state = _need(raw, "paymentState", str)
    if state not in STATUS or raw.get("isVat") is True:   # a price with the tax inside would count tax as sales
        raise Unreadable("paymentState" if state not in STATUS else "isVat")
    status = "test" if _need(raw, "testMode", bool) else STATUS[state]
    common = {"source": SOURCE, "version": version, "status": status, "currency": _need(raw, "currency", str)}
    lines, only_revenue, out = {}, True, []
    for line in _rows(raw, "lineItems"):
        if not _need(line, "isRevenue", bool):
            only_revenue = False
            continue
        units, unit, weighed = _quantity(line)
        gross, discount = _amounts(line, units, weighed)
        item = line["item"].get("id") if isinstance(line.get("item"), dict) else None
        lines[_need(line, "id", str)] = row = {**common, "event": f"{order}:{line['id']}", "at": sold, "kind": "completed-sale", "order": order, "item": item,
                                               "unit": unit, "units": units, "merchandise_cents": gross, "discount_cents": discount}
        out.append(row)
    refunds = _rows(raw, "refunds") if "refunds" in raw else []
    if state in ("REFUNDED", "PARTIALLY_REFUNDED") and not refunds:
        raise Unreadable("refunds")
    if state == "CREDITED":   # money given back without a sale behind it: when is known, how much of it was goods is not
        out.append({**common, "event": f"{order}:credit", "at": sold, "kind": "merchandise-refund", "refund_cents": None})
    for refund in refunds:
        parts = [_cents(refund, k) for k in ("amount", "taxAmount", "tipAmount")]
        goods = None if None in parts or not only_revenue or parts[0] < parts[1] + parts[2] else parts[0] - parts[1] - parts[2]
        named = [r.get("id") for r in _rows(refund, "lineItems")] if "lineItems" in refund else []
        line = lines.get(named[0]) if len(named) == 1 else None
        whole = line and goods and line["merchandise_cents"] is not None and goods == line["merchandise_cents"] - line["discount_cents"]
        out.append({**common, "event": f"{order}:refund:{_need(refund, 'id', str)}", "at": _at(_need(refund, "clientCreatedTime", int)), "kind": "merchandise-refund",
                    "status": "void" if refund.get("voided") is True else status, "refund_cents": goods,
                    **({"original": line["event"], "item": line["item"], "unit": line["unit"], "units": line["units"] if whole else None} if line else {})})
    return out


def records(orders):
    """Source records for sales_source.normalize, or Unreadable: one order that is not understood refuses them all."""
    return [record for raw in orders for record in _order(raw)]
