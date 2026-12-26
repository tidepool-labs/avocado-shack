"""AGE-596 V05. A present pack price cannot fill history or make a costed subset look like the shop.

Reuse the independent sales example. The calculations below use the dated costs by hand. No source reads.
"""
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from hass.owner_dashboard import margin, sales_source
from hass.tests.test_owner_dashboard_sales_figures import NOW, THU_TO_NOON, WED, hour, qualified, z

QUAL = margin.CostQualification("fixture ledger", "USD", NOW, timedelta(hours=2))


def record(key, item, cents, start=WED.start, *, unit="each", end=None, **changes):
    row = dict(source=QUAL.source, record=key, item=item, unit=unit, unit_cost_cents=Decimal(cents),
               effective_from=start, effective_to=end, currency="USD", verified=True, forgotten=False)
    return {**row, **changes}


COSTS = [
    record("old", "I-AVO", "300", end=WED.end),
    record("new", "I-AVO", "350", THU_TO_NOON.start),
    record("honey", "I-HONEY", "450", THU_TO_NOON.start),
    record("lime", "I-LIME", "100.25", unit="lb"),
    record("unverified", "I-HONEY", "1", verified=False),
    record("undated", "I-HONEY", "2", None),
    record("forgotten", "I-HONEY", "3", forgotten=True),
]


def book(records=COSTS, qualification=QUAL):
    return margin.normalize_costs(records, qualification)


def result(window=THU_TO_NOON, costs=None, projection=None):
    return margin.margin(projection or qualified(), costs or book(), window, NOW)


def gaps(got):
    return {g.reason: (g.lines, g.revenue_cents) for g in got.gaps}


