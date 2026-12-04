"""Owner dashboard sales figures (AGE-596, Spec Kit hass-owner-dashboard V04; task T014).

Contract: hass.owner_dashboard.sales turns the gate's reconciled components into the Sales page's figures. Net item sales
is merchandise less discounts less refunds; average sale is net item sales / completed orders and unavailable at zero
orders; net units stay per recorded unit; rankings use net item sales with ties broken by key and never rank lines linked
to no item; hour and weekday views use the Pacific occurrence time; a comparison is made only over fully covered ranges
and gives no percent against a zero or negative baseline. With no qualified source (today) every one of them is
unavailable, never zero.

The expected values are an independent reference worked out by hand from the invented RECORDS (PST = UTC-8; Thursday
2026-12-03 is "today", page instant 12:00 Pacific), not computed by the code under test. Believable bugs caught: net
sales that forgets discounts or refunds, or books a refund to its sale's day; an average over zero orders, or one that
divides gross sales; each and lb added together; a refund ranked under no item although its original line names one, or
an unlinked line silently dropped or attributed; ties ordered by arrival; an evening sale put in the UTC hour or the UTC
weekday; a percent against a zero baseline; a comparison made on a partly covered day; a missing component, a stale
source or a conflicting bucket shown as 0.
"""
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from hass.owner_dashboard import periods, sales, sales_source
from hass.owner_dashboard.periods import Bounds, Range
from hass.owner_dashboard.sales_source import COMPONENTS, Qualification, Reference, normalize, reconcile
from hass.tests.owner_dashboard_fixtures import SALES_SOURCE, refund_record, sale_record


