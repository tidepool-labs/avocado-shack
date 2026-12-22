"""Owner dashboard costed margin (AGE-596, Spec Kit hass-owner-dashboard V05; tasks T017-T019).

Contract: hass.owner_dashboard.margin costs exactly the lines counted in net item sales, each with the one eligible,
effective-dated cost of its item and sold unit in force at the line's time; a refund gives back its original line's
recognized cost only under a qualified return policy and a verified link. Gross profit and the weighted margin are over
the costed subset only, with coverage (costed lines of all lines, signed sales covered and not covered, gaps by reason);
a whole-shop margin is given only when every line is costed. With no qualified cost source (today) margin is
unavailable, never zero.

The expected values are an independent reference worked out by hand from the invented RECORDS and COSTS (PST = UTC-8;
the week is Monday Nov 30 to Thursday Dec 3 12:00 Pacific), not computed by the code under test. Believable bugs caught:
today's cost applied backward to an earlier sale, or an undated or forgotten note filling history; the end of a cost
range treated as inclusive; a mean of item margins instead of the weighted ratio; a cost for another unit, or one of two
overlapping costs, used anyway; a refund's cost reversed with no verified original line, under no return policy, from a
different item or unit, or at the refund's own day's cost; a cost after the source's last update assumed to continue;
uncosted lines dropped from coverage; a whole-shop margin claimed on partial coverage; a missing source shown as 0.
"""
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from hass.owner_dashboard import margin, sales, sales_source
from hass.owner_dashboard.margin import CostQualification, normalize_costs
from hass.owner_dashboard.periods import Range
from hass.owner_dashboard.sales_source import COMPONENTS, Qualification, Reference, normalize, reconcile
from hass.tests.owner_dashboard_fixtures import COST_SOURCE, SALES_SOURCE, cost_record, refund_record, sale_record


