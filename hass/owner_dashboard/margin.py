"""Costed margin for the owner dashboard (AGE-596, Spec Kit task T019; data model CostBasis.effective and
CostBasis.unitCost; contract owner-view "Exact sales and margin"; V05). Cost receipt: docs/hass/OWNER-DASHBOARD-COSTS.md.

NO COST SOURCE QUALIFIES (T017): the owner's saved purchase notes are a current pack cost per website product, stamped
with when they were saved, not effective-dated unit costs of a till item. `current_costs()` is therefore always the
refusal, and margin is unavailable, never zero. Nor does any sales source qualify (sales_source.current()), which margin
needs as well.

The one door a separately admitted, read-only cost source would come through:
- normalize_costs(records, qualification): records with only the allowlisted COST_FIELDS (no note text, supplier or
  invoice field; any other field, a float cost, a naive time, a mismatched currency or a qualification with no `as_of`
  refuses the whole batch). A record is an eligible CostBasis only when it is verified, not forgotten, and has an
  explicit effective start (and an end after it, when it has one). An undated note, an unverified match or a forgotten
  record never matches a line. Capture time is not a field at all: it never stands in for an effective date.
- margin(projection, book, window, now): over exactly the lines counted in net item sales (sales.counted) and only
  when net item sales may be shown, each line is costed or reported as a gap with its reason:
    * a sale line needs its item, recorded unit and units, and exactly ONE eligible cost for that item and unit in
      effect at the line's time, not after the cost source's last update. No cost in effect (a later cost is never
      applied backward), a cost for another unit only, or two overlapping costs leave the line uncosted;
    * a refund line reverses the ORIGINAL line's recognized cost (its unit cost at the original sale's time, times the
      refunded units) only when the cost source's policy supports return reversal, the refund names an original sale
      line that is in the projection and was itself costed, and its item and unit agree with it (a refund with no item
      of its own takes the original's; both known and different is a disagreement). Otherwise it is a gap.
  Gross profit = covered net item sales - covered cost; the weighted margin is covered gross profit / covered net item
  sales when that is positive (never a mean of item or line margins). Coverage is costed lines / all lines, with the
  signed net item sales covered and not covered, and the gaps grouped by reason. A whole-shop margin is given only when
  every counted line is costed.
Money stays exact: revenue in integer cents, cost in Decimal cents; only a page rounds.

Pure: no source reads, no network, no writes.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from . import coverage, sales, sales_source
from .periods import utc

NO_COST_SOURCE = "no qualified cost source"
NO_COST_STAMP = "the cost source gives no time of its last successful update"
CURRENCY_DIFFERS = "the cost source's currency differs from the sales source's"

# Why a counted line is not costed (Gap.reason).
NO_ITEM = "line linked to no item"
NO_UNITS = "line records no unit or units"
NO_COST_IN_EFFECT = "no eligible cost in effect at the line's time"
OTHER_UNIT = "cost recorded only for another unit"
AMBIGUOUS = "more than one cost in effect"
AFTER_STAMP = "after the cost source's last update"
NO_RETURN_POLICY = "the cost source does not support reversing cost on returns"
NO_ORIGINAL = "refund not linked to an original sale line"
ORIGIN_UNCOSTED = "the original sale line has no recognized cost"
ITEM_DIFFERS = "refund item differs from its original sale line"
UNIT_DIFFERS = "refund unit differs from its original sale line"

# The only fields a cost record may carry. Anything else (a note text, supplier, invoice or pack description) refuses
# the batch: it never reaches the dashboard, a page or a log.
COST_FIELDS = frozenset({
    "source", "record", "item", "unit", "effective_from", "effective_to", "unit_cost_cents", "currency", "verified",
    "forgotten",
})
_REQUIRED = frozenset({"source", "record", "item", "unit", "unit_cost_cents", "currency"})


class CostRefused(ValueError):
    """A cost batch the gate will not use. The message is fixed text and never echoes a record's value."""


@dataclass(frozen=True)
class CostQualification:
    """What a cost source has been admitted to prove (docs/hass/OWNER-DASHBOARD-COSTS.md). `returns` is True only when
    its policy proves that a return gives back the original line's recognized cost."""
    source: "str | None"
    currency: "str | None"
    as_of: "datetime | None" = None
    returns: bool = False


