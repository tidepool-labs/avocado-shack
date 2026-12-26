"""Owner dashboard stock movement and runway (AGE-596, Spec Kit hass-owner-dashboard V03-V04; tasks T012/T015).

Contract: the observed-stock proxy counts only positive drops between consecutive good till reads at most 125 minutes
apart whose whole interval lies inside the period, per recorded unit, under the fixed label that says it includes stock
edits and is not sales; a gap is a gap, never zero. Runway is an estimate only from reconciled sales units over all 28
completed Pacific days before today in the item's own unit; otherwise there is none.

Every expected value is written by hand from the invented reads in READS (PST = UTC-8, PDT = UTC-7), not computed by the
code under test. Believable bugs caught: a drop that straddles midnight counted on either day; a period end treated as
inclusive; a pair bridging a 150-minute gap or a missing count; a restock subtracted as a negative sale; pounds and
eaches added into one total; a pair from before an item edit (unit unknown) counted; an item with no comparable pair or
no count shown as a zero decrease or dropped from the list; coverage or a unit total claiming an interval where a row's
count was missing or its item changed; a read newer than the snapshot mixed in; an expired snapshot still quoted; the
proxy (stock edits) turned into sales or a runway; a runway from 27 covered days, from a 24-hour-step window across the
fall-back change, from an unreconciled, conflicting or unstamped source, from another unit, or with returns netted out
of demand.
Extends no existing test: test_owner_dashboard_inventory proves the snapshot, test_owner_dashboard_sales the gate.
"""
import os
import unittest
from dataclasses import fields, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from hass.clover import cache
from hass.owner_dashboard import coverage, inventory, movement, periods, sales_source
from hass.owner_dashboard.periods import Range
from hass.owner_dashboard.sales_source import Qualification, Reference
from hass.tests.owner_dashboard_fixtures import (IDENTITY, OTHER_STORE, SALES_SOURCE, item, refund_record, sale_record,
                                                 till_state)


def z(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)      # a till record with no modified time
DEC1 = z(2026, 12, 1, 18)
# key: (name, unit, last item change)
ITEMS = {
    "MV-A": ("Move A", "", DEC1),
    "MV-B": ("Move B", "lb", DEC1),
    "MV-C": ("Move C", "each", z(2026, 12, 2, 13, 20)),   # edited at the 13:20 read: earlier pairs have unknown units
    "MV-D": ("Move D", "", DEC1),
    "MV-E": ("Move E", "", DEC1),
    "MV-F": ("Move F", "", EPOCH),
    "MV-H": ("Move H", "", DEC1),                         # deleted from the till after 09:50
}
T0, T1, T2, T3 = z(2026, 12, 2, 7, 50), z(2026, 12, 2, 8, 50), z(2026, 12, 2, 9, 50), z(2026, 12, 2, 10, 50)
T4, T5, T6 = z(2026, 12, 2, 13, 20), z(2026, 12, 2, 14, 20), z(2026, 12, 2, 15, 20)   # T3 -> T4 is a 150 min gap
# Pacific Dec 2 starts 08:00 UTC: T0 is 23:50 Dec 1. None = the till kept no count; absent = not in the till.
READS = [
    (T0, {"MV-A": "20", "MV-B": "5.5", "MV-C": "10", "MV-D": "3", "MV-E": "6", "MV-F": "9", "MV-H": "5"}),
    (T1, {"MV-A": "12", "MV-B": "5.5", "MV-C": "10", "MV-D": "3", "MV-E": "6", "MV-F": "9", "MV-H": "4"}),
    (T2, {"MV-A": "10", "MV-B": "5.25", "MV-C": "7", "MV-D": "2", "MV-E": None, "MV-F": "8", "MV-H": "4"}),
    (T3, {"MV-A": "10", "MV-B": "9", "MV-C": "7", "MV-D": "2", "MV-E": "4", "MV-F": "8"}),
    (T4, {"MV-A": "4", "MV-B": "9", "MV-C": "7", "MV-D": "2", "MV-E": "4", "MV-F": "8"}),
    (T5, {"MV-A": "3", "MV-B": "8.5", "MV-C": "6", "MV-D": "1", "MV-E": "2", "MV-F": "7"}),
    (T6, {"MV-A": "3", "MV-B": "8.5", "MV-C": "6", "MV-D": None, "MV-E": "2", "MV-F": "7"}),
]
PAGE = z(2026, 12, 2, 15, 30)                   # 07:30 PST, 10 min after the last read
TODAY = Range(z(2026, 12, 2, 8), PAGE)

