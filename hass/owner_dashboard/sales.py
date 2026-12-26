"""Sales figures for the owner dashboard (AGE-596, Spec Kit task T014; contract owner-view "Exact sales and margin" and
"Periods and comparison"; V04).

Everything here reads one sales_source Projection. The gate there decides which components are enabled (qualified AND
reconciled to independent totals) and over which proven coverage; this module only combines what it lets through. No
sales source qualifies today (sales_source.current()), so every figure, ranking, series point and profile slot below is
unavailable with the gate's reason, never zero.

Figures (FIGURES), each over the period's current range with its own coverage, and against the preceding comparable range
(coverage.compare: only when both ranges are fully covered on one basis; no percent against a zero or negative baseline):
- merchandise, discounts, refunds, orders, units, returned_units: the gate's components (sales_source.total);
- net: net item sales = merchandise - discounts - refunds (a record never carries tax, tips or fees). Needs all three;
- average: average sale = net / orders, exact (Decimal cents; only the page rounds); unavailable when orders is 0;
- net_units: units - returned_units per recorded unit, never added or compared across units.
A combined figure is unavailable, with its missing part's reason, when any part is: a part is never filled with zero.

Rankings: net item sales per item or per recorded category over the covered parts of a range, highest first, ties by key
(bottom: lowest first, ties by key). A sale line belongs to its item and its one recorded category (else
UNKNOWN_CATEGORY). A refund belongs to its own item, else to the item of the original sale line it names when that line
is in the projection; only when both items are known and differ is it not attributed. A line linked to no item stays
in the shop total and is reported as unattributed, never ranked: item rows plus the unattributed amount equal net item
sales.

Series: net and orders per chart bucket at the period's grain (periods.buckets: hours today, days this week/month, months
year to date/all time; a repeated fall-back hour is two buckets told apart by offset), each bucket with its own coverage.
Profile: net and orders by Pacific hour of day (0-23) or weekday (Monday first) of each occurrence, over the covered parts
of the range; both occurrences of a repeated civil hour fall in that hour. An order with lines in two slots counts once
in each.

Pure: no source reads, no network, no writes.
"""
from dataclasses import dataclass, replace
from decimal import Decimal

from . import coverage, periods, sales_source
from .periods import PACIFIC, Range
from .sales_source import UNKNOWN_CATEGORY

NET_PARTS = ("merchandise", "discounts", "refunds")
UNIT_PARTS = ("units", "returned_units")
FIGURES = ("net", "orders", "average", "merchandise", "discounts", "refunds", "units", "returned_units", "net_units")
UNIT_FIGURES = frozenset({"units", "returned_units", "net_units"})
RANK_BY = ("item", "category")
PROFILE_BY = ("hour", "weekday")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
NO_ORDERS = "no completed orders"
WITHHELD = "the sales source's last update is too old or cannot be trusted"


@dataclass(frozen=True)
class Figure:
    """One figure for the selected period. `value`/`prior` are what may be shown (None: unavailable or withheld): int
    cents or orders, a Decimal average in cents, or ((unit, Decimal), ...) for unit figures. `prior_coverage` is None
    when there is no comparable period (All time). `comparison` is a coverage.Comparison, or ((unit, Comparison), ...)
    for unit figures (one per unit on either side; a unit absent from a covered side is a covered zero)."""
    name: str
    value: object
    coverage: coverage.SourceCoverage
    prior: object
    prior_coverage: "coverage.SourceCoverage | None"
    comparison: object


@dataclass(frozen=True)
class Rank:
    key: str                         # stable item id, or the recorded category
    net: int                         # net item sales, cents (may be negative: refunds exceeding sales)
    lines: int                       # sale and refund lines counted


@dataclass(frozen=True)
class Ranking:
    by: str                          # item | category
    state: str                       # shown | unavailable
    reason: "str | None"
    coverage: coverage.SourceCoverage
    rows: tuple = ()                 # Rank, highest net first, ties by key
    unattributed_lines: int = 0      # item ranking: lines in the shop total linked to no item, never ranked
    unattributed_cents: int = 0

    def top(self, n):
        return self.rows[:n]

    def bottom(self, n):
        return tuple(sorted(self.rows, key=lambda r: (r.net, r.key))[:n])