def z(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


NOW = z(2026, 12, 3, 20)                           # Thursday 2026-12-03 12:00 Pacific
PROVEN = (z(2026, 11, 23, 8), NOW)
QUAL = Qualification(SALES_SOURCE, "USD", frozenset(COMPONENTS), (PROVEN,), NOW, timedelta(hours=1))
WEEK = Range(z(2026, 11, 30, 8), NOW)              # Monday Nov 30 00:00 Pacific to the page instant
WED = Range(z(2026, 12, 2, 8), z(2026, 12, 3, 8))

RECORDS = [
    sale_record("L1", "O1", z(2026, 11, 30, 18), 1200, discount_cents=200, item="I-AVO", units="2"),
    sale_record("L2", "O2", z(2026, 12, 1, 18), 900, item="I-JAM"),                 # two overlapping costs
    sale_record("L3", "O3", z(2026, 12, 1, 19), 400, item="I-SALT"),                # only an unverified cost
    sale_record("L4", "O4", z(2026, 12, 2, 18), 1800, item="I-AVO", units="3"),
    sale_record("L5", "O5", z(2026, 12, 2, 19), 800, item="I-HONEY"),               # before today's honey cost
    sale_record("L6", "O6", z(2026, 12, 3, 17), 800, discount_cents=100, item="I-HONEY"),
    sale_record("L7", "O7", z(2026, 12, 3, 17, 30), 450, item="I-LIME", unit="lb", units="1.5"),  # cost is per each
    sale_record("L8", "O8", z(2026, 12, 3, 18), 300),                               # linked to no item
    refund_record("R1", z(2026, 12, 3, 19), 600, original="L4"),                    # no item of its own: L4's
    refund_record("R2", z(2026, 12, 3, 19, 10), 300, item="I-AVO"),                 # names no original line
    refund_record("R3", z(2026, 12, 3, 19, 20), 500, original="L1", item="I-HONEY"),  # item differs from L1's
    refund_record("R4", z(2026, 12, 3, 19, 30), 600, original="L1"),                # L1's Monday cost, not today's
]
# Independent week totals (by hand) that enable the sales gate.
REFERENCES = [
    Reference("merchandise", WEEK, 6650), Reference("discounts", WEEK, 300), Reference("refunds", WEEK, 2000),
    Reference("orders", WEEK, 8), Reference("units", WEEK, {"each": Decimal(10), "lb": Decimal("1.5")}),
    Reference("returned_units", WEEK, {"each": Decimal(4)}),
]

COST_QUAL = CostQualification(COST_SOURCE, "USD", NOW, returns=True)
COSTS = [
    cost_record("AVO-OLD", "I-AVO", "each", "300", z(2026, 11, 1, 8), effective_to=z(2026, 12, 1, 8)),
    cost_record("AVO-NEW", "I-AVO", "each", "350", z(2026, 12, 1, 8)),
    cost_record("JAM-A", "I-JAM", "each", "400", z(2026, 11, 1, 8)),
    cost_record("JAM-B", "I-JAM", "each", "420", z(2026, 11, 15, 8)),
    cost_record("SALT", "I-SALT", "each", "100", z(2026, 11, 1, 8), verified=False),
    cost_record("HONEY-NOTE", "I-HONEY", "each", "500", None),                     # undated note
    cost_record("HONEY-OLD", "I-HONEY", "each", "380", z(2026, 11, 1, 8), forgotten=True),
    cost_record("HONEY-NOW", "I-HONEY", "each", "450", z(2026, 12, 3, 8)),          # today's cost only
    cost_record("LIME", "I-LIME", "each", "200", z(2026, 11, 1, 8)),
    cost_record("EMPTY", "I-LIME", "lb", "90", z(2026, 11, 1, 8), effective_to=z(2026, 11, 1, 8)),
]

# The week by hand. Costed: L1 (1000 sales, 2 x 300 = 600 under AVO-OLD), L4 (1800, 3 x 350 = 1050), L6 (700, 450) and
# R1 (-600, gives back 1 x 350 at L4's cost), R4 (-600, gives back 1 x 300 at L1's cost). Not costed: L2 900, L3 400, L5 800, L7 450, L8 300, R2 -300, R3 -500.
WEEK_ITEMS = [("I-AVO", 1600, Decimal(1000), Decimal(600), 4), ("I-HONEY", 700, Decimal(450), Decimal(250), 1)]
WEEK_GAPS = {margin.AMBIGUOUS: (1, 900), margin.NO_COST_IN_EFFECT: (2, 1200), margin.OTHER_UNIT: (1, 450),
             margin.NO_ITEM: (1, 300), margin.NO_ORIGINAL: (1, -300), margin.ITEM_DIFFERS: (1, -500)}


def qualified(records=RECORDS, references=REFERENCES):
    return reconcile(normalize(records, QUAL), references)


def book(records=COSTS, qualification=COST_QUAL):
    return normalize_costs(records, qualification)


def day_references(merchandise, refunds, units, returned):
    """Hand totals for one Wednesday (no discounts, one order)."""
    return [Reference("merchandise", WED, merchandise), Reference("discounts", WED, 0),
            Reference("refunds", WED, refunds), Reference("orders", WED, 1), Reference("units", WED, units),
            Reference("returned_units", WED, returned)]


def gaps(result):
    return {gap.reason: (gap.lines, gap.revenue_cents) for gap in result.gaps}


class Margin(unittest.TestCase):
    def test_the_week_matches_the_independent_reference(self):
        projection = qualified()
        self.assertEqual(projection.enabled, frozenset(COMPONENTS))
        got = margin.margin(projection, book(), WEEK, NOW)
        self.assertEqual((got.state, got.reason), ("shown", None))
        self.assertEqual([(m.item, m.revenue_cents, m.cost, m.profit, m.lines) for m in got.items], WEEK_ITEMS)
        self.assertEqual((got.revenue_cents, got.cost, got.profit), (2300, Decimal(1450), Decimal(850)))
        self.assertEqual((got.lines, got.costed, got.uncovered_cents), (12, 5, 2050))
        self.assertEqual(gaps(got), WEEK_GAPS)
        self.assertEqual([g.reason for g in got.gaps], sorted(WEEK_GAPS))
        self.assertEqual(got.revenue_cents + got.uncovered_cents, 4350)          # net item sales of the week
        self.assertEqual((got.coverage.state, got.coverage.freshness), ("measured", "fresh"))
        self.assertIsNone(got.shop_margin)                                       # 5 of 12 lines: no whole-shop margin

    def test_the_margin_is_weighted_never_a_mean(self):
        got = margin.margin(qualified(), book(), WEEK, NOW)
        self.assertEqual(got.margin, Decimal(850) / Decimal(2300))
        self.assertEqual([m.margin for m in got.items], [Decimal(600) / Decimal(1600), Decimal(250) / Decimal(700)])
        mean = (got.items[0].margin + got.items[1].margin) / 2
        self.assertNotEqual(got.margin, mean)

    def test_every_line_costed_gives_the_whole_shop_margin(self):
        records = [sale_record("C1", "W1", z(2026, 12, 2, 18), 1000, item="I-AVO", units="2"),
                   refund_record("C2", z(2026, 12, 2, 18, 30), 500, original="C1", item="I-AVO")]
        projection = qualified(records, day_references(1000, 500, {"each": Decimal(2)}, {"each": Decimal(1)}))
        got = margin.margin(projection, book(), WED, NOW)
        self.assertEqual((got.revenue_cents, got.cost, got.profit), (500, Decimal(350), Decimal(150)))
        self.assertEqual((got.lines, got.costed, got.uncovered_cents, got.gaps), (2, 2, 0, ()))
        self.assertEqual((got.margin, got.shop_margin), (Decimal("0.3"), Decimal("0.3")))

    def test_a_present_cost_never_fills_history(self):
        monday = Range(z(2026, 11, 30, 8), z(2026, 12, 1, 8))
        without_old = [c for c in COSTS if c["record"] != "AVO-OLD"]
        got = margin.margin(qualified(), book(without_old), monday, NOW)
        self.assertEqual((got.lines, got.costed, got.revenue_cents), (1, 0, 0))   # AVO-NEW starts Dec 1
        self.assertEqual(gaps(got), {margin.NO_COST_IN_EFFECT: (1, 1000)})
        self.assertIsNone(got.margin)
        wednesday = margin.margin(qualified(), book(), WED, NOW)                  # L5: undated, forgotten, today only
        self.assertEqual(gaps(wednesday), {margin.NO_COST_IN_EFFECT: (1, 800)})

    def test_an_effective_range_ends_before_its_end(self):
        costs = book()
        self.assertEqual(costs.ineligible, 4)                                     # note, unverified, forgotten, empty
        self.assertEqual(sorted(b.key[1] for b in costs.bases), ["AVO-NEW", "AVO-OLD", "HONEY-NOW", "JAM-A", "JAM-B", "LIME"])
        at = z(2026, 12, 1, 8)
        self.assertEqual(margin.lookup(costs, "I-AVO", "each", at)[0].key[1], "AVO-NEW")
        self.assertEqual(margin.lookup(costs, "I-AVO", "each", at - timedelta(microseconds=1))[0].key[1], "AVO-OLD")
        self.assertEqual(margin.lookup(costs, "I-LIME", "lb", at), (None, margin.OTHER_UNIT))
        self.assertEqual(margin.lookup(costs, "I-JAM", "each", at), (None, margin.AMBIGUOUS))
        self.assertEqual(margin.lookup(costs, "I-JAM", "each", z(2026, 11, 10))[0].key[1], "JAM-A")

    def test_costs_are_not_assumed_past_the_sources_last_update(self):
        stamped = book(qualification=replace(COST_QUAL, as_of=z(2026, 12, 3, 12)))   # before L6 (17:00) and L7
        got = margin.margin(qualified(), stamped, WEEK, NOW)
        self.assertEqual([(m.item, m.revenue_cents, m.cost) for m in got.items], [("I-AVO", 1600, Decimal(1000))])
        self.assertEqual(gaps(got)[margin.AFTER_STAMP], (2, 700 + 450))           # R1 keeps L4's (Wednesday) cost

    def test_a_refund_gives_back_cost_only_under_a_return_policy(self):
        got = margin.margin(qualified(), book(qualification=replace(COST_QUAL, returns=False)), WEEK, NOW)
        self.assertEqual([(m.item, m.revenue_cents, m.cost) for m in got.items][0], ("I-AVO", 2800, Decimal(1650)))
        self.assertEqual(gaps(got)[margin.NO_RETURN_POLICY], (4, -2000))          # R1 to R4

    def test_a_refund_in_another_unit_or_of_an_uncosted_line_is_a_gap(self):
        refs = day_references(1000, 500, {"each": Decimal(2)}, {"lb": Decimal(1)})
        records = [sale_record("C1", "W1", z(2026, 12, 2, 18), 1000, item="I-AVO", units="2"),
                   refund_record("C2", z(2026, 12, 2, 18, 30), 500, original="C1", unit="lb")]
        got = margin.margin(qualified(records, refs), book(), WED, NOW)
        self.assertEqual((got.revenue_cents, got.cost), (1000, Decimal(700)))
        self.assertEqual(gaps(got), {margin.UNIT_DIFFERS: (1, -500)})
        # One side unknown is not a disagreement: the refund's own item stands, but its original has no cost.
        refs = day_references(1000, 500, {"each": Decimal(2)}, {"each": Decimal(1)})
        records = [sale_record("C1", "W1", z(2026, 12, 2, 18), 1000, units="2"),
                   refund_record("C2", z(2026, 12, 2, 18, 30), 500, original="C1", item="I-AVO")]
        got = margin.margin(qualified(records, refs), book(), WED, NOW)
        self.assertEqual(gaps(got), {margin.NO_ITEM: (1, 1000), margin.ORIGIN_UNCOSTED: (1, -500)})

    def test_only_the_covered_part_is_costed(self):
        cut = z(2026, 12, 3, 19, 5)                                               # after R1, before R2 to R4
        projection = replace(qualified(), qualification=replace(QUAL, spans=((PROVEN[0], cut),), as_of=cut))
        got = margin.margin(projection, book(), WEEK, NOW)
        self.assertEqual(got.coverage.state, "partial")
        self.assertEqual((got.lines, got.costed, got.revenue_cents, got.uncovered_cents), (9, 4, 2900, 2850))
        self.assertNotIn(margin.NO_ORIGINAL, gaps(got))


class UnavailableIsNeverZero(unittest.TestCase):
    def assertUnavailable(self, got, reason):
        self.assertEqual((got.state, got.reason), ("unavailable", reason))
        self.assertEqual((got.items, got.gaps), ((), ()))
        for value in (got.revenue_cents, got.cost, got.profit, got.margin, got.lines, got.costed,
                      got.uncovered_cents, got.shop_margin):
            self.assertIsNone(value)

    def test_no_cost_source_today(self):
        live = margin.current_costs()
        self.assertUnavailable(margin.margin(qualified(), live, WEEK, NOW), margin.NO_COST_SOURCE)
        self.assertUnavailable(margin.margin(sales_source.current(), live, WEEK, NOW), margin.NO_COST_SOURCE)
        self.assertEqual(normalize_costs(COSTS, margin.NO_COSTS), live)

    def test_no_sales_source_or_withheld_sales(self):
        self.assertUnavailable(margin.margin(sales_source.current(), book(), WEEK, NOW), sales_source.NO_SOURCE_REASON)
        untrusted = replace(qualified(), qualification=replace(QUAL, ceiling=None))
        self.assertUnavailable(margin.margin(untrusted, book(), WEEK, NOW), sales.WITHHELD)

    def test_a_cost_in_another_currency(self):
        euro = [dict(c, currency="EUR") for c in COSTS]
        got = margin.margin(qualified(), book(euro, replace(COST_QUAL, currency="EUR")), WEEK, NOW)
        self.assertUnavailable(got, margin.CURRENCY_DIFFERS)

    def test_a_bad_cost_batch_is_refused_whole(self):
        bad = {
            "a note field": dict(COSTS[0], note="from the invoice"),
            "a float cost": dict(COSTS[0], unit_cost_cents=300.0),
            "a negative cost": dict(COSTS[0], unit_cost_cents=Decimal(-1)),
            "a naive time": dict(COSTS[0], effective_from=datetime(2026, 11, 1)),
            "another currency": dict(COSTS[0], currency="EUR"),
            "another source": dict(COSTS[0], source="other-ledger"),
            "a text flag": dict(COSTS[0], verified="yes"),
            "no item": {k: v for k, v in COSTS[0].items() if k != "item"},
        }
        for name, record in bad.items():
            costs = book(COSTS[1:] + [record])
            self.assertIsNotNone(costs.refused, name)
            self.assertEqual(costs.bases, (), name)
            self.assertNotIn("invoice", costs.refused, name)
            self.assertUnavailable(margin.margin(qualified(), costs, WEEK, NOW), costs.refused)
        unstamped = book(qualification=replace(COST_QUAL, as_of=None))
        self.assertUnavailable(margin.margin(qualified(), unstamped, WEEK, NOW), margin.NO_COST_STAMP)


if __name__ == "__main__":
    unittest.main()