# By hand, Pacific Dec 2 so far (pairs T1-T2, T2-T3, T4-T5, T5-T6; T0-T1 straddles midnight, T3-T4 is a gap):
# A 2 + 0 + 1 + 0 = 3 (the 8 over midnight and the 6 over the gap are not counted); B 0.25 + restock + 0.5 = 0.75;
# C only from its 09:20 edit: 1 + 0, two pairs left out; E 2 + 0, its two pairs touching the missing 08:20 count left out.
# Each row covers exactly its counted pairs: C and E only T4-T6, although the reads T1-T3 are contiguous.
BOTH, LATE = (Range(T1, T3), Range(T4, T6)), (Range(T4, T6),)
ROWS = {   # key: (unit, decrease, pairs counted, pairs left out, covered spans)
    "MV-A": (None, Decimal("3"), 4, 0, BOTH),
    "MV-B": ("lb", Decimal("0.75"), 4, 0, BOTH),
    "MV-C": ("each", Decimal("1"), 2, 2, LATE),
    "MV-E": (None, Decimal("2"), 2, 2, LATE),
}
EXCLUDED = (("MV-D", "Move D", "no-count-now"), ("MV-F", "Move F", "item-changed"))
# Per-unit totals sum only the pairs counted for EVERY row of the unit: no unit = A + E over T4-T6 only = 1 + 2 = 3
# (not A's 3 + E's 2 = 5, which would hide E's missing T1-T3); each = C 1 over T4-T6; lb = B 0.75 over both spans.
TOTALS = ((None, Decimal("3"), "partial", LATE), ("each", Decimal("1"), "partial", LATE),
          ("lb", Decimal("0.75"), "partial", BOTH))
# No comparable pair anywhere (no history, one read, or only a gap): every counted item is listed, none vanishes.
NO_PAIR = (("MV-A", "Move A", "no-comparable-pair"), ("MV-B", "Move B", "no-comparable-pair"),
           ("MV-C", "Move C", "no-comparable-pair"), ("MV-D", "Move D", "no-count-now"),
           ("MV-E", "Move E", "no-comparable-pair"), ("MV-F", "Move F", "no-comparable-pair"))


def pulls():
    return [(at, [item(k, ITEMS[k][0], stock, unit_name=ITEMS[k][1], modified=ITEMS[k][2]) for k, stock in counts.items()])
            for at, counts in READS]


def files(state):
    out = {}
    for root, _, names in os.walk(state):
        for name in names:
            path = os.path.join(root, name)
            with open(path, "rb") as f:
                out[path] = (f.read(), os.stat(path).st_mtime_ns)
    return out


def rows_of(result):
    return {r.key: (r.unit, r.decrease, r.pairs, r.left_out, r.coverage.spans) for r in result.rows}


def totals_of(result):
    return tuple((unit, value, cov.state, cov.spans) for unit, value, cov in result.totals)


