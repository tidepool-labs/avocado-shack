"""The owner dashboard's sales gate (AGE-596, Spec Kit task T013; data model SalesEvent.key, SalesEvent.at,
SalesEvent.kind, SalesEvent.item and SalesEvent.amounts). Qualification receipt: docs/hass/OWNER-DASHBOARD-SALES.md.

NO SALES SOURCE QUALIFIES (T010): the till cache holds no orders, payments or refunds, and the till client cannot ask for
them. The real connector is therefore off: `current()` always returns the refusal, and every sales metric is unavailable,
never zero. This module is the one door a separately admitted, read-only source would come through:

- normalize(records, qualification): source-neutral records with only the allowlisted FIELDS (no customer, card, tender,
  employee, tax or tip field; a record with any other field, a float amount, a naive time or a mismatched currency makes
  the whole batch refused; so is a qualification with no `as_of`, since a figure without a source stamp cannot be
  quoted). Void, test and unfinished records are left out. Repeated imports count once (by source,
  event id and version); a higher version replaces a lower one; two different records with one id and version are a
  conflict that leaves every total touching them unavailable.
- reconcile(projection, references): a component (merchandise, discounts, refunds, orders, units, returned units) is
  enabled only if the qualification claims it AND every independent authoritative total given for it matches exactly.
  A clean import alone enables nothing.
- total(projection, component, window, now): one component over a period range, counted only over the source's proven
  coverage, with that coverage (coverage.assess). Unavailable is None, never 0; 0 is a covered, genuine zero. Units are
  kept per recorded unit and never added across units. A refund counts at the moment it happened, not at its sale.

Pure: no source reads, no network, no writes.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from . import coverage
from .periods import Range, utc

KINDS = ("completed-sale", "merchandise-refund")
FINAL = "final"
STATUSES = (FINAL, "void", "test", "open")        # only final records count
MONEY = ("merchandise", "discounts", "refunds")    # exact integer cents
COMPONENTS = MONEY + ("orders", "units", "returned_units")
UNKNOWN_CATEGORY = "Unknown category"

# The only fields a source record may carry. Anything else (a customer, card, tender, employee, tax, tip or fee field)
# refuses the batch: it never reaches the dashboard, a page or a log.
FIELDS = frozenset({
    "source", "event", "version", "at", "kind", "status", "order", "item", "unit", "category", "original", "currency",
    "merchandise_cents", "discount_cents", "refund_cents", "units",
})
_REQUIRED = frozenset({"source", "event", "version", "at", "kind", "status", "currency"})

NO_SOURCE_REASON = "no qualified sales source"
NO_STAMP_REASON = "the source gives no time of its last successful update"


class SourceRefused(ValueError):
    """A batch the gate will not use. The message is fixed text and never echoes a record's value."""


@dataclass(frozen=True)
class Qualification:
    """What a source has been admitted to prove (docs/hass/OWNER-DASHBOARD-SALES.md). `components` are the CLAIMED
    components; reconcile() enables only those that also match their independent totals. `spans` is the proven coverage
    as (start, end) pairs; `ceiling` is the qualified freshness ceiling (None: freshness unknown)."""
    source: "str | None"
    currency: "str | None"
    components: frozenset = frozenset()
    spans: tuple = ()
    as_of: "datetime | None" = None
    ceiling: "timedelta | None" = None


NO_SOURCE = Qualification(source=None, currency=None)


@dataclass(frozen=True)
class SalesEvent:
    key: tuple                      # (source, event id): scoped to the source, never a name
    version: int
    at: datetime                    # UTC occurrence: completed-sale time or the actual refund time
    kind: str                       # completed-sale | merchandise-refund
    order: "str | None"             # completed order key (sales); refunds carry None
    item: "str | None"              # stable item id, or None (unlinked: shop totals only)
    unit: "str | None"              # recorded sale unit, None when no units are recorded
    category: str                   # one recorded category, else UNKNOWN_CATEGORY (never fanned out)
    original: "str | None"          # original sale line of a refund, when proven
    currency: str
    merchandise_cents: "int | None"
    discount_cents: "int | None"
    refund_cents: "int | None"
    units: "Decimal | None"