NO_COSTS = CostQualification(source=None, currency=None)


@dataclass(frozen=True)
class CostBasis:
    """One eligible cost: `unit_cost` exact Decimal cents per sold `unit` of `item`, in effect over [start, end)."""
    key: tuple                      # (source, record id)
    item: str
    unit: str
    start: datetime
    end: "datetime | None"          # None: open, but never past the source's last update
    unit_cost: Decimal


@dataclass(frozen=True)
class CostBook:
    qualification: CostQualification
    bases: tuple = ()
    ineligible: int = 0             # undated, unverified, forgotten or empty-range records: never matched
    refused: "str | None" = None


@dataclass(frozen=True)
class ItemMargin:
    item: str
    revenue_cents: int              # covered net item sales of the item (may be negative)
    cost: Decimal                   # covered cost, Decimal cents
    profit: Decimal
    margin: "Decimal | None"        # profit / revenue, None when revenue is not positive
    lines: int


@dataclass(frozen=True)
class Gap:
    reason: str
    lines: int
    revenue_cents: int              # signed net item sales of the uncosted lines


@dataclass(frozen=True)
class Margin:
    """Costed margin over one range. Unavailable: every number is None and `reason` says why."""
    state: str                      # shown | unavailable
    reason: "str | None"
    coverage: coverage.SourceCoverage
    items: tuple = ()               # ItemMargin, highest profit first, ties by item
    revenue_cents: "int | None" = None
    cost: "Decimal | None" = None
    profit: "Decimal | None" = None
    margin: "Decimal | None" = None
    lines: "int | None" = None      # every line counted in net item sales
    costed: "int | None" = None
    uncovered_cents: "int | None" = None
    gaps: tuple = ()                # Gap per reason, in reason order
    shop_margin: "Decimal | None" = None   # only when every counted line is costed


def current_costs():
    """The live cost book. No cost source is admitted, so this is always the refusal (OWNER-DASHBOARD-COSTS.md)."""
    return CostBook(NO_COSTS, refused=NO_COST_SOURCE)


def _text(value, *, optional=False):
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value or len(value) > 200:
        raise CostRefused("a text field is missing or malformed")
    return value


def _when(value):
    if value is None:
        return None
    try:
        return utc(value)
    except (TypeError, ValueError, AttributeError):
        raise CostRefused("an effective time must be timezone-aware") from None


def _cost(value):
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)) or not Decimal(value).is_finite() or value < 0:
        raise CostRefused("a unit cost must be nonnegative exact cents")
    return Decimal(value)


def _flag(value):
    if value is not None and not isinstance(value, bool):
        raise CostRefused("a flag must be true or false")
    return value is True


def normalize_costs(records, qualification):
    """The CostBook of a batch of cost records under `qualification`."""
    if qualification.source is None:
        return current_costs()
    if qualification.as_of is None:
        return CostBook(qualification, refused=NO_COST_STAMP)
    bases, ineligible = [], 0
    try:
        for record in records:
            if not isinstance(record, dict):
                raise CostRefused("a record is not a mapping")
            if set(record) - COST_FIELDS:
                raise CostRefused("a record carries a field outside the allowlist")
            if _REQUIRED - set(record):
                raise CostRefused("a record lacks a required field")
            if _text(record["source"]) != qualification.source:
                raise CostRefused("a record comes from another source")
            if record["currency"] != qualification.currency:
                raise CostRefused("currency differs from the qualified source")
            key = (record["source"], _text(record["record"]))
            item, unit, cost = _text(record["item"]), _text(record["unit"]), _cost(record["unit_cost_cents"])
            start, end = _when(record.get("effective_from")), _when(record.get("effective_to"))
            verified, forgotten = _flag(record.get("verified")), _flag(record.get("forgotten"))
            if start is None or not verified or forgotten or (end is not None and end <= start):
                ineligible += 1
                continue
            bases.append(CostBasis(key, item, unit, start, end, cost))
    except CostRefused as refusal:
        return CostBook(qualification, refused=str(refusal))
    return CostBook(qualification, tuple(sorted(bases, key=lambda b: (b.item, b.unit, b.start, b.key))), ineligible)


