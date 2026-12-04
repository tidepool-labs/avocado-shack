"""Owner dashboard test fixtures (AGE-596, Spec Kit task T002): the ONE factory for synthetic till and sales data.

Every row is invented here, in test memory: never a real Clover item, store, sale or shop value. `till_state` writes the rows
with the till cache's own writer (hass.clover.cache, exactly as the sync stores a pull) into a private folder under the
system temporary directory, outside the checkout, and removes it on exit. Dashboard code only ever READS that folder.

    with till_state((NOW, every_status_rows())) as state:
        snapshot, reachable = cache.read(state, IDENTITY)
"""
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from hass.clover import cache

IDENTITY = cache.Identity("sandbox", "FIXTURESTORE01")    # the configured (fixture) till
OTHER_STORE = cache.Identity("sandbox", "FIXTURESTORE02")  # a different till: its rows must never be shown
NOW = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)    # 12:00 Pacific; tests pass their own clock


def item(iid, name, stock: "str | None" = "5", *, sku="", code="", price_cents=None, price_type="FIXED", unit_name="",
         categories=(), hidden=False, available=True, modified=NOW):
    """One cache row (hass.clover.cache.COLUMNS). `stock` is the count as text, or None when the till keeps no count."""
    ms = int(modified.timestamp() * 1000)
    return {"id": iid, "name": name, "sku": sku, "code": code, "price_cents": price_cents, "price_type": price_type,
            "unit_name": unit_name, "category_ids": json.dumps([f"C-{c}" for c in categories]),
            "categories": json.dumps(list(categories)), "hidden": int(hidden), "available": int(available),
            "stock": stock, "stock_modified": None if stock is None else ms, "modified_time": ms}


def every_status_rows():
    """The spec's inventory example (US1 scenario 2) plus hidden and unavailable rows: counts -1, 0, 2.5, 5 and 6 in one
    unit, one item with no count, a hidden and an unavailable item, and two items sharing a name (names never join)."""
    return [
        item("FX-NEG", "Fixture Negative", "-1", sku="FX-01", categories=("Pantry",)),
        item("FX-ZERO", "Fixture Zero", "0", sku="FX-02", categories=("Pantry",)),
        item("FX-FRAC", "Fixture Fraction", "2.5", price_type="PER_UNIT", unit_name="lb", categories=("Produce",)),
        item("FX-FIVE", "Fixture Five", "5", code="000000000017", price_cents=450),
        item("FX-SIX", "Fixture Six", "6", price_cents=900, categories=("Pantry", "Gifts")),
        item("FX-NONE", "Fixture Uncounted", None),
        item("FX-HIDDEN", "Fixture Hidden", "0", hidden=True),
        item("FX-OFF", "Fixture Unavailable", "1", available=False),
        item("FX-TWIN-A", "Fixture Twin", "3"),
        item("FX-TWIN-B", "Fixture Twin", "8"),
    ]


SALES_SOURCE = "fixture-sales-export"   # an invented sales source: no such export exists (docs/hass/OWNER-DASHBOARD-SALES.md)


def sale_record(event, order, at, merchandise_cents, *, discount_cents=0, item=None, unit="each", units="1",
                category=None, version=1, status="final", currency="USD", source=SALES_SOURCE):
    """One normalized completed-sale line (hass.owner_dashboard.sales_source.FIELDS), invented. `units` is text or None."""
    return {"source": source, "event": event, "version": version, "at": at, "kind": "completed-sale", "status": status,
            "order": order, "item": item, "unit": unit, "category": category, "currency": currency,
            "merchandise_cents": merchandise_cents, "discount_cents": discount_cents,
            "units": None if units is None else Decimal(units)}


def refund_record(event, at, refund_cents, *, original=None, item=None, unit="each", units="1", version=1,
                  status="final", currency="USD", source=SALES_SOURCE):
    """One normalized merchandise-refund line, invented; `at` is when the refund happened."""
    return {"source": source, "event": event, "version": version, "at": at, "kind": "merchandise-refund",
            "status": status, "item": item, "unit": unit, "original": original, "currency": currency,
            "refund_cents": refund_cents, "units": None if units is None else Decimal(units)}


COST_SOURCE = "fixture-cost-ledger"     # an invented cost source: none exists (docs/hass/OWNER-DASHBOARD-COSTS.md)


def cost_record(record, item, unit, unit_cost_cents, effective_from, *, effective_to=None, verified=True,
                forgotten=None, currency="USD", source=COST_SOURCE):
    """One cost record (hass.owner_dashboard.margin.COST_FIELDS), invented. `unit_cost_cents` is text (exact cents per
    sold unit); `effective_from` None is an undated note."""
    return {"source": source, "record": record, "item": item, "unit": unit, "unit_cost_cents": Decimal(unit_cost_cents),
            "effective_from": effective_from, "effective_to": effective_to, "verified": verified,
            "forgotten": forgotten, "currency": currency}


@contextmanager
def till_state(*pulls, identity=IDENTITY, failure=None):
    """A private, temporary Hass state folder holding a till cache.

    `pulls` are (taken, rows) good pulls in time order (each also leaves a per-read stock snapshot); none means no cache
    at all. `failure` is an optional (word, at) failed attempt recorded after the pulls, e.g. ("unreachable", NOW + 1h).
    Yields the state folder (mode 0700); everything is removed when the block ends."""
    with tempfile.TemporaryDirectory(prefix="hass-owner-dashboard-") as tmp:
        state = Path(tmp) / "state"
        os.mkdir(state, 0o700)
        for taken, rows in pulls:
            cache.write_items(state, rows, taken, identity)
        if failure is not None:
            word, at = failure
            cache.record_failure(state, word, at, identity=identity)
        yield state