@dataclass(frozen=True)
class Projection:
    """Normalized, de-duplicated final events plus what the gate knows about them. `enabled` is empty until reconcile().
    `refused` is a fixed reason when the source is off or its batch was refused: then nothing is enabled."""
    qualification: Qualification
    events: tuple = ()
    conflicts: tuple = ()           # UTC instants touched by unresolved conflicting revisions
    excluded: int = 0               # void, test or unfinished records left out
    enabled: frozenset = frozenset()
    refused: "str | None" = None
    failed: tuple = ()              # claimed components that did not reconcile


@dataclass(frozen=True)
class Metric:
    value: object                   # int cents/orders, a ((unit, Decimal), ...) tuple for units, or None
    coverage: coverage.SourceCoverage


@dataclass(frozen=True)
class Reference:
    """An independent authoritative total for one component over `window` (e.g. the till's own daily report): int
    cents or orders, or a {unit: Decimal} mapping for units."""
    component: str
    window: Range
    expected: object


def current():
    """The live sales projection. No source is admitted, so this is always the refusal (docs/hass/OWNER-DASHBOARD-SALES.md)."""
    return Projection(NO_SOURCE, refused=NO_SOURCE_REASON)


def _text(value, *, optional=False):
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value or len(value) > 200:
        raise SourceRefused("a text field is missing or malformed")
    return value


def _cents(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SourceRefused("money must be nonnegative integer cents")
    return value


def _units(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)) or not Decimal(value).is_finite() or value < 0:
        raise SourceRefused("units must be a nonnegative exact decimal")
    return Decimal(value)


def _event(record, qualification):
    if not isinstance(record, dict):
        raise SourceRefused("a record is not a mapping")
    if set(record) - FIELDS:
        raise SourceRefused("a record carries a field outside the allowlist")
    if _REQUIRED - set(record):
        raise SourceRefused("a record lacks a required field")
    source, kind, status = _text(record["source"]), record["kind"], record["status"]
    if source != qualification.source:
        raise SourceRefused("a record comes from another source")
    if kind not in KINDS or status not in STATUSES:
        raise SourceRefused("unknown kind or status")
    if record["currency"] != qualification.currency:
        raise SourceRefused("currency differs from the qualified source")
    version = record["version"]
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        raise SourceRefused("a version must be a nonnegative integer")
    try:
        at = utc(record["at"])
    except ValueError:
        raise SourceRefused("an occurrence time must be timezone-aware") from None
    category = record.get("category")
    if category is not None and not isinstance(category, str):
        raise SourceRefused("one recorded category, never a list")
    units, unit = _units(record.get("units")), _text(record.get("unit"), optional=True)
    if units is not None and unit is None:
        raise SourceRefused("units need their recorded unit")
    event = SalesEvent(
        key=(source, _text(record["event"])), version=version, at=at, kind=kind,
        order=_text(record.get("order"), optional=True), item=_text(record.get("item"), optional=True), unit=unit,
        category=category or UNKNOWN_CATEGORY, original=_text(record.get("original"), optional=True),
        currency=record["currency"], merchandise_cents=_cents(record.get("merchandise_cents")),
        discount_cents=_cents(record.get("discount_cents")), refund_cents=_cents(record.get("refund_cents")),
        units=units)
    if kind == "completed-sale" and (event.order is None or event.refund_cents is not None or event.original is not None):
        raise SourceRefused("a sale needs its order key and carries no refund")
    if kind == "merchandise-refund" and (event.order is not None or event.merchandise_cents is not None
                                         or event.discount_cents is not None):
        raise SourceRefused("a refund carries only refund amounts")
    return event, status


def normalize(records, qualification):
    """The Projection of a batch of source records under `qualification` (nothing enabled yet: see reconcile)."""
    if qualification.source is None:
        return current()
    if qualification.as_of is None:     # no source stamp: nothing from it is quotable (fail closed)
        return Projection(qualification, refused=NO_STAMP_REASON)
    by_key = {}
    try:
        for record in records:
            event, status = _event(record, qualification)
            by_key.setdefault(event.key, []).append((event, status))
    except SourceRefused as refusal:
        return Projection(qualification, refused=str(refusal))
    events, stuck, excluded = [], set(), 0
    for revisions in by_key.values():
        top = max(event.version for event, _ in revisions)
        latest = {rev for rev in revisions if rev[0].version == top}
        if len(latest) > 1:     # two different records under one id and version: unresolved, in input order or not
            stuck.update(event.at for event, _ in revisions)
            continue
        ((event, status),) = latest
        if status != FINAL:
            excluded += 1
        else:
            events.append(event)
    events.sort(key=lambda e: (e.at, e.key))
    return Projection(qualification, tuple(events), tuple(sorted(stuck)), excluded)


