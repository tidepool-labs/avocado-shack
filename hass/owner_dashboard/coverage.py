"""Per-metric source coverage for the owner dashboard (AGE-596, Spec Kit task T006; data model SourceCoverage.spans,
SourceCoverage.state, SourceCoverage.freshness and SourceCoverage.asOf).

Coverage is the set of [start, end) spans a source PROVES complete for one metric, by its own evidence; records being
present never prove it. Against a period's range a metric is:
  measured / estimated - the whole range is covered (the basis says which);
  partial              - only some of it is: the value is a subtotal for the covered dates, the gaps are listed, and an
                         estimated basis is kept as a label;
  unavailable          - none of it is, or there is no range. The value is absent, never zero.
Freshness is separate from state: fresh, stale, unreachable (the last attempt failed; the older value may still show),
expired (too old to quote) or unknown (no qualified ceiling, or a stamp that cannot be trusted). As-of is the last
SUCCESSFUL read: a failed attempt never advances it. An expired value, or one whose stamp cannot be trusted, is
withheld outright (quotable): shown() gives None and compare() does not compare it, whatever its coverage.

A comparison is made only when both ranges are fully covered on the same basis; All time is not applicable; no percent
is given against a zero or negative baseline. Money and quantities are exact (int or Decimal), never float.
"""
from dataclasses import dataclass
from decimal import Decimal

from hass.clover import reads

from .periods import Range, utc

BASES = ("measured", "estimated")
STATES = BASES + ("partial", "unavailable")
FRESHNESS = ("fresh", "stale", "unreachable", "expired", "unknown")
_INVENTORY = {"fresh": "fresh", "stale": "stale", "unreachable": "unreachable", "too-old": "expired"}


def spans(proven):
    """Proven coverage as ordered, non-overlapping Ranges: each (start, end) pair must be aware with start < end;
    overlapping or touching spans merge. Bad evidence is refused, not repaired."""
    pairs = []
    for start, end in proven:
        start, end = utc(start), utc(end)
        if not start < end:
            raise ValueError("a coverage span must end after it starts")
        pairs.append((start, end))
    merged = []
    for start, end in sorted(pairs):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return tuple(Range(s, e) for s, e in merged)


def covered_parts(span_list, window):
    """The parts of `window` inside the spans, in order."""
    parts = (Range(max(s.start, window.start), min(s.end, window.end)) for s in span_list)
    return tuple(p for p in parts if p.start < p.end)


def gaps(span_list, window):
    """The parts of `window` NOT inside the spans, in order."""
    out, cursor = [], window.start
    for part in covered_parts(span_list, window):
        if cursor < part.start:
            out.append(Range(cursor, part.start))
        cursor = part.end
    if cursor < window.end:
        out.append(Range(cursor, window.end))
    return tuple(out)


@dataclass(frozen=True)
class SourceCoverage:
    state: str                  # one of STATES
    basis: "str | None"         # measured | estimated; None when unavailable
    spans: tuple                # covered parts of the window (Ranges)
    gaps: tuple                 # uncovered parts of the window (Ranges)
    freshness: str              # one of FRESHNESS
    as_of: "object | None"      # last successful read, an aware UTC datetime, or None
    reason: "str | None" = None


def assess(proven, window, *, basis="measured", freshness="unknown", as_of=None):
    """The SourceCoverage of one metric over `window` (a Range, or None when the period has no range)."""
    if basis not in BASES:
        raise ValueError("unknown basis")
    if freshness not in FRESHNESS:
        raise ValueError("unknown freshness")
    as_of = None if as_of is None else utc(as_of)
    span_list = spans(proven)
    if window is None:
        return SourceCoverage("unavailable", None, (), (), freshness, as_of, "no proven coverage")
    if not window.start < window.end:
        return SourceCoverage("unavailable", None, (), (), freshness, as_of, "nothing has elapsed in this period yet")
    inside, missing = covered_parts(span_list, window), gaps(span_list, window)
    if not inside:
        return SourceCoverage("unavailable", None, (), missing, freshness, as_of, "no coverage for this period")
    if missing:
        return SourceCoverage("partial", basis, inside, missing, freshness, as_of, "covers only part of this period")
    return SourceCoverage(basis, basis, inside, (), freshness, as_of)


def _exact(value):
    if value is not None and (isinstance(value, bool) or not isinstance(value, (int, Decimal))):
        raise TypeError("dashboard amounts are exact: int or Decimal")
    return value


def quotable(coverage):
    """Whether the source's freshness lets a value be shown at all. Fails closed: expired (too old to quote, e.g. a till
    count over 24 h old) and unknown with an as-of (a stamp that cannot be trusted, such as one in the future, or a
    source with no qualified ceiling) withhold it. Fresh, stale and unreachable still show, labelled; unknown with no
    as-of at all only says the source keeps no read time."""
    return coverage.freshness != "expired" and not (coverage.freshness == "unknown" and coverage.as_of is not None)


def shown(value, coverage):
    """The value to present: None when the metric is unavailable, its freshness is not quotable, or the source gave
    none; else the value - for a partial metric a subtotal of the covered dates. Zero is only ever a covered, genuine,
    quotable zero."""
    _exact(value)
    return None if coverage.state == "unavailable" or not quotable(coverage) else value


@dataclass(frozen=True)
class Comparison:
    state: str                  # compared | not-applicable | not-covered | basis-differs
    change: "object | None" = None
    percent: "Decimal | None" = None   # None against a zero or negative baseline


def compare(current, prior, current_coverage, prior_coverage):
    """Current against the preceding comparable period. `prior_coverage` is None when there is none (All time)."""
    _exact(current)
    _exact(prior)
    if prior_coverage is None:
        return Comparison("not-applicable")
    if current_coverage.state not in BASES or prior_coverage.state not in BASES or current is None or prior is None:
        return Comparison("not-covered")
    if not (quotable(current_coverage) and quotable(prior_coverage)):
        return Comparison("not-covered")
    if current_coverage.basis != prior_coverage.basis:
        return Comparison("basis-differs")
    change = current - prior
    percent = Decimal(change) * 100 / Decimal(prior) if prior > 0 else None
    return Comparison("compared", change, percent)


def inventory_freshness(as_of, now, reachable):
    """Till-count freshness with the till reader's own rules (hass.clover.reads: fresh to 20 min, not quoted after 24 h):
    fresh, stale, unreachable (last attempt failed) or expired; unknown with no successful read or a stamp in the
    future beyond ordinary clock skew (fail closed: never quoted as current)."""
    now = utc(now)
    if as_of is None:
        return "unknown"
    as_of = utc(as_of)
    if as_of - now > reads.SKEW:
        return "unknown"
    state, _ = reads.freshness(reads.Snapshot((), as_of), now, reachable)
    return _INVENTORY[state]


def freshness(as_of, now, ceiling):
    """Freshness of a non-till source against its qualified ceiling (a timedelta). No ceiling (unqualified), no
    successful read or a future stamp gives unknown."""
    now = utc(now)
    if ceiling is None or as_of is None:
        return "unknown"
    age = now - utc(as_of)
    if age < -reads.SKEW:
        return "unknown"
    return "fresh" if age <= ceiling else "stale"