def lookup(book, item, unit, at):
    """(CostBasis, None) for the one eligible cost of `item` in `unit` in effect at `at`, else (None, reason)."""
    if at > utc(book.qualification.as_of):
        return None, AFTER_STAMP
    in_effect = [b for b in book.bases if b.item == item and b.start <= at and (b.end is None or at < b.end)]
    same = [b for b in in_effect if b.unit == unit]
    if len(same) == 1:
        return same[0], None
    if same:
        return None, AMBIGUOUS
    return None, OTHER_UNIT if in_effect else NO_COST_IN_EFFECT


def _basis(book, event):
    """(CostBasis, None) recognized for a sale line, or (None, reason)."""
    if event.item is None:
        return None, NO_ITEM
    if event.unit is None or event.units is None:
        return None, NO_UNITS
    return lookup(book, event.item, event.unit, event.at)


def _sale_cost(book, event):
    """(item, Decimal cost, None) of a sale line, or (None, None, reason)."""
    basis, reason = _basis(book, event)
    return (None, None, reason) if basis is None else (basis.item, basis.unit_cost * event.units, None)


def _refund_cost(book, event, originals):
    """(item, Decimal cost reversed (negative), None) of a refund line, or (None, None, reason). The reversed cost is
    the original line's recognized unit cost (at the original sale's time) times the refunded units."""
    if not book.qualification.returns:
        return None, None, NO_RETURN_POLICY
    origin = None if event.original is None else originals.get((event.key[0], event.original))
    if origin is None:
        return None, None, NO_ORIGINAL
    if event.item is not None and origin.item is not None and event.item != origin.item:
        return None, None, ITEM_DIFFERS
    basis, _ = _basis(book, origin)
    if basis is None:
        return None, None, ORIGIN_UNCOSTED
    if event.unit is None or event.units is None:
        return None, None, NO_UNITS
    if event.unit != origin.unit:
        return None, None, UNIT_DIFFERS
    return basis.item, -basis.unit_cost * event.units, None


def _revenue(event):
    if event.kind == "completed-sale":
        return event.merchandise_cents - event.discount_cents
    return -event.refund_cents


def _ratio(profit, revenue):
    return profit / Decimal(revenue) if revenue > 0 else None


def margin(projection, book, window, now):
    """The Margin over `window` (a periods.Range, or None) at page instant `now`, from sales_source Projection
    `projection` and CostBook `book`."""
    events, cov, why = sales.counted(projection, window, now)
    if book.refused is not None:
        return Margin("unavailable", book.refused, cov)
    if events is None:
        return Margin("unavailable", why, cov)
    if book.qualification.currency != projection.qualification.currency:
        return Margin("unavailable", CURRENCY_DIFFERS, cov)
    originals = {e.key: e for e in projection.events if e.kind == "completed-sale"}
    per_item, gaps = {}, {}
    for event in events:
        revenue = _revenue(event)
        if event.kind == "completed-sale":
            item, cost, reason = _sale_cost(book, event)
        else:
            item, cost, reason = _refund_cost(book, event, originals)
        if reason is not None:
            lines, cents = gaps.get(reason, (0, 0))
            gaps[reason] = (lines + 1, cents + revenue)
            continue
        lines, cents, spent = per_item.get(item, (0, 0, Decimal(0)))
        per_item[item] = (lines + 1, cents + revenue, spent + cost)
    items = tuple(sorted((ItemMargin(item, cents, spent, cents - spent, _ratio(cents - spent, cents), lines)
                          for item, (lines, cents, spent) in per_item.items()), key=lambda m: (-m.profit, m.item)))
    revenue = sum(m.revenue_cents for m in items)
    cost = sum((m.cost for m in items), Decimal(0))
    costed = sum(m.lines for m in items)
    ratio = _ratio(revenue - cost, revenue)
    return Margin("shown", None, cov, items, revenue, cost, revenue - cost, ratio, len(events), costed,
                  sum(_revenue(e) for e in events) - revenue,
                  tuple(Gap(reason, n, cents) for reason, (n, cents) in sorted(gaps.items())),
                  ratio if events and costed == len(events) else None)
