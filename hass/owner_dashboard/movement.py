"""Stock movement and runway for the owner dashboard (AGE-596, Spec Kit task T015; data model StockObservation.sample;
contract owner-view "Inventory and stock movement"; V03-V04).

OBSERVED STOCK DECREASES (the proxy) come from the till cache's own per-read counts (hass.clover.cache.history, read only,
same-till only), never from sales. They include stock edits, breakage and recounts: the proxy is always labelled LABEL and
is never a sale, an order or a profit. For one item, a pair is two CONSECUTIVE reads that both hold a good (finite) count
and are at most MAX_GAP apart; only a positive difference counts (a restock is never a negative sale). A pair counts in a
period only when its whole interval [first read, second read] lies inside the period's [start, end): a drop that
straddles a boundary belongs to neither side. Coverage is the union of the intervals of the pairs actually COUNTED: per
row for that item, per unit total for the pairs counted for every row of that unit (the total sums only those), and for
the panel the pairs counted for every row. A gap (a failed or missed sync, a pause, a missing count, an item edit) is
shown as a gap and never as zero.

Historical units are not recorded per read. A pair is comparable only when the item's record has not changed since the
pair began (its till modified time, from the coherent current snapshot, is known and no later than the first read), so
the current unit was its unit then; otherwise the pair is left out, and an item with no comparable pair is listed as
excluded, not as zero. Reads newer than the snapshot are ignored (they belong to a pull the snapshot does not describe).
Totals are kept per recorded unit and never added across units; items whose till names no unit form their own group.

RUNWAY needs reconciled sales: the gate (sales_source) must have enabled `units`, its coverage must prove all of the 28
completed Pacific days before today, and every sale line of the item there must be in the item's own counted unit.
Runway = current count / (gross units sold in those days / 28), an estimate labelled with its basis; returns are not
demand. Out of stock shows out. Without a qualified source (today) no item gets an estimate: never one from the proxy.

SLOW MOVERS (T016) need reconciled sales too: the gate must have enabled `units` over the selected period, counted only
over its proven coverage there (a partial period uses its covered dates alone). Eligible items are listed, on the till
(not hidden, available) and hold a quoted count. An item whose sale lines there are all in its own counted unit and add
up to a positive gross quantity is a slow mover candidate: average gross units per covered day, lowest first, ordered
within its unit and never compared across units. An eligible item with no sale line there is listed apart as "no
recorded sales in the covered dates", never "never sold" (that needs coverage of the item's whole life, which no source
proves). Lines in another unit, or with no units, leave the item uncertain. Without a qualified source (today) there is
no list.

Pure apart from the read-only history read: no sync, no writes, no network.
"""
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from hass.clover import cache
from hass.clover.mapper import norm_name

from . import coverage, sales_source
from .periods import PACIFIC, Range, bounds, local_instant, utc

LABEL = "Observed stock decreases \u2014 includes stock edits; not sales"
MAX_GAP = timedelta(minutes=35)      # about two ordinary sync intervals (contract owner-view)
DEMAND_DAYS = 28
EXCLUDED = ("no-count-now", "item-changed", "no-comparable-pair")
NO_RUNWAY = ("counts-not-quoted", "no-count", "no-sales-source", "units-not-reconciled", "history-incomplete",
             "unit-uncertain", "no-demand")


@dataclass(frozen=True)
class Sample:
    """StockObservation.sample: one good count of one item at one read."""
    at: object                       # aware UTC instant of the read
    on_hand: Decimal                 # finite count in the item's recorded unit


@dataclass(frozen=True)
class MovementRow:
    key: str                         # stable till item id
    name: str
    unit: "str | None"               # the item's recorded count unit; None when the till names none
    decrease: Decimal                # sum of positive drops over the counted pairs (0 is a covered, genuine zero)
    pairs: int                       # pairs counted
    left_out: int                    # in-period pairs not comparable (item changed, a missing or unreadable count)
    coverage: coverage.SourceCoverage   # exactly the intervals of the counted pairs (left-out pairs are gaps)


@dataclass(frozen=True)
class Movement:
    label: str
    state: str                       # shown | unavailable
    reason: "str | None"
    coverage: coverage.SourceCoverage   # intervals counted for EVERY row (a gap if any row's pair was left out)
    rows: tuple                      # MovementRow per item with at least one counted pair, label order
    totals: tuple                    # ((unit or None, Decimal or None, SourceCoverage), ...): per unit, never across
    #                                  units; summed only over the pairs counted for every row of that unit, with
    #                                  exactly those intervals as its coverage (None when the rows share no pair)
    excluded: tuple                  # ((key, name, reason), ...) every counted item with no counted pair; in EXCLUDED
    unlisted: int = 0                # history items not in the current snapshot: no verified metadata, never shown


