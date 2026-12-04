"""Pacific business periods for the owner dashboard (AGE-596, Spec Kit task T006; data model Period.key, Period.bounds).

One selector drives every time-based panel: today, this week (Monday start), this month, year to date, or all time. Each
resolves to a half-open UTC range [start, end): start at a Pacific midnight, end at the frozen page instant `now`
(exclusive). Periods are built from Pacific calendar dates, never from fixed 24-hour steps, so a clock change never moves
an event into the wrong business day.

Comparison: the preceding day, week, month or year through the SAME civil day index and local clock time, capped at
that period's own end (a shorter month or a non-leap year). A comparison endpoint that falls in the spring-forward gap
resolves to the first valid instant after the gap; an ambiguous one keeps the current fold (the first occurrence when
the current endpoint is unambiguous). All time has no preceding period: comparison is not applicable. It starts at the
metric's earliest proven coverage, which the caller supplies; with none it has no range at all.

Pure: no source reads. An unknown period key is refused, never retargeted to the default.
"""
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
KEYS = ("today", "week", "month", "ytd", "all")
DEFAULT = "today"
GRAIN = {"today": "hour", "week": "day", "month": "day", "ytd": "month", "all": "month"}
COMPARISON = {"today": "previous day", "week": "previous week", "month": "previous month", "ytd": "previous year",
              "all": "not applicable"}
MIDNIGHT = time(0)


class InvalidPeriod(ValueError):
    """An unknown period key. The message never echoes the request's value."""


def parse_key(value):
    """The period key for a request value: None (no selection) means the default; anything not exactly a key is refused."""
    if value is None:
        return DEFAULT
    if isinstance(value, str) and value in KEYS:
        return value
    raise InvalidPeriod("unknown period")


def utc(moment):
    """`moment` as a UTC instant. A naive datetime has no instant, so it is refused rather than guessed."""
    if not isinstance(moment, datetime) or moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("a timezone-aware datetime is required")
    return moment.astimezone(timezone.utc)


def _offset(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).astimezone(PACIFIC).utcoffset()


def local_instant(day, clock=MIDNIGHT, fold=0):
    """The UTC instant of Pacific civil `day` at `clock`. `fold` picks the occurrence of a repeated (fall-back) time; a
    time skipped by spring-forward resolves to the first valid instant after the gap."""
    wall = datetime.combine(day, clock.replace(tzinfo=None)).replace(tzinfo=PACIFIC, fold=fold)
    instant = wall.astimezone(timezone.utc)
    if instant.astimezone(PACIFIC).replace(tzinfo=None, fold=0) == wall.replace(tzinfo=None, fold=0):
        return instant
    # In the gap: the two folds read the wall time with the offsets either side of the change; the change lies between.
    lo, hi = sorted(int(wall.replace(fold=f).astimezone(timezone.utc).timestamp()) for f in (0, 1))
    before = _offset(lo)
    while hi - lo > 1:
        mid = (lo + hi) // 2
        lo, hi = (mid, hi) if _offset(mid) == before else (lo, mid)
    return datetime.fromtimestamp(hi, timezone.utc)


@dataclass(frozen=True)
class Range:
    """A half-open UTC range [start, end)."""
    start: datetime
    end: datetime

    def __contains__(self, moment):
        return self.start <= utc(moment) < self.end


@dataclass(frozen=True)
class Bounds:
    """A resolved period. `current` is None only for All time with no proven coverage; `prior` is None when there is no
    comparable preceding period (All time)."""
    key: str
    grain: str
    comparison: str
    current: "Range | None"
    prior: "Range | None"


def _first_of_next_month(day):
    return date(day.year + day.month // 12, day.month % 12 + 1, 1)


def _starts(key, today):
    """(period start, next period start, preceding period start) as Pacific dates."""
    if key == "today":
        return today, today + timedelta(days=1), today - timedelta(days=1)
    if key == "week":
        monday = today - timedelta(days=today.weekday())
        return monday, monday + timedelta(days=7), monday - timedelta(days=7)
    if key == "month":
        first = today.replace(day=1)
        return first, _first_of_next_month(first), (first - timedelta(days=1)).replace(day=1)
    first = date(today.year, 1, 1)
    return first, date(today.year + 1, 1, 1), date(today.year - 1, 1, 1)


def bounds(key, now, earliest=None):
    """The Bounds of period `key` frozen at `now`. `earliest` is the metric's earliest proven coverage instant (All time
    only); missing or in the future, All time has no range."""
    key = parse_key(key)
    now = utc(now)
    if key == "all":
        start = None if earliest is None else utc(earliest)
        current = Range(start, now) if start is not None and start <= now else None
        return Bounds(key, GRAIN[key], COMPARISON[key], current, None)
    local = now.astimezone(PACIFIC)
    first, following, preceding = _starts(key, local.date())
    start = local_instant(first)
    current = Range(start, min(now, local_instant(following)))
    end_day = preceding + (local.date() - first)
    prior_end = start if end_day >= first else min(start, local_instant(end_day, local.time(), local.fold))
    return Bounds(key, GRAIN[key], COMPARISON[key], current, Range(local_instant(preceding), prior_end))


@dataclass(frozen=True)
class Bucket:
    """One chart/table bucket [start, end) in UTC; `local` is its Pacific start, whose offset tells a repeated hour apart."""
    start: datetime
    end: datetime
    local: datetime


def _next_boundary(moment, grain):
    if grain == "hour":   # Pacific offsets are whole hours, so Pacific hour boundaries are UTC hour boundaries
        return moment.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    day = moment.astimezone(PACIFIC).date()
    return local_instant(day + timedelta(days=1) if grain == "day" else _first_of_next_month(day))


def buckets(span, grain):
    """The `grain` (hour, day or month) buckets covering Range `span`, in order; the last is cut at the span's end. A
    spring-forward day has 23 hourly buckets and a fall-back day 25, its repeated hour told apart by offset."""
    if grain not in ("hour", "day", "month"):
        raise ValueError("unknown grain")
    if span is None:
        return ()
    out, cursor = [], span.start
    while cursor < span.end:
        end = min(_next_boundary(cursor, grain), span.end)
        out.append(Bucket(cursor, end, cursor.astimezone(PACIFIC)))
        cursor = end
    return tuple(out)


def bucket_index(bucket_list, moment):
    """The index of the one bucket holding `moment`, or None outside them all (an event at the end belongs to none)."""
    moment = utc(moment)
    i = bisect_right([b.start for b in bucket_list], moment) - 1
    return i if i >= 0 and moment < bucket_list[i].end else None
