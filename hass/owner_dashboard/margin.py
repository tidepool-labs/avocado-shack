"""Private cost coverage and weighted margin (AGE-596 T017–T019).

Read only the reconciled projection and dated, verified unit costs. Keep signed gaps in
the denominator for line coverage. No source is admitted by default. See OWNER-DASHBOARD-COSTS.md.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from . import coverage, sales
from .periods import utc

NO_COST_SOURCE = "no qualified cost source"
NO_COST_STAMP = "the cost source gives no time of its last successful update"
CURRENCY_DIFFERS = "the cost source's currency differs from the sales source's"

# Why a counted line is not costed (Gap.reason).
NO_ITEM = "line linked to no item"
NO_UNITS = "no reconciled quantity and unit"
NO_COST_IN_EFFECT = "no eligible cost in effect at the line's time"
OTHER_UNIT = "cost recorded only for another unit"
AMBIGUOUS = "more than one cost in effect"
AFTER_STAMP = "after the cost source's last update"
NO_BASIS = "adjustment without a verified recognized cost"
UNTRUSTED = "the cost source has no trustworthy update time"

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
    source: "str | None"
    currency: "str | None"
    as_of: "datetime | None" = None
    ceiling: "timedelta | None" = None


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
    sales_coverage: coverage.SourceCoverage   # only the sales source proves these intervals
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
    cost_as_of: "datetime | None" = None   # last verified cost update, independent of sales
    cost_freshness: str = "unknown"


def current_costs():
    """The live cost book. No cost source is admitted, so this is always the refusal (OWNER-DASHBOARD-COSTS.md)."""
    return CostBook(NO_COSTS, refused=NO_COST_SOURCE)


def _text(value):
    if not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > 200:
        raise CostRefused("a text field is missing or malformed")
    return value


def _when(value):
    if value is None:
        return None
    try:
        return utc(value)
    except (TypeError, ValueError, OverflowError):
        raise CostRefused("an effective time must be timezone-aware") from None


def _cost(value):
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)) or not Decimal(value).is_finite() or value < 0:
        raise CostRefused("a unit cost must be nonnegative exact cents")
    return Decimal(value)


def _flag(value):
    if value is not None and not isinstance(value, bool):
        raise CostRefused("a flag must be true or false")
    return value


def normalize_costs(records, qualification):
    """The CostBook of a batch of cost records under `qualification`."""
    if qualification.source is None:
        return current_costs()
    if qualification.as_of is None:
        return CostBook(qualification, refused=NO_COST_STAMP)
    bases, ineligible, seen = [], 0, set()
    try:
        _text(qualification.source)
        _text(qualification.currency)
        _when(qualification.as_of)
        if not isinstance(qualification.ceiling, timedelta) or qualification.ceiling <= timedelta(0):
            raise CostRefused(UNTRUSTED)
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
            if key in seen:
                raise CostRefused("a cost identifier is repeated")
            seen.add(key)
            item, unit, cost = _text(record["item"]), _text(record["unit"]), _cost(record["unit_cost_cents"])
            start, end = _when(record.get("effective_from")), _when(record.get("effective_to"))
            verified, forgotten = _flag(record.get("verified")), _flag(record.get("forgotten"))
            if start is None or verified is not True or forgotten is not False or (end is not None and end <= start):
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


def _basis(book, line, units_verified):
    if line is None:
        return None, NO_BASIS
    if line.item is None:
        return None, NO_ITEM
    if not units_verified or not line.units or not line.unit:
        return None, NO_UNITS
    return lookup(book, line.item, line.unit, line.at)


def ratio(profit, revenue):
    return profit / Decimal(revenue) if revenue > 0 else None


def margin(projection, book, window, now):
    """Apply the unique unit cost in force at each sale. Never assign today's cost backward."""
    lines, cov, why = sales.cost_lines(projection, window, now)
    if book.refused is not None:
        return Margin("unavailable", book.refused, cov)
    if lines is None:
        return Margin("unavailable", why, cov)
    q = book.qualification
    cost_freshness = coverage.freshness(q.as_of, now, q.ceiling)
    if not q.source or q.as_of is None or utc(q.as_of) > utc(now) or cost_freshness == "unknown":
        return Margin("unavailable", UNTRUSTED, cov)
    if not q.currency or q.currency != projection.qualification.currency:
        return Margin("unavailable", CURRENCY_DIFFERS, cov)
    per_item, gaps = {}, {}
    for cents, line in lines:
        basis, reason = _basis(book, line, "units" in projection.enabled)
        if reason is not None:
            count, excluded = gaps.get(reason, (0, 0))
            gaps[reason] = (count + 1, excluded + cents)
            continue
        count, earned, spent = per_item.get(line.item, (0, 0, Decimal(0)))
        per_item[line.item] = (count + 1, earned + cents, spent + basis.unit_cost * line.units)

    items = tuple(sorted((ItemMargin(item, earned, spent, earned - spent, ratio(earned - spent, earned), count)
                          for item, (count, earned, spent) in per_item.items()), key=lambda m: (-m.profit, m.item)))
    revenue = sum(m.revenue_cents for m in items)
    cost = sum((m.cost for m in items), Decimal(0)) if items else None
    profit = revenue - cost if items else None
    weighted = ratio(profit, revenue) if items else None
    omissions = tuple(Gap(reason, n, cents) for reason, (n, cents) in sorted(gaps.items()))
    return Margin("shown", None, cov, items, revenue, cost, profit, weighted, len(lines), sum(m.lines for m in items),
                  sum(g.revenue_cents for g in omissions), omissions,
                  weighted if not omissions and cov.state == "measured" else None,
                  cost_as_of=utc(q.as_of), cost_freshness=cost_freshness)