class ObservedDecreases(unittest.TestCase):
    def setUp(self):
        self._cm = till_state(*pulls())
        self.state = self._cm.__enter__()
        self.addCleanup(self._cm.__exit__, None, None, None)
        self.view = inventory.load(self.state, IDENTITY, PAGE)
        self.history = cache.history(self.state, IDENTITY)

    def test_today_counts_only_contained_consecutive_pairs_per_unit(self):
        self.assertEqual(periods.bounds("today", PAGE).current, TODAY)
        before = files(self.state)
        got = movement.load(self.state, IDENTITY, self.view, TODAY)
        self.assertEqual(files(self.state), before)                      # read only
        self.assertEqual((got.state, got.label), ("shown", "Observed stock decreases \u2014 includes stock edits; not sales"))
        self.assertEqual(rows_of(got), ROWS)
        self.assertEqual([r.key for r in got.rows], ["MV-A", "MV-B", "MV-C", "MV-E"])
        self.assertEqual(got.excluded, EXCLUDED)
        self.assertEqual(totals_of(got), TOTALS)
        self.assertEqual(got.unlisted, 1)                                # MV-H: history only, never shown
        self.assertEqual(movement.observed(self.view, self.history, Range(T3, PAGE)).unlisted, 0)
        cov = got.coverage                                               # counted for every row: T4-T6 only
        self.assertEqual((cov.state, cov.basis, cov.freshness, cov.as_of), ("partial", "estimated", "fresh", T6))
        self.assertEqual(cov.spans, LATE)
        self.assertEqual(cov.gaps, (Range(TODAY.start, T4), Range(T6, PAGE)))

    def test_missing_counts_and_item_edits_are_gaps_even_between_contiguous_reads(self):
        got = {r.key: r.coverage for r in movement.observed(self.view, self.history, TODAY).rows}
        for key in ("MV-C", "MV-E"):        # C edited at T4, E without a count at T2: T1-T3 is a gap for both
            self.assertEqual((got[key].state, got[key].gaps), ("partial", (Range(TODAY.start, T4), Range(T6, PAGE))))
        self.assertEqual(got["MV-A"].gaps, (Range(TODAY.start, T1), Range(T3, T4), Range(T6, PAGE)))
        # Contiguous reads T1-T2-T3 only: E (both pairs touch its missing count) and C (edited later) are listed out,
        # and nothing claims their interval.
        short = movement.observed(self.view, self.history, Range(T1, T3 + timedelta(minutes=1)))
        self.assertEqual(rows_of(short), {"MV-A": (None, Decimal("2"), 2, 0, (Range(T1, T3),)),
                                          "MV-B": ("lb", Decimal("0.25"), 2, 0, (Range(T1, T3),))})
        self.assertEqual(short.excluded, (("MV-C", "Move C", "item-changed"), ("MV-D", "Move D", "no-count-now"),
                                          ("MV-E", "Move E", "no-comparable-pair"), ("MV-F", "Move F", "item-changed")))
        self.assertEqual(totals_of(short), ((None, Decimal("2"), "partial", (Range(T1, T3),)),
                                            ("lb", Decimal("0.25"), "partial", (Range(T1, T3),))))

    def test_items_with_no_comparable_pair_are_listed_not_dropped(self):
        cases = {"no history": ([], TODAY), "one read": (self.history[-1:], TODAY),
                 "only a gap": (self.history, Range(T3, T4 + timedelta(minutes=1)))}
        for name, (history, window) in cases.items():
            with self.subTest(name):
                got = movement.observed(self.view, history, window)
                self.assertEqual((got.state, got.rows, got.totals, got.coverage.state), ("shown", (), (), "unavailable"))
                self.assertEqual(got.excluded, NO_PAIR)

    def test_a_drop_over_midnight_belongs_to_neither_day(self):
        yesterday = Range(z(2026, 12, 1, 8), z(2026, 12, 2, 8))
        got = movement.observed(self.view, self.history, yesterday)
        self.assertEqual((got.rows, got.coverage.state), ((), "unavailable"))   # A's 8 between T0 and T1 is nowhere
        over = Range(T0, T1 + timedelta(minutes=1))
        self.assertEqual(movement.observed(self.view, self.history, over).rows[0].decrease, Decimal("8"))

    def test_the_period_end_is_exclusive(self):
        got = movement.observed(self.view, self.history, Range(T1, T3))   # T2-T3 ends AT the end: not inside
        self.assertEqual(rows_of(got)["MV-A"], (None, Decimal("2"), 1, 0, (Range(T1, T2),)))
        self.assertEqual(got.coverage.spans, (Range(T1, T2),))

    def test_samples_skip_missing_counts_and_reads_after_the_snapshot(self):
        later = self.history + [(T6 + timedelta(minutes=5), {"MV-A": Decimal("0"), "MV-E": Decimal("0")})]
        self.assertEqual(movement.samples(self.view, later, "MV-E"), tuple(
            movement.Sample(at, Decimal(v)) for at, v in ((T0, 6), (T1, 6), (T3, 4), (T4, 4), (T5, 2), (T6, 2))))
        self.assertEqual(rows_of(movement.observed(self.view, later, Range(TODAY.start, PAGE + timedelta(hours=1)))),
                         ROWS)
        self.assertEqual(movement.samples(self.view, self.history, "MV-H"), ())     # not in the snapshot

    def test_expired_snapshot_and_another_till_show_no_decreases(self):
        expired = inventory.load(self.state, IDENTITY, T6 + timedelta(hours=25))
        got = movement.observed(expired, self.history, TODAY)
        self.assertEqual((got.state, got.reason, got.rows, got.totals), ("unavailable", "till counts not quoted", (), ()))
        self.assertIsNone(coverage.shown(Decimal(0), got.coverage))
        other = movement.load(self.state, OTHER_STORE, self.view, TODAY)
        self.assertEqual((other.rows, other.coverage.state), ((), "unavailable"))
        wrong = inventory.load(self.state, OTHER_STORE, PAGE)
        self.assertEqual(movement.observed(wrong, self.history, TODAY).state, "unavailable")

    def test_stock_edits_never_become_sales_or_runway(self):
        got = movement.observed(self.view, self.history, TODAY)
        self.assertTrue(got.label.endswith("includes stock edits; not sales"))
        names = {f.name for cls in (movement.Movement, movement.MovementRow) for f in fields(cls)}
        self.assertFalse({n for n in names if "sale" in n or "order" in n or "revenue" in n})
        none = sales_source.current()
        self.assertIsNone(sales_source.total(none, "units", TODAY, PAGE).value)
        runway = movement.runways(self.view, none, PAGE)
        self.assertEqual({r.state for r in runway.values()}, {"none"})
        self.assertEqual({r.reason for k, r in runway.items() if k != "MV-D"}, {"no-sales-source"})