@dataclass(frozen=True)
class Point:
    """One chart bucket: net item sales and completed orders as may be shown (None: unavailable or withheld)."""
    bucket: periods.Bucket
    net: "int | None"
    orders: "int | None"
    coverage: coverage.SourceCoverage


@dataclass(frozen=True)
class Slot:
    index: int                       # Pacific hour 0-23, or weekday 0 (Monday) to 6
    net: int
    orders: "int | None"             # None when completed orders are not available


@dataclass(frozen=True)
class Profile:
    by: str                          # hour | weekday
    state: str                       # shown | unavailable
    reason: "str | None"
    coverage: coverage.SourceCoverage
    slots: tuple = ()                # every slot of the day or week, in order (0 is a covered, genuine zero)


def bounds(key, projection, now):
    """periods.bounds for `key`, All time starting at the source's earliest proven coverage (none: no range)."""
    proven = coverage.spans(projection.qualification.spans)
    return periods.bounds(key, now, proven[0].start if proven else None)


def _within(projection, window):
    """`projection` holding only the events inside `window` (the gate counts nothing outside it anyway)."""
    if window is None:
        return projection
    return replace(projection, events=tuple(e for e in projection.events if window.start <= e.at < window.end))


def _why(cov):
    """Why a value under `cov` may not be shown, or None when it may."""
    if cov.state == "unavailable":
        return cov.reason
    return None if coverage.quotable(cov) else WITHHELD


def _shown(value, cov):
    return None if value is None or _why(cov) is not None else value


def _combine(got, parts, combine):
    for part in parts:
        if got[part][0] is None:
            return got[part]
    return combine(*(got[part][0] for part in parts)), got[parts[0]][1]


def _unit_difference(sold, returned):
    out = dict(sold)
    for unit, quantity in returned:
        out[unit] = out.get(unit, Decimal(0)) - quantity
    return tuple(sorted(out.items()))


def _measures(projection, window, now):
    """{figure: (value, SourceCoverage)} over `window` before the show/withhold decision; value None when unavailable."""
    part = _within(projection, window)
    got = {}
    for component in sales_source.COMPONENTS:
        metric = sales_source.total(part, component, window, now)
        got[component] = (metric.value, metric.coverage)
    got["net"] = _combine(got, NET_PARTS, lambda merchandise, discounts, refunds: merchandise - discounts - refunds)
    got["net_units"] = _combine(got, UNIT_PARTS, _unit_difference)
    (net, cov), (orders, _) = got["net"], got["orders"]
    if net is None or orders is None:
        got["average"] = got["net"] if net is None else got["orders"]
    elif orders == 0:
        got["average"] = (None, replace(cov, state="unavailable", basis=None, reason=NO_ORDERS))
    else:
        got["average"] = (Decimal(net) / Decimal(orders), cov)
    return got


def _quantity(side, unit):
    return None if side is None else dict(side).get(unit, Decimal(0))


def _compare(name, current, prior, current_cov, prior_cov):
    if name not in UNIT_FIGURES:
        return coverage.compare(current, prior, current_cov, prior_cov)
    units = sorted({unit for side in (current, prior) if side for unit, _ in side})
    return tuple((unit, coverage.compare(_quantity(current, unit), _quantity(prior, unit), current_cov, prior_cov))
                 for unit in units)


def figures(projection, span, now):
    """{name: Figure} for every name in FIGURES over periods.Bounds `span` (see bounds()) at page instant `now`."""
    current = _measures(projection, span.current, now)
    prior = None if span.prior is None else _measures(projection, span.prior, now)
    out = {}
    for name in FIGURES:
        value, cov = current[name]
        before, before_cov = (None, None) if prior is None else prior[name]
        out[name] = Figure(name, _shown(value, cov), cov, None if before_cov is None else _shown(before, before_cov),
                           before_cov, _compare(name, value, before, cov, before_cov))
    return out