def _reads(history, through):
    """[(at, {key: Decimal})] in time order, only reads with a valid stamp no later than `through` (the snapshot)."""
    out = []
    for taken, counts in history:
        try:
            at = utc(taken)
        except ValueError:
            continue
        if at <= through:
            out.append((at, counts))
    return sorted(out, key=lambda read: read[0])


def _good(value):
    return isinstance(value, Decimal) and value.is_finite()


def _unit_key(unit):
    return (unit is not None, unit or "")


def samples(view, history, key):
    """StockObservation.sample: the good counts of listed item `key`, one per read, oldest first; reads newer than the
    snapshot, missing and unreadable counts are left out (never zero). Empty for an item not in a quoted snapshot."""
    if view.state != "shown" or not view.counts_quoted or key not in {i.key for i in view.items}:
        return ()
    return tuple(Sample(at, counts[key]) for at, counts in _reads(history, view.as_of) if _good(counts.get(key)))


def observed(view, history, window):
    """The Movement over `window` (a periods.Range, or None) from the current InventoryView and the cache history
    ([(taken, {item id: count})], hass.clover.cache.history)."""
    def unavailable(reason, fresh="unknown", as_of=None):
        cov = coverage.SourceCoverage("unavailable", None, (), () if window is None else (window,), fresh, as_of, reason)
        return Movement(LABEL, "unavailable", reason, cov, (), (), ())
    if view.state != "shown":
        return unavailable("no till snapshot", view.freshness, view.as_of)
    if not view.counts_quoted:
        return unavailable("till counts not quoted", view.freshness, view.as_of)
    reads = _reads(history, view.as_of)
    pairs = [(a, b, before, after) for (a, before), (b, after) in zip(reads, reads[1:])
             if b - a <= MAX_GAP and window is not None and window.start <= a and b < window.end]

    def assess(counted):
        """The estimated coverage of exactly the pairs (by index) a value was counted over."""
        return coverage.assess([pairs[n][:2] for n in counted], window, basis="estimated", freshness=view.freshness,
                               as_of=view.as_of)

    def common(group):
        """The pairs counted for every row in `group`: the only intervals a sum over the group is complete for."""
        return sorted(set.intersection(*(set(drops[r.key]) for r in group))) if group else []

    rows, excluded, drops = [], [], {}
    for item in view.items:
        if item.count_state == "no-count":
            excluded.append((item.key, item.name, "no-count-now"))
            continue
        counted, left, changed = {}, 0, 0
        for n, (a, b, before, after) in enumerate(pairs):
            first, second = before.get(item.key), after.get(item.key)
            if item.modified is None or item.modified > a:
                changed += 1
            elif _good(first) and _good(second):
                counted[n] = max(first - second, Decimal(0))
                continue
            left += 1
        if counted:
            drops[item.key] = counted
            rows.append(MovementRow(item.key, item.name, item.unit, sum(counted.values(), Decimal(0)), len(counted),
                                    left, assess(counted)))
        else:       # no pair at all (one read, no history, only gaps) is still listed, never dropped or zero
            excluded.append((item.key, item.name, "item-changed" if changed else "no-comparable-pair"))
    totals = []
    for unit in sorted({row.unit for row in rows}, key=_unit_key):
        group = [row for row in rows if row.unit == unit]
        shared = common(group)
        value = sum((drops[row.key][n] for row in group for n in shared), Decimal(0)) if shared else None
        totals.append((unit, value, assess(shared)))
    unlisted = len({k for _, counts in reads for k in counts} - {i.key for i in view.items})
    return Movement(LABEL, "shown", None, assess(common(rows)), tuple(rows), tuple(totals), tuple(excluded), unlisted)


def load(state, identity, view, window):
    """observed() over the configured till's private cache history (read only; another till's history is empty)."""
    return observed(view, cache.history(state, identity), window)


def period_window(history, key, now):
    """The current range of period `key` at page instant `now` for the proxy; All time starts at the earliest good read
    (no read: no range)."""
    reads = _reads(history, utc(now))
    return bounds(key, now, reads[0][0] if reads else None).current


def load_period(state, identity, view, key, now):
    """observed() over period `key` at `now` from the configured till's private cache history (read only)."""
    history = cache.history(state, identity)
    return observed(view, history, period_window(history, key, now))


@dataclass(frozen=True)
class Runway:
    state: str                       # estimate | out | none
    days: "Decimal | None" = None    # estimate only: current count / average gross units per day
    per_day: "Decimal | None" = None
    reason: "str | None" = None      # one of NO_RUNWAY when none
    basis: "Range | None" = None     # the demand days the estimate rests on