NOW_R = z(2026, 11, 20, 20)                     # 12:00 PST Nov 20
# 28 completed Pacific days Oct 23 - Nov 19: from 00:00 PDT Oct 23 to 00:00 PST Nov 20 (fall-back on Nov 1 in between,
# so the range is 28 days and one hour; a 28 x 24 h step back from Nov 20 08:00 would start an hour late).
DEMAND = Range(z(2026, 10, 23, 7), z(2026, 11, 20, 8))
NOV10 = Range(z(2026, 11, 10, 8), z(2026, 11, 11, 8))
RUNWAY_ROWS = [
    item("R-EACH", "Run Each", "10", unit_name="each", modified=z(2026, 10, 1)),
    item("R-OUT", "Run Out", "0", unit_name="each", modified=z(2026, 10, 1)),
    item("R-LB", "Run Pounds", "4", unit_name="lb", modified=z(2026, 10, 1)),
    item("R-NOUNIT", "Run No Unit", "5", modified=z(2026, 10, 1)),
    item("R-IDLE", "Run Idle", "5", unit_name="each", modified=z(2026, 10, 1)),
    item("R-NOCOUNT", "Run No Count", None, unit_name="each", modified=z(2026, 10, 1)),
]
SALES = [
    sale_record("S-R1", "O-1", z(2026, 10, 23, 7, 30), 200, item="R-EACH", units="2"),    # 00:30 PDT, first day
    sale_record("S-R2", "O-2", z(2026, 11, 1, 9, 30), 500, item="R-EACH", units="5"),
    sale_record("S-R3", "O-3", z(2026, 11, 20, 7, 59), 700, item="R-EACH", units="7"),    # 23:59 PST Nov 19
    sale_record("S-R4", "O-4", z(2026, 11, 20, 8, 30), 9900, item="R-EACH", units="100"),  # today: not complete
    sale_record("S-R5", "O-5", z(2026, 10, 23, 6, 30), 5000, item="R-EACH", units="50"),  # 23:30 PDT Oct 22
    sale_record("S-R6", "O-6", z(2026, 11, 10, 19), 200, item="R-LB", units="2"),         # sold in each, counted in lb
    sale_record("S-R7", "O-7", z(2026, 11, 10, 19, 5), 100, item="R-NOUNIT", units="1"),
    refund_record("F-R1", z(2026, 11, 12, 19), 300, item="R-EACH", units="3"),            # a return is not demand
]
SPANS = ((z(2026, 10, 20, 7), z(2026, 11, 20, 19, 50)),)
QUAL = Qualification(SALES_SOURCE, "USD", frozenset({"units"}), SPANS, z(2026, 11, 20, 19, 50), timedelta(hours=1))
NOV10_UNITS = Reference("units", NOV10, {"each": Decimal(3)})      # S-R6 + S-R7, by hand
# R-EACH: 2 + 5 + 7 = 14 each over 28 days = 0.5 a day; 10 on hand / 0.5 = 20 days.
EXPECTED = {
    "R-EACH": movement.Runway("estimate", Decimal(20), Decimal("0.5"), None, DEMAND),
    "R-OUT": movement.Runway("out"),
    "R-LB": movement.Runway("none", reason="unit-uncertain", basis=DEMAND),
    "R-NOUNIT": movement.Runway("none", reason="unit-uncertain", basis=DEMAND),
    "R-IDLE": movement.Runway("none", reason="no-demand", basis=DEMAND),
    "R-NOCOUNT": movement.Runway("none", reason="no-count"),
}