def _missing(window, freshness, as_of, reason):
    return coverage.SourceCoverage("unavailable", None, (), () if window is None else (window,), freshness, as_of, reason)


def _per_unit(events):
    sums = {}
    for event in events:
        if event.units is None:
            return None
        sums[event.unit] = sums.get(event.unit, Decimal(0)) + event.units
    return tuple(sorted(sums.items()))


def _value(component, events):
    """The component over `events`, or None when a counted record lacks the amount (never filled with zero)."""
    sales = [e for e in events if e.kind == "completed-sale"]
    refunds = [e for e in events if e.kind == "merchandise-refund"]
    if component == "orders":
        return len({e.order for e in sales})
    if component == "units":
        return _per_unit(sales)
    if component == "returned_units":
        return _per_unit(refunds)
    picked, name = {"merchandise": (sales, "merchandise_cents"), "discounts": (sales, "discount_cents"),
                    "refunds": (refunds, "refund_cents")}[component]
    amounts = [getattr(e, name) for e in picked]
    return None if None in amounts else sum(amounts)


def _measure(projection, component, window, freshness):
    """(value, SourceCoverage) of an enabled-or-candidate component over `window`, counted on proven coverage only."""
    q = projection.qualification
    cov = coverage.assess(q.spans, window, freshness=freshness, as_of=q.as_of)
    if cov.state == "unavailable":
        return None, cov
    if any(at in part for part in cov.spans for at in projection.conflicts):
        return None, _missing(window, freshness, cov.as_of, "conflicting source revisions")
    value = _value(component, [e for e in projection.events if any(e.at in part for part in cov.spans)])
    if value is None:
        return None, _missing(window, freshness, cov.as_of, "a counted record lacks this amount")
    return value, cov


def total(projection, component, window, now):
    """The Metric of one component over `window` (a periods.Range, or None) at page instant `now`."""
    if component not in COMPONENTS:
        raise ValueError("unknown sales component")
    q = projection.qualification
    fresh = coverage.freshness(q.as_of, now, q.ceiling)
    as_of = None if q.as_of is None else utc(q.as_of)
    if projection.refused is not None:
        return Metric(None, _missing(window, fresh, as_of, projection.refused))
    if as_of is None:       # a projection built past normalize() with no stamp: still never quoted
        return Metric(None, _missing(window, fresh, None, NO_STAMP_REASON))
    if component not in projection.enabled:
        reason = "did not reconcile" if component in projection.failed else "not qualified"
        return Metric(None, _missing(window, fresh, as_of, reason))
    return Metric(*_measure(projection, component, window, fresh))


def _expected(component, value):
    if component in ("units", "returned_units"):
        if not isinstance(value, dict):
            raise ValueError("a unit reference is a {unit: quantity} mapping")
        return tuple(sorted((unit, _units(qty)) for unit, qty in value.items()))
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("a reference total is an integer")
    return value


def reconcile(projection, references):
    """`projection` with `enabled` = the claimed components whose every independent reference total matches exactly
    over fully covered, conflict-free ranges. A claimed component with no reference, or any mismatch, stays off."""
    if projection.refused is not None:
        return projection
    checks = {}
    for ref in references:
        if ref.component not in COMPONENTS:
            raise ValueError("unknown sales component")
        checks.setdefault(ref.component, []).append((ref.window, _expected(ref.component, ref.expected)))
    enabled, failed = set(), []
    for component in COMPONENTS:
        if component not in projection.qualification.components:
            continue
        results = [_measure(projection, component, window, "unknown") for window, _ in checks.get(component, ())]
        if results and all(cov.state in coverage.BASES and value == want
                           for (value, cov), (_, want) in zip(results, checks[component])):
            enabled.add(component)
        else:
            failed.append(component)
    return Projection(projection.qualification, projection.events, projection.conflicts, projection.excluded,
                      frozenset(enabled), None, tuple(failed))