def z(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


NOW = z(2026, 12, 3, 20)                           # Thursday 2026-12-03 12:00 Pacific
PROVEN = (z(2026, 11, 23, 8), NOW)                 # complete from Monday Nov 23 Pacific midnight to the page instant
QUAL = Qualification(SALES_SOURCE, "USD", frozenset(COMPONENTS), (PROVEN,), NOW, timedelta(hours=1))

RECORDS = [
    # Wednesday Dec 2 (Pacific)
    sale_record("A1", "W1", z(2026, 12, 2, 17), 1200, discount_cents=200, item="I-AVO", units="2", category="Produce"),
    sale_record("A2", "W1", z(2026, 12, 2, 17), 800, item="I-HONEY", category="Pantry"),
    sale_record("A3", "W2", z(2026, 12, 2, 19, 30), 300),                                  # linked to no item
    sale_record("A4", "W3", z(2026, 12, 2, 21), 600, item="I-AVO", category="Produce"),    # 13:00, after the cutoff
    # Thursday Dec 3 (today, to 12:00 Pacific)
    sale_record("B1", "T1", z(2026, 12, 3, 16, 15), 1800, item="I-AVO", units="3", category="Produce"),
    sale_record("B2", "T1", z(2026, 12, 3, 16, 15), 450, item="I-LIME", unit="lb", units="1.5", category="Produce"),
    sale_record("B3", "T2", z(2026, 12, 3, 18, 40), 800, discount_cents=100, item="I-HONEY", category="Pantry"),
    refund_record("R1", z(2026, 12, 3, 19, 5), 600, original="A4"),        # names its original line, no item of its own
    refund_record("R2", z(2026, 12, 3, 19, 10), 300),                      # linked to nothing
]

WED = Range(z(2026, 12, 2, 8), z(2026, 12, 3, 8))
THU_TO_NOON = Range(z(2026, 12, 3, 8), NOW)
# Independent daily totals (by hand). Wed: A1-A4. Thu to noon: B1-B3, R1, R2.
REFERENCES = [
    Reference("merchandise", WED, 2900), Reference("discounts", WED, 200), Reference("refunds", WED, 0),
    Reference("orders", WED, 3), Reference("units", WED, {"each": Decimal(5)}), Reference("returned_units", WED, {}),
    Reference("merchandise", THU_TO_NOON, 3050), Reference("discounts", THU_TO_NOON, 100),
    Reference("refunds", THU_TO_NOON, 900), Reference("orders", THU_TO_NOON, 2),
    Reference("units", THU_TO_NOON, {"each": Decimal(4), "lb": Decimal("1.5")}),
    Reference("returned_units", THU_TO_NOON, {"each": Decimal(2)}),
]

# Today (Thu 00:00-12:00) and the previous day to the same clock (Wed 00:00-12:00: A1-A3, not A4), by hand.
TODAY = {"merchandise": 3050, "discounts": 100, "refunds": 900, "net": 2050, "orders": 2, "average": Decimal(1025),
         "units": (("each", Decimal(4)), ("lb", Decimal("1.5"))), "returned_units": (("each", Decimal(2)),),
         "net_units": (("each", Decimal(2)), ("lb", Decimal("1.5")))}
YESTERDAY_TO_NOON = {"merchandise": 2300, "discounts": 200, "refunds": 0, "net": 2100, "orders": 2,
                     "average": Decimal(1050), "units": (("each", Decimal(4)),), "returned_units": (),
                     "net_units": (("each", Decimal(4)),)}


def qualified(records=RECORDS, qualification=QUAL, references=REFERENCES):
    return reconcile(normalize(records, qualification), references)


def hour(start_hour):
    """A custom one-hour range on Thursday Dec 3 starting at `start_hour` UTC."""
    return Range(z(2026, 12, 3, start_hour), z(2026, 12, 3, start_hour + 1))


class Figures(unittest.TestCase):
    def test_today_and_the_previous_day_match_the_independent_reference(self):
        projection = qualified()
        self.assertEqual(projection.enabled, frozenset(COMPONENTS))
        span = sales.bounds("today", projection, NOW)
        self.assertEqual((span.current, span.prior), (THU_TO_NOON, Range(z(2026, 12, 2, 8), z(2026, 12, 2, 20))))
        got = sales.figures(projection, span, NOW)
        self.assertEqual(set(got), set(sales.FIGURES))
        for name, want in TODAY.items():
            self.assertEqual(got[name].value, want, name)
            self.assertEqual(got[name].prior, YESTERDAY_TO_NOON[name], name)
            self.assertEqual((got[name].coverage.state, got[name].coverage.freshness), ("measured", "fresh"), name)

    def test_comparisons_follow_the_shared_rules(self):
        got = sales.figures(qualified(), sales.bounds("today", qualified(), NOW), NOW)
        net = got["net"].comparison
        self.assertEqual((net.state, net.change), ("compared", -50))
        self.assertEqual(round(net.percent, 2), Decimal("-2.38"))
        self.assertEqual((got["orders"].comparison.change, got["orders"].comparison.percent), (0, Decimal(0)))
        units = dict(got["units"].comparison)
        self.assertEqual(sorted(units), ["each", "lb"])                         # one per unit, never merged
        self.assertEqual((units["each"].change, units["lb"].change), (Decimal(0), Decimal("1.5")))
        self.assertIsNone(units["lb"].percent)                                  # zero baseline: no percent

    def test_a_week_against_a_zero_baseline_has_a_change_and_no_percent(self):
        got = sales.figures(qualified(), sales.bounds("week", qualified(), NOW), NOW)
        self.assertEqual(got["net"].value, 2700 + 2050)                         # Wed (incl. A4) + Thu
        self.assertEqual((got["net"].prior, got["net"].comparison.change), (0, 4750))
        self.assertIsNone(got["net"].comparison.percent)

    def test_zero_completed_orders_leaves_the_average_unavailable(self):
        refunds_only = Bounds("today", "hour", "previous day", hour(19), None)  # R1 and R2 only
        got = sales.figures(qualified(), refunds_only, NOW)
        self.assertEqual((got["net"].value, got["orders"].value), (-900, 0))
        self.assertIsNone(got["average"].value)
        self.assertEqual((got["average"].coverage.state, got["average"].coverage.reason), ("unavailable", "no completed orders"))

    def test_a_negative_baseline_is_compared_without_a_percent(self):
        span = Bounds("today", "hour", "previous day", hour(16), hour(19))       # +2250 against -900
        net = sales.figures(qualified(), span, NOW)["net"]
        self.assertEqual((net.value, net.prior, net.comparison.change, net.comparison.percent), (2250, -900, 3150, None))

    def test_all_time_starts_at_proven_coverage_and_is_never_compared(self):
        span = sales.bounds("all", qualified(), NOW)
        self.assertEqual((span.current, span.prior), (Range(*PROVEN), None))
        got = sales.figures(qualified(), span, NOW)
        self.assertEqual(got["net"].value, 2100 + 600 + 2050)
        self.assertEqual(got["net"].comparison.state, "not-applicable")
        self.assertIsNone(got["net"].prior_coverage)


class UnavailableIsNeverZero(unittest.TestCase):
    def test_no_source_today_gives_no_figure_ranking_series_or_profile(self):
        live = sales_source.current()
        span = sales.bounds("week", live, NOW)
        for figure in sales.figures(live, span, NOW).values():
            self.assertIsNone(figure.value, figure.name)
            self.assertIsNone(figure.prior, figure.name)
            self.assertEqual(figure.coverage.reason, sales_source.NO_SOURCE_REASON)
        for by in sales.RANK_BY:
            ranking = sales.ranking(live, span.current, NOW, by)
            self.assertEqual((ranking.state, ranking.rows, ranking.reason), ("unavailable", (), sales_source.NO_SOURCE_REASON))
        self.assertTrue(all(p.net is None and p.orders is None for p in sales.series(live, span, NOW)))
        self.assertEqual(len(sales.series(live, span, NOW)), 4)                 # Mon-Thu buckets, each unavailable
        for by in sales.PROFILE_BY:
            self.assertEqual(sales.profile(live, span.current, NOW, by).slots, ())
        self.assertIsNone(sales.bounds("all", live, NOW).current)

    def test_a_missing_component_leaves_net_and_average_unavailable(self):
        claimed = frozenset(COMPONENTS) - {"refunds"}
        projection = qualified(qualification=replace(QUAL, components=claimed))
        got = sales.figures(projection, sales.bounds("today", projection, NOW), NOW)
        self.assertEqual(got["merchandise"].value, 3050)
        for name in ("refunds", "net", "average"):
            self.assertIsNone(got[name].value, name)
            self.assertEqual(got[name].coverage.reason, "not qualified", name)
        self.assertEqual(sales.ranking(projection, THU_TO_NOON, NOW).state, "unavailable")
        claimed = frozenset(COMPONENTS) - {"returned_units"}
        projection = qualified(qualification=replace(QUAL, components=claimed))
        got = sales.figures(projection, sales.bounds("today", projection, NOW), NOW)
        self.assertEqual(got["units"].value, TODAY["units"])
        self.assertIsNone(got["net_units"].value)

    def test_a_source_whose_age_cannot_be_trusted_is_withheld(self):
        projection = qualified(qualification=replace(QUAL, ceiling=None))     # freshness unknown with an as-of
        got = sales.figures(projection, sales.bounds("today", projection, NOW), NOW)
        self.assertTrue(all(f.value is None for f in got.values()))
        ranking = sales.ranking(projection, THU_TO_NOON, NOW)
        self.assertEqual((ranking.state, ranking.reason), ("unavailable", sales.WITHHELD))

    def test_a_lagging_source_gives_a_partial_subtotal_and_no_comparison(self):
        lag = NOW - timedelta(minutes=10)
        projection = replace(qualified(), qualification=replace(QUAL, spans=((PROVEN[0], lag),), as_of=lag))
        net = sales.figures(projection, sales.bounds("today", projection, NOW), NOW)["net"]
        self.assertEqual((net.value, net.coverage.state), (2050, "partial"))
        self.assertEqual(net.coverage.gaps, (Range(lag, NOW),))
        self.assertEqual(net.comparison.state, "not-covered")

    def test_rankings_and_profiles_count_only_the_covered_part(self):
        cut = z(2026, 12, 3, 19, 8)                                            # after R1 (19:05), before R2 (19:10)
        projection = replace(qualified(), qualification=replace(QUAL, spans=((PROVEN[0], cut),), as_of=cut))
        net = sales.figures(projection, sales.bounds("today", projection, NOW), NOW)["net"]
        self.assertEqual((net.value, net.coverage.state), (2350, "partial"))
        ranking = sales.ranking(projection, THU_TO_NOON, NOW)
        self.assertEqual((ranking.unattributed_lines, ranking.coverage.state), (0, "partial"))
        self.assertEqual(sum(r.net for r in ranking.rows), 2350)
        self.assertEqual(sales.profile(projection, THU_TO_NOON, NOW).slots[11].net, -600)

    def test_uncovered_and_conflicting_buckets_are_gaps_not_zero(self):
        projection = qualified(qualification=replace(QUAL, spans=((z(2026, 12, 2, 8), NOW),)))  # from Wed only
        points = sales.series(projection, sales.bounds("week", projection, NOW), NOW)
        self.assertEqual([(p.net, p.orders) for p in points], [(None, None), (None, None), (2700, 3), (2050, 2)])
        self.assertEqual([p.coverage.state for p in points], ["unavailable", "unavailable", "measured", "measured"])
        clash = [sale_record("X", "OX", z(2026, 12, 2, 20), 300), sale_record("X", "OX", z(2026, 12, 2, 20), 350)]
        lenient = replace(normalize(RECORDS + clash, QUAL), enabled=frozenset(COMPONENTS))
        points = sales.series(lenient, sales.bounds("week", lenient, NOW), NOW)
        self.assertEqual([p.net for p in points], [0, 0, None, 2050])
        self.assertEqual(points[2].coverage.reason, "conflicting source revisions")


class Rankings(unittest.TestCase):
    def test_items_rank_by_net_sales_and_unlinked_lines_are_reported_not_ranked(self):
        ranking = sales.ranking(qualified(), THU_TO_NOON, NOW, "item")
        # By hand: I-AVO 1800 - R1 600 (via its original A4); I-HONEY 800 - 100; I-LIME 450; R2 -300 unattributed.
        self.assertEqual([(r.key, r.net, r.lines) for r in ranking.rows],
                         [("I-AVO", 1200, 2), ("I-HONEY", 700, 1), ("I-LIME", 450, 1)])
        self.assertEqual((ranking.unattributed_lines, ranking.unattributed_cents), (1, -300))
        self.assertEqual(sum(r.net for r in ranking.rows) + ranking.unattributed_cents, TODAY["net"])
        self.assertEqual([r.key for r in ranking.top(1)], ["I-AVO"])
        self.assertEqual([r.key for r in ranking.bottom(2)], ["I-LIME", "I-HONEY"])

    def test_categories_use_the_one_recorded_category_or_unknown(self):
        ranking = sales.ranking(qualified(), THU_TO_NOON, NOW, "category")
        # Produce: B1 1800 + B2 450 - R1 600 (A4's category); Pantry 700; R2 has no category and no original.
        self.assertEqual([(r.key, r.net) for r in ranking.rows],
                         [("Produce", 1650), ("Pantry", 700), (sales_source.UNKNOWN_CATEGORY, -300)])
        self.assertEqual(ranking.unattributed_lines, 0)

    def test_ties_are_ordered_by_key_whatever_the_arrival_order(self):
        tied = [sale_record("T-b", "O1", z(2026, 12, 3, 17), 500, item="I-B"),
                sale_record("T-a", "O2", z(2026, 12, 3, 18), 500, item="I-A"),
                sale_record("T-c", "O3", z(2026, 12, 3, 16), 200, item="I-C")]
        qual = replace(QUAL, components=frozenset({"merchandise", "discounts", "refunds"}))
        refs = [Reference("merchandise", THU_TO_NOON, 1200), Reference("discounts", THU_TO_NOON, 0),
                Reference("refunds", THU_TO_NOON, 0)]
        for records in (tied, list(reversed(tied))):
            ranking = sales.ranking(qualified(records, qual, refs), THU_TO_NOON, NOW)
            self.assertEqual([r.key for r in ranking.rows], ["I-A", "I-B", "I-C"])
            self.assertEqual([r.key for r in ranking.bottom(3)], ["I-C", "I-A", "I-B"])

    def test_a_refund_whose_item_disagrees_with_its_original_is_not_attributed(self):
        records = RECORDS[:-2] + [refund_record("R1", z(2026, 12, 3, 19, 5), 600, original="A4", item="I-HONEY"),
                                  RECORDS[-1]]
        ranking = sales.ranking(qualified(records), THU_TO_NOON, NOW)
        self.assertEqual(dict((r.key, r.net) for r in ranking.rows), {"I-AVO": 1800, "I-HONEY": 700, "I-LIME": 450})
        self.assertEqual((ranking.unattributed_lines, ranking.unattributed_cents), (2, -900))

    def test_a_refund_with_its_own_item_ranks_there_when_its_original_has_none(self):
        # R1 names A3 (linked to no item) and carries I-HONEY: only one item is known, so no disagreement.
        records = RECORDS[:-2] + [refund_record("R1", z(2026, 12, 3, 19, 5), 600, original="A3", item="I-HONEY"),
                                  RECORDS[-1]]
        ranking = sales.ranking(qualified(records), THU_TO_NOON, NOW)
        # By hand: I-AVO 1800; I-HONEY 800 - 100 - R1 600; I-LIME 450; only R2 -300 unattributed.
        self.assertEqual([(r.key, r.net, r.lines) for r in ranking.rows],
                         [("I-AVO", 1800, 1), ("I-LIME", 450, 1), ("I-HONEY", 100, 2)])
        self.assertEqual((ranking.unattributed_lines, ranking.unattributed_cents), (1, -300))
        self.assertEqual(sum(r.net for r in ranking.rows) + ranking.unattributed_cents, TODAY["net"])


class HourAndWeekday(unittest.TestCase):
    def test_hours_are_pacific_occurrence_hours(self):
        profile = sales.profile(qualified(), THU_TO_NOON, NOW, "hour")
        self.assertEqual(len(profile.slots), 24)
        busy = {s.index: (s.net, s.orders) for s in profile.slots if s.net or s.orders}
        # B1+B2 at 08:15, B3 at 10:40, R1+R2 at 11:05 and 11:10 Pacific (16, 18 and 19 UTC).
        self.assertEqual(busy, {8: (2250, 1), 10: (700, 1), 11: (-900, 0)})
        self.assertEqual(profile.slots[16], sales.Slot(16, 0, 0))              # a covered, genuine zero

    def test_weekdays_are_pacific_weekdays_starting_monday(self):
        profile = sales.profile(qualified(), sales.bounds("week", qualified(), NOW).current, NOW, "weekday")
        self.assertEqual([(s.net, s.orders) for s in profile.slots],
                         [(0, 0), (0, 0), (2700, 3), (2050, 2), (0, 0), (0, 0), (0, 0)])
        late = [sale_record("L", "OL", z(2026, 12, 3, 6, 30), 100)]          # Wed 22:30 Pacific, Thu in UTC
        qual = replace(QUAL, components=frozenset({"merchandise", "discounts", "refunds"}))
        refs = [Reference(c, WED, v) for c, v in (("merchandise", 100), ("discounts", 0), ("refunds", 0))]
        profile = sales.profile(qualified(late, qual, refs), WED, NOW, "weekday")
        self.assertEqual([s.net for s in profile.slots], [0, 0, 100, 0, 0, 0, 0])
        self.assertTrue(all(s.orders is None for s in profile.slots))         # orders not qualified: not zero

    def test_series_buckets_match_the_day_totals(self):
        points = sales.series(qualified(), sales.bounds("week", qualified(), NOW), NOW)
        self.assertEqual([p.bucket.local.date().isoformat() for p in points],
                         ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03"])
        self.assertEqual([(p.net, p.orders) for p in points], [(0, 0), (0, 0), (2700, 3), (2050, 2)])
        today = sales.series(qualified(), sales.bounds("today", qualified(), NOW), NOW)
        self.assertEqual(len(today), 12)
        self.assertEqual([(p.bucket.local.hour, p.net) for p in today if p.net], [(8, 2250), (10, 700), (11, -900)])


if __name__ == "__main__":
    unittest.main()