def projection(records=SALES, qualification=QUAL, references=(NOV10_UNITS,)):
    return sales_source.reconcile(sales_source.normalize(records, qualification), references)


class Runway(unittest.TestCase):
    def setUp(self):
        self._cm = till_state((NOW_R - timedelta(minutes=5), RUNWAY_ROWS))
        state = self._cm.__enter__()
        self.addCleanup(self._cm.__exit__, None, None, None)
        self.view = inventory.load(state, IDENTITY, NOW_R)
        self.expired = inventory.load(state, IDENTITY, NOW_R + timedelta(hours=25))

    def test_estimate_from_28_full_pacific_days_of_gross_units_in_the_counted_unit(self):
        self.assertEqual(movement.demand_window(NOW_R), DEMAND)
        proj = projection()
        self.assertEqual(proj.enabled, frozenset({"units"}))
        self.assertEqual(movement.runways(self.view, proj, NOW_R), EXPECTED)

    def test_partial_history_gives_no_runway(self):
        late = Qualification(SALES_SOURCE, "USD", frozenset({"units"}), ((z(2026, 10, 23, 8), SPANS[0][1]),),
                             QUAL.as_of, QUAL.ceiling)        # the first demand hour is not proven
        got = movement.runways(self.view, projection(qualification=late), NOW_R)
        self.assertEqual({k: (r.state, r.reason) for k, r in got.items()}, {
            "R-EACH": ("none", "history-incomplete"), "R-OUT": ("out", None), "R-LB": ("none", "history-incomplete"),
            "R-NOUNIT": ("none", "history-incomplete"), "R-IDLE": ("none", "history-incomplete"),
            "R-NOCOUNT": ("none", "no-count")})

    def test_unreconciled_conflicting_or_absent_sales_give_no_runway(self):
        conflict = SALES + [sale_record("S-R2", "O-2", z(2026, 11, 1, 9, 30), 500, item="R-EACH", units="6")]
        cases = {
            "no source": (sales_source.current(), "no-sales-source"),
            "reference mismatch": (projection(references=(Reference("units", NOV10, {"each": Decimal(4)}),)),
                                   "units-not-reconciled"),
            "units not claimed": (projection(qualification=replace(QUAL, components=frozenset({"orders"}))),
                                  "units-not-reconciled"),
            "conflicting revision": (projection(records=conflict), "history-incomplete"),
            "untrusted stamp": (projection(qualification=replace(QUAL, ceiling=None)), "history-incomplete"),
            "no source stamp": (projection(qualification=replace(QUAL, as_of=None)), "no-sales-source"),
            # reconciled and fully covered, but the stamp is gone (a projection built past the gate): still none
            "stamp missing after the gate": (replace(projection(), qualification=replace(QUAL, as_of=None)),
                                             "history-incomplete"),
        }
        for name, (proj, reason) in cases.items():
            with self.subTest(name):
                got = movement.runways(self.view, proj, NOW_R)
                self.assertEqual(got["R-EACH"], movement.Runway("none", reason=reason))
                self.assertEqual(got["R-OUT"], movement.Runway("out"))

    def test_expired_counts_give_no_runway(self):
        got = movement.runways(self.expired, projection(), NOW_R + timedelta(hours=25))
        self.assertEqual({(r.state, r.reason) for r in got.values()}, {("none", "counts-not-quoted")})

    def test_a_recent_change_cannot_prove_28_days_of_history_for_that_item(self):
        for changed in (None, DEMAND.start + timedelta(seconds=1), DEMAND.start):
            view = replace(self.view, items=tuple(replace(i, modified=changed) for i in self.view.items))
            estimate = movement.runways(view, projection(), NOW_R)["R-EACH"]
            self.assertEqual(estimate.days, Decimal(20) if changed == DEMAND.start else None)