def demand_window(now):
    """The DEMAND_DAYS completed Pacific days before the Pacific day of `now`, as a Range."""
    today = utc(now).astimezone(PACIFIC).date()
    return Range(local_instant(today - timedelta(days=DEMAND_DAYS)), local_instant(today))


def runways(view, projection, now):
    """{item key: Runway} for every listed item, from the current InventoryView and a sales_source Projection."""
    window = demand_window(now)
    q = projection.qualification
    fresh = coverage.freshness(q.as_of, now, q.ceiling)
    if projection.refused is not None:
        blocked = "no-sales-source"
    elif "units" not in projection.enabled:
        blocked = "units-not-reconciled"
    else:
        cov = coverage.assess(q.spans, window, freshness=fresh, as_of=q.as_of)
        clean = not any(at in window for at in projection.conflicts)
        stamped = q.as_of is not None      # quotable() lets an unstamped source through; a runway needs its stamp
        blocked = None if cov.state == "measured" and stamped and coverage.quotable(cov) and clean else \
            "history-incomplete"
    sales = [e for e in projection.events if e.kind == "completed-sale" and e.at in window] if blocked is None else []
    out = {}
    for item in view.items:
        if not view.counts_quoted:
            out[item.key] = Runway("none", reason="counts-not-quoted")
        elif item.on_hand is None:
            out[item.key] = Runway("none", reason="no-count")
        elif item.on_hand <= 0:
            out[item.key] = Runway("out")
        elif blocked is not None:
            out[item.key] = Runway("none", reason=blocked)
        else:
            out[item.key] = _estimate(item, [e for e in sales if e.item == item.key], window)
    return out


def _estimate(item, lines, window):
    if item.unit is None or any(e.units is None or e.unit != item.unit for e in lines):
        return Runway("none", reason="unit-uncertain", basis=window)
    gross = sum((e.units for e in lines), Decimal(0))
    if gross <= 0:
        return Runway("none", reason="no-demand", basis=window)
    per_day = gross / DEMAND_DAYS
    return Runway("estimate", item.on_hand / per_day, per_day, None, window)


@dataclass(frozen=True)
class Slow:
    key: str                         # stable till item id
    name: str
    unit: str                        # the item's counted unit, which every one of its sale lines carries
    units: Decimal                   # gross units sold in the covered dates (positive)
    per_day: Decimal                 # units / covered days


@dataclass(frozen=True)
class SlowMovers:
    state: str                       # shown | unavailable
    reason: "str | None"
    coverage: coverage.SourceCoverage
    days: "Decimal | None" = None    # covered days (elapsed time / 24 h) the averages rest on
    rows: tuple = ()                 # Slow, by unit, then lowest units per day first, ties by name and key
    unsold: tuple = ()               # ((key, name), ...) eligible items with no recorded sale in the covered dates
    uncertain: tuple = ()            # ((key, name), ...) eligible items with sale lines in another unit or none


WITHHELD = "the sales source's last update is too old or cannot be trusted"
_DAY = Decimal(86400)


def slow_movers(view, projection, window, now):
    """The SlowMovers over `window` (a periods.Range, or None) from the current InventoryView and a sales_source
    Projection at page instant `now`."""
    metric = sales_source.total(projection, "units", window, now)
    cov = metric.coverage
    if metric.value is None:
        return SlowMovers("unavailable", cov.reason, cov)
    if not coverage.quotable(cov):
        return SlowMovers("unavailable", WITHHELD, cov)
    if view.state != "shown" or not view.counts_quoted:
        return SlowMovers("unavailable", "till counts not quoted" if view.state == "shown" else "no till snapshot", cov)
    days = sum((Decimal((p.end - p.start).total_seconds()) for p in cov.spans), Decimal(0)) / _DAY
    lines = {}
    for event in projection.events:
        if event.kind == "completed-sale" and event.item is not None and any(event.at in p for p in cov.spans):
            lines.setdefault(event.item, []).append(event)
    rows, unsold, uncertain = [], [], []
    for item in sorted(view.items, key=lambda i: (norm_name(i.name), i.key)):
        if not item.actionable or item.on_hand is None:
            continue
        sold = lines.get(item.key, [])
        if not sold:
            unsold.append((item.key, item.name))
        elif item.unit is None or any(e.units is None or e.unit != item.unit for e in sold):
            uncertain.append((item.key, item.name))
        else:
            gross = sum((e.units for e in sold), Decimal(0))
            if gross > 0:
                rows.append(Slow(item.key, item.name, item.unit, gross, gross / days))
            else:
                unsold.append((item.key, item.name))
    rows.sort(key=lambda r: (r.unit, r.per_day, norm_name(r.name), r.key))
    return SlowMovers("shown", None, cov, days, tuple(rows), tuple(unsold), tuple(uncertain))