def _counted(projection, window, now):
    """(events counted in net item sales over `window`, its coverage), or (None, coverage) when it may not be shown."""
    net, cov = _measures(projection, window, now)["net"]
    if _shown(net, cov) is None:
        return None, cov
    return [e for e in _within(projection, window).events if any(e.at in part for part in cov.spans)], cov


def _amount(event):
    if event.kind == "completed-sale":
        return event.merchandise_cents - event.discount_cents
    return -event.refund_cents


def cost_lines(projection, window, now):
    """Return the signed cents already counted in net sales, plus eligible units for costing.

    No qualified cost basis exists for adjustments. Keep their signed amounts in coverage.
    """
    events, cov = _counted(projection, window, now)
    if events is None:
        return None, cov, _why(cov)
    return tuple((_amount(e), e if e.kind == "completed-sale" else None) for e in events), cov, None


def _attribution(event, originals):
    """(item or None, category) a line is ranked under."""
    if event.kind == "completed-sale":
        return event.item, event.category
    origin = None if event.original is None else originals.get((event.key[0], event.original))
    if origin is None:
        return event.item, event.category
    if origin.item is None or event.item in (None, origin.item):
        item = origin.item if event.item is None else event.item
    else:
        item = None                  # both known and different: not attributed
    return item, origin.category if event.category == UNKNOWN_CATEGORY else event.category


def ranking(projection, window, now, by="item"):
    """The Ranking of net item sales by item or category over `window` (a periods.Range, or None)."""
    if by not in RANK_BY:
        raise ValueError("unknown ranking")
    events, cov = _counted(projection, window, now)
    if events is None:
        return Ranking(by, "unavailable", _why(cov), cov)
    originals = {e.key: e for e in projection.events if e.kind == "completed-sale"}
    sums, lines, loose, loose_cents = {}, {}, 0, 0
    for event in events:
        item, category = _attribution(event, originals)
        key = item if by == "item" else category
        if key is None:
            loose, loose_cents = loose + 1, loose_cents + _amount(event)
            continue
        sums[key] = sums.get(key, 0) + _amount(event)
        lines[key] = lines.get(key, 0) + 1
    rows = sorted((Rank(key, net, lines[key]) for key, net in sums.items()), key=lambda r: (-r.net, r.key))
    return Ranking(by, "shown", None, cov, tuple(rows), loose, loose_cents)


def series(projection, span, now):
    """(Point, ...) per chart bucket of periods.Bounds `span` at its grain; empty when the period has no range."""
    bucket_list = periods.buckets(span.current, span.grain)
    groups = [[] for _ in bucket_list]
    for event in projection.events:
        index = periods.bucket_index(bucket_list, event.at) if bucket_list else None
        if index is not None:
            groups[index].append(event)
    points = []
    for bucket, group in zip(bucket_list, groups):
        got = _measures(replace(projection, events=tuple(group)), Range(bucket.start, bucket.end), now)
        (net, cov), (orders, orders_cov) = got["net"], got["orders"]
        points.append(Point(bucket, _shown(net, cov), _shown(orders, orders_cov), cov))
    return tuple(points)


def profile(projection, window, now, by="hour"):
    """The Profile of net item sales and orders by Pacific hour of day or weekday over `window`."""
    if by not in PROFILE_BY:
        raise ValueError("unknown profile")
    events, cov = _counted(projection, window, now)
    if events is None:
        return Profile(by, "unavailable", _why(cov), cov)
    orders, orders_cov = _measures(projection, window, now)["orders"]
    with_orders = _shown(orders, orders_cov) is not None
    size = 24 if by == "hour" else 7
    nets, order_keys = [0] * size, [set() for _ in range(size)]
    for event in events:
        local = event.at.astimezone(PACIFIC)
        index = local.hour if by == "hour" else local.weekday()
        nets[index] += _amount(event)
        if event.kind == "completed-sale":
            order_keys[index].add(event.order)
    slots = tuple(Slot(i, nets[i], len(order_keys[i]) if with_orders else None) for i in range(size))
    return Profile(by, "shown", None, cov, slots)