# T016 slow movers. Week Tue Nov 10 00:00 PST to Tue Nov 17 00:00 PST: exactly 7 days (no clock change inside).
WEEK = Range(z(2026, 11, 10, 8), z(2026, 11, 17, 8))
FIRST4 = Range(z(2026, 11, 10, 8), z(2026, 11, 14, 8))           # the first 4 days of WEEK
SLOW_ROWS = [
    item("SL-A", "Slow A", "10", unit_name="each", modified=z(2026, 10, 1)),
    item("SL-B", "Slow B", "10", unit_name="each", modified=z(2026, 10, 1)),
    item("SL-LB", "Slow Pounds", "4", unit_name="lb", modified=z(2026, 10, 1)),
    item("SL-MIX", "Slow Mixed", "5", unit_name="each", modified=z(2026, 10, 1)),
    item("SL-NONE", "Slow Unsold", "5", unit_name="each", modified=z(2026, 10, 1)),
    item("SL-HIDE", "Slow Hidden", "5", unit_name="each", modified=z(2026, 10, 1), hidden=True),
    item("SL-NOCOUNT", "Slow No Count", None, unit_name="each", modified=z(2026, 10, 1)),
    item("SL-OUT", "Slow Out", "0", unit_name="each", modified=z(2026, 10, 1)),
]
SLOW_SALES = [
    sale_record("SL-1", "SO-1", z(2026, 11, 11, 19), 600, item="SL-A", units="6"),
    sale_record("SL-2", "SO-2", z(2026, 11, 15, 19), 800, item="SL-A", units="8"),
    sale_record("SL-3", "SO-3", z(2026, 11, 12, 19), 350, item="SL-B", units="3.5"),
    sale_record("SL-4", "SO-4", z(2026, 11, 16, 19), 175, item="SL-LB", unit="lb", units="1.75"),
    sale_record("SL-5", "SO-5", z(2026, 11, 11, 20), 100, item="SL-MIX", units="1"),
    sale_record("SL-6", "SO-6", z(2026, 11, 16, 20), 100, item="SL-MIX", unit="lb", units="1"),
    sale_record("SL-7", "SO-7", z(2026, 11, 13, 19), 700, item="SL-HIDE", units="7"),
    sale_record("SL-8", "SO-8", z(2026, 11, 13, 20), 700, item="SL-OUT", units="7"),
    sale_record("SL-9", "SO-9", z(2026, 11, 17, 8), 9900, item="SL-B", units="99"),       # at the end: not inside
    refund_record("SL-R", z(2026, 11, 12, 21), 200, original="SL-1", item="SL-A", units="2"),  # a return is not demand
]
NOW_S = z(2026, 11, 20, 20)
SLOW_QUAL = Qualification(SALES_SOURCE, "USD", frozenset({"units"}), ((z(2026, 11, 1, 7), NOW_S),), NOW_S,
                          timedelta(hours=1))
# By hand: each = A 6 + 8, B 3.5, Mixed 1, Hidden 7, Out 7 = 32.5; lb = Pounds 1.75 + Mixed 1 = 2.75.
WEEK_UNITS = Reference("units", WEEK, {"each": Decimal("32.5"), "lb": Decimal("2.75")})
# First four days only (A 6, B 3.5, Mixed 1, Hidden 7, Out 7 each; no pounds).
FIRST4_UNITS = Reference("units", FIRST4, {"each": Decimal("24.5")})