class Margin(unittest.TestCase):
    def test_partial_totals_preserve_signed_omissions_and_exact_fractional_cents(self):
        got = result()
        # Thu. Three priced items, two adjustments without recognized costs. 2950 - 900 = 2050 net cents.
        self.assertEqual((got.lines, got.costed, got.revenue_cents, got.uncovered_cents), (5, 3, 2950, -900))
        self.assertEqual(gaps(got), {margin.NO_BASIS: (2, -900)})
        self.assertEqual([(m.item, m.revenue_cents, m.cost, m.profit, m.lines) for m in got.items], [
            ("I-AVO", 1800, Decimal(1050), Decimal(750), 1),
            ("I-LIME", 450, Decimal("150.375"), Decimal("299.625"), 1),
            ("I-HONEY", 700, Decimal(450), Decimal(250), 1)])
        self.assertEqual((got.cost, got.profit), (Decimal("1650.375"), Decimal("1299.625")))
        self.assertEqual(got.margin, Decimal("1299.625") / 2950)
        self.assertIsNone(got.shop_margin)

    def test_fully_costed_margin_is_weighted(self):
        got = result(hour(16))
        self.assertEqual((got.lines, got.costed, got.revenue_cents, got.uncovered_cents), (2, 2, 2250, 0))
        self.assertEqual(got.gaps, ())
        self.assertEqual(got.shop_margin, Decimal("1049.625") / 2250)
        self.assertNotEqual(got.shop_margin, sum(m.margin for m in got.items) / 2)

    def test_two_costs_one_item_and_never_apply_a_later_cost_backwards(self):
        got = result(WED)
        self.assertEqual((got.lines, got.costed, got.revenue_cents, got.cost), (4, 2, 1600, Decimal(900)))
        self.assertEqual(gaps(got), {margin.NO_COST_IN_EFFECT: (1, 800), margin.NO_ITEM: (1, 300)})
        self.assertEqual(book().ineligible, 3)
        self.assertEqual(margin.lookup(book(), "I-AVO", "each", WED.end)[0].key[1], "new")
        got = result(WED, book(COSTS[1:]))
        self.assertEqual((got.costed, got.uncovered_cents), (0, 2700))
        self.assertEqual((got.cost, got.profit, got.margin, got.shop_margin), (None,) * 4)

    def test_missing_unit_verification_or_ambiguous_unit_cost_is_a_gap(self):
        costs = book(COSTS[:3] + [record("each", "I-LIME", "40"), record("overlap", "I-AVO", "40")])
        got = result(hour(16), costs)
        self.assertEqual(gaps(got), {margin.OTHER_UNIT: (1, 450), margin.AMBIGUOUS: (1, 1800)})
        projection = qualified()
        got = result(hour(16), projection=replace(projection, enabled=projection.enabled - {"units"}))
        self.assertEqual(gaps(got), {margin.NO_UNITS: (2, 2250)})

    def test_missing_verification_or_retention_cannot_qualify_a_cost(self):
        for field in ("verified", "forgotten"):
            basis = COSTS[1].copy()
            del basis[field]
            for cost in (basis, {**basis, field: None}):
                with self.subTest(cost=cost):
                    costs = book([cost, COSTS[3]])
                    self.assertEqual(costs.ineligible, 1)
                    self.assertEqual(gaps(result(hour(16), costs)), {margin.NO_COST_IN_EFFECT: (1, 1800)})

    def test_never_cost_after_the_last_update(self):
        got = result(hour(16), book(qualification=replace(QUAL, as_of=z(2026, 12, 3, 16))))
        self.assertEqual(gaps(got), {margin.AFTER_STAMP: (2, 2250)})

    def test_fresh_sales_cannot_make_older_costs_current(self):
        earlier = NOW - timedelta(hours=1)
        costs = book(qualification=replace(QUAL, as_of=earlier, ceiling=timedelta(seconds=1)))
        for window, whole in ((hour(16), True), (THU_TO_NOON, False)):
            with self.subTest(window=window):
                got = result(window, costs)
                self.assertEqual(got.state, "shown")
                self.assertEqual(got.shop_margin is not None, whole)
                self.assertEqual((got.cost_as_of, got.cost_freshness), (earlier, "stale"))
                self.assertEqual((got.sales_coverage.as_of, got.sales_coverage.freshness), (NOW, "fresh"))

    def test_each_line_costed_does_not_fill_a_missing_interval(self):
        projection = qualified()
        short = replace(projection.qualification, spans=((z(2026, 12, 3, 16, 10), NOW),))
        got = result(hour(16), projection=replace(projection, qualification=short))
        self.assertEqual(got.sales_coverage.state, "partial")
        self.assertEqual((got.lines, got.costed), (2, 2))
        self.assertIsNotNone(got.margin)
        self.assertIsNone(got.shop_margin)

    def test_empty_interval_or_unpriced_adjustments_have_no_margin(self):
        for window in (hour(15), hour(19)):
            got = result(window)
            self.assertEqual(got.costed, 0)
            self.assertEqual((got.cost, got.profit, got.margin, got.shop_margin), (None,) * 4)

    def test_same_day_cost_can_be_zero_but_zero_sales_have_no_ratio(self):
        got = result(hour(18), book([record("free", "I-HONEY", "0")]))
        self.assertEqual((got.cost, got.margin), (Decimal(0), Decimal(1)))
        self.assertIsNone(margin.ratio(Decimal(-40), 0))
        self.assertIsNone(margin.ratio(Decimal(-40), -20))

    def test_unqualified_sources_fail_closed(self):
        for got in (result(costs=margin.current_costs()), result(projection=sales_source.current()),
                    result(costs=book(qualification=replace(QUAL, ceiling=None))),
                    result(costs=book(qualification=replace(QUAL, as_of=NOW + timedelta(seconds=1)))),
                    result(costs=book(qualification=replace(QUAL, as_of=None))),
                    result(costs=book([dict(c, currency="EUR") for c in COSTS], replace(QUAL, currency="EUR")))):
            self.assertEqual(got.state, "unavailable")
            self.assertTrue(got.reason)
            self.assertEqual((got.lines, got.costed, got.revenue_cents, got.uncovered_cents, got.cost,
                              got.profit, got.margin, got.shop_margin), (None,) * 8)

    def test_refuse_the_entire_batch_for_extra_fields_duplicate_ids_and_malformed_data(self):
        for change in ({"note": "PRIVATE-MARKER"}, {"unit_cost_cents": 0.1}, {"unit_cost_cents": -1},
                       {"unit_cost_cents": Decimal("NaN")}, {"source": "other"}, {"currency": "EUR"},
                       {"effective_from": datetime(2026, 11, 1)}, {"verified": 1}, {"record": "new"},
                       {"item": " "}, {"forgotten": "no"}):
            refused = book([{**COSTS[0], **change}, *COSTS[1:]])
            self.assertEqual(refused.bases, ())
            self.assertIsNotNone(refused.refused)
            self.assertNotIn("PRIVATE-MARKER", refused.refused)
            self.assertEqual(result(costs=refused).state, "unavailable")


if __name__ == "__main__":
    unittest.main()