class SlowMovers(unittest.TestCase):
    def setUp(self):
        self._cm = till_state((NOW_S - timedelta(minutes=5), SLOW_ROWS))
        state = self._cm.__enter__()
        self.addCleanup(self._cm.__exit__, None, None, None)
        self.view = inventory.load(state, IDENTITY, NOW_S)
        self.expired = inventory.load(state, IDENTITY, NOW_S + timedelta(hours=25))

    def slow(self, qualification=SLOW_QUAL, refs=(WEEK_UNITS,), window=WEEK, view=None, now=NOW_S):
        proj = sales_source.reconcile(sales_source.normalize(SLOW_SALES, qualification), refs)
        return movement.slow_movers(view or self.view, proj, window, now)

    def test_lowest_daily_gross_units_first_within_each_unit(self):
        got = self.slow()
        self.assertEqual((got.state, got.days, got.coverage.state), ("shown", Decimal(7), "measured"))
        # B 3.5/7 = 0.5, Out 7/7 = 1, A 14/7 = 2 (each); Pounds 1.75/7 = 0.25 (lb). Hidden and No Count are not listed.
        self.assertEqual([(r.key, r.unit, r.units, r.per_day) for r in got.rows], [
            ("SL-B", "each", Decimal("3.5"), Decimal("0.5")), ("SL-OUT", "each", Decimal(7), Decimal(1)),
            ("SL-A", "each", Decimal(14), Decimal(2)), ("SL-LB", "lb", Decimal("1.75"), Decimal("0.25"))])
        self.assertEqual(got.unsold, (("SL-NONE", "Slow Unsold"),))
        self.assertEqual(got.uncertain, (("SL-MIX", "Slow Mixed"),))

    def test_partial_coverage_uses_only_the_covered_days(self):
        partial = replace(SLOW_QUAL, spans=((z(2026, 11, 1, 7), FIRST4.end),))
        got = self.slow(partial, (FIRST4_UNITS,))
        self.assertEqual((got.coverage.state, got.days), ("partial", Decimal(4)))
        # Over Nov 10-13 only: Mixed 1/4, B 3.5/4, A 6/4, Out 7/4 (each); Pounds sold only later: no recorded sale.
        self.assertEqual([(r.key, r.per_day) for r in got.rows], [
            ("SL-MIX", Decimal("0.25")), ("SL-B", Decimal("0.875")), ("SL-A", Decimal("1.5")),
            ("SL-OUT", Decimal("1.75"))])
        self.assertEqual(got.unsold, (("SL-LB", "Slow Pounds"), ("SL-NONE", "Slow Unsold")))
        self.assertEqual(got.uncertain, ())

    def test_no_list_without_reconciled_trusted_sales_or_quoted_counts(self):
        cases = {
            "no source": (movement.slow_movers(self.view, sales_source.current(), WEEK, NOW_S),
                          "no qualified sales source"),
            "reference mismatch": (self.slow(refs=(replace(WEEK_UNITS, expected={"each": Decimal(32)}),)),
                                   "did not reconcile"),
            "untrusted stamp": (self.slow(replace(SLOW_QUAL, ceiling=None)), movement.WITHHELD),
            "expired counts": (self.slow(view=self.expired, now=NOW_S + timedelta(hours=25)), "till counts not quoted"),
        }
        for name, (got, reason) in cases.items():
            with self.subTest(name):
                self.assertEqual((got.state, got.reason, got.rows, got.unsold), ("unavailable", reason, (), ()))

    def test_an_item_first_verified_midweek_cannot_be_ranked_over_the_whole_week(self):
        changed = replace(self.view, items=tuple(replace(i, modified=FIRST4.end) for i in self.view.items))
        got = self.slow(view=changed)
        self.assertEqual((got.rows, got.unsold), ((), ()))
        self.assertEqual({key for key, _ in got.uncertain}, {"SL-A", "SL-B", "SL-LB", "SL-MIX", "SL-NONE", "SL-OUT"})


if __name__ == "__main__":
    unittest.main()
