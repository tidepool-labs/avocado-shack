"""Owner dashboard sales gate (AGE-596, Spec Kit hass-owner-dashboard V04; tasks T011/T013).

Contract: no sales source qualifies today (docs/hass/OWNER-DASHBOARD-SALES.md), so every sales figure is unavailable,
never zero. A later admitted source enters only through hass.owner_dashboard.sales_source, which enables a component
only when it reconciles exactly with an independent total, counts each source event once, puts a refund at the moment
it happened, never adds units across different units, and keeps anything it cannot prove unavailable.

The expected values below are an independent reference written by hand from the invented records in DAY_RECORDS (PST =
UTC-8), not computed by the code under test. Believable bugs caught: a sales tile showing 0 with no source; a re-import
or a corrected line counted twice; a voided sale still counted; two order lines counted as two orders; a refund booked
to its sale's day or to its UTC date; a sale at Pacific midnight counted in the day before; pounds and eaches added into
one number; a missing discount or an uncovered day shown as 0; a conflicting revision silently picking a winner; a
component enabled by a clean import that does not match its reference; a customer, card or float amount let through.
"""
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from hass.owner_dashboard import coverage, periods, sales_source
from hass.owner_dashboard.periods import Range
from hass.owner_dashboard.sales_source import COMPONENTS, Qualification, Reference, normalize, reconcile, total
from hass.tests.owner_dashboard_fixtures import SALES_SOURCE, refund_record, sale_record


def z(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


# Pacific days as UTC ranges, by hand (PST = UTC-8).
DEC1 = Range(z(2026, 12, 1, 8), z(2026, 12, 2, 8))
DEC2 = Range(z(2026, 12, 2, 8), z(2026, 12, 3, 8))
DEC3 = Range(z(2026, 12, 3, 8), z(2026, 12, 4, 8))
UTC_DEC3 = Range(z(2026, 12, 3), z(2026, 12, 4))        # the wrong (UTC calendar) day
COVERED = (z(2026, 11, 30, 8), z(2026, 12, 4, 8))     # the source proves Nov 30 - Dec 3 Pacific complete
AS_OF = z(2026, 12, 3, 7, 50)
QUAL = Qualification(SALES_SOURCE, "USD", frozenset(COMPONENTS), (COVERED,), AS_OF, timedelta(hours=1))
PAGE = z(2026, 12, 3, 8, 10)                            # 10 min after the last successful source update

S1 = sale_record("S1", "O1", z(2026, 12, 2, 18), 1000, discount_cents=100, item="I-A", units="2", category="Pantry")
DAY_RECORDS = [
    sale_record("S0", "O5", z(2026, 12, 2, 8), 200, item="I-C"),                         # exactly Pacific midnight Dec 2
    S1,
    sale_record("S2", "O1", z(2026, 12, 2, 18), 450, item="I-B", unit="lb", units="1.5", category="Produce"),
    sale_record("S3", "O2", z(2026, 12, 2, 23), 900, item="I-A"),
    sale_record("S3", "O2", z(2026, 12, 2, 23), 800, item="I-A", version=2),          # corrected line
    dict(S1),                                                                           # the same line imported again
    sale_record("S4", "O3", z(2026, 12, 1, 20), 600, item="I-A"),
    sale_record("S4", "O3", z(2026, 12, 1, 20), 600, item="I-A", version=2, status="void"),  # voided later
    sale_record("S5", "O4", z(2026, 12, 1, 17), 500, item="I-C"),
    refund_record("R1", z(2026, 12, 3, 7, 30), 500, original="S5", item="I-C"),       # Dec 2 23:30 Pacific
]

# Independent reference, by hand. Dec 2: S0 200 + S1 1000 + S2 450 + S3(v2) 800; discounts S1 100; orders O5, O1, O2;
# units: each S0 1 + S1 2 + S3 1, lb S2 1.5; refund R1 500 (1 each). Dec 1: S5 500, order O4 (S4 voided). Dec 3: nothing.
EXPECTED = {
    DEC1: {"merchandise": 500, "discounts": 0, "refunds": 0, "orders": 1, "units": (("each", Decimal(1)),),
           "returned_units": ()},
    DEC2: {"merchandise": 2450, "discounts": 100, "refunds": 500, "orders": 3,
           "units": (("each", Decimal(4)), ("lb", Decimal("1.5"))), "returned_units": (("each", Decimal(1)),)},
    DEC3: {"merchandise": 0, "discounts": 0, "refunds": 0, "orders": 0, "units": (), "returned_units": ()},
}


def references(overrides=None):
    """Daily authoritative totals for Dec 1 and Dec 2 (units as {unit: quantity} mappings), optionally overridden."""
    refs = []
    for day in (DEC1, DEC2):
        for component, value in EXPECTED[day].items():
            value = (overrides or {}).get((day, component), value)
            refs.append(Reference(component, day, dict(value) if isinstance(value, tuple) else value))
    return refs


def qualified(records=None, refs=None, qualification=QUAL):
    projection = normalize(DAY_RECORDS if records is None else records, qualification)
    return reconcile(projection, references() if refs is None else refs)


class NoSourceToday(unittest.TestCase):
    def test_the_live_gate_is_off_and_every_component_is_unavailable_not_zero(self):
        live = sales_source.current()
        self.assertEqual(live.qualification, sales_source.NO_SOURCE)
        self.assertEqual(live.enabled, frozenset())
        for component in COMPONENTS:
            metric = total(live, component, DEC2, PAGE)
            self.assertIsNone(metric.value, component)
            self.assertEqual(metric.coverage.state, "unavailable")
            self.assertEqual(metric.coverage.reason, sales_source.NO_SOURCE_REASON)
            self.assertEqual(metric.coverage.freshness, "unknown")

    def test_records_offered_without_a_qualified_source_are_not_used(self):
        projection = reconcile(normalize(DAY_RECORDS, sales_source.NO_SOURCE), references())
        self.assertEqual((projection.events, projection.enabled), ((), frozenset()))
        self.assertIsNone(total(projection, "merchandise", DEC2, PAGE).value)


class ReconciledSource(unittest.TestCase):
    def test_each_day_matches_the_independent_reference(self):
        projection = qualified()
        self.assertEqual(projection.enabled, frozenset(COMPONENTS))
        for day, expected in EXPECTED.items():
            for component, want in expected.items():
                metric = total(projection, component, day, PAGE)
                self.assertEqual(metric.value, want, (day, component))
                self.assertEqual(metric.coverage.state, "measured")
                self.assertEqual(metric.coverage.freshness, "fresh")

    def test_reimports_corrections_and_voids_count_each_line_once(self):
        projection = qualified()
        keys = [event.key for event in projection.events]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(sorted(key[1] for key in keys), ["R1", "S0", "S1", "S2", "S3", "S5"])
        self.assertEqual(projection.excluded, 1)        # S4, voided by its later version
        # The order of arrival does not matter.
        again = qualified(list(reversed(DAY_RECORDS)))
        self.assertEqual(total(again, "merchandise", DEC2, PAGE).value, 2450)
        self.assertEqual(total(again, "orders", DEC1, PAGE).value, 1)

    def test_a_refund_counts_when_it_happened_on_the_pacific_day(self):
        projection = qualified()
        self.assertEqual(total(projection, "refunds", DEC2, PAGE).value, 500)
        self.assertEqual(total(projection, "refunds", DEC1, PAGE).value, 0)     # not its sale's day
        self.assertEqual(total(projection, "refunds", DEC3, PAGE).value, 0)     # not its UTC date
        self.assertEqual(total(projection, "refunds", UTC_DEC3, PAGE).value, 500)
        today = periods.bounds("today", z(2026, 12, 3, 7, 45))               # Dec 2, 23:45 Pacific
        self.assertEqual(total(projection, "refunds", today.current, PAGE).value, 500)
        self.assertEqual(total(projection, "merchandise", today.prior, PAGE).value, 500)

    def test_a_sale_at_pacific_midnight_belongs_to_the_day_it_starts(self):
        projection = qualified([sale_record("M", "OM", z(2026, 12, 2, 8), 300)],
                               [Reference("merchandise", DEC2, 300)],
                               Qualification(SALES_SOURCE, "USD", frozenset({"merchandise"}), (COVERED,), AS_OF))
        self.assertEqual(total(projection, "merchandise", DEC2, PAGE).value, 300)
        self.assertEqual(total(projection, "merchandise", DEC1, PAGE).value, 0)

    def test_units_stay_per_unit_and_are_never_added_across_units(self):
        units = total(qualified(), "units", DEC2, PAGE).value
        self.assertEqual(units, (("each", Decimal(4)), ("lb", Decimal("1.5"))))
        self.assertNotIn(Decimal("5.5"), [quantity for _, quantity in units])

    def test_a_refund_only_day_has_zero_orders_only_where_coverage_proves_it(self):
        projection = qualified()
        refund_hour = Range(z(2026, 12, 3, 7), z(2026, 12, 3, 8))
        self.assertEqual(total(projection, "orders", refund_hour, PAGE).value, 0)
        self.assertEqual(total(projection, "refunds", refund_hour, PAGE).value, 500)


class UnavailableIsNeverZero(unittest.TestCase):
    def test_an_unclaimed_component_is_unavailable(self):
        only_money = Qualification(SALES_SOURCE, "USD", frozenset({"merchandise"}), (COVERED,), AS_OF)
        projection = qualified(qualification=only_money)
        self.assertEqual(projection.enabled, frozenset({"merchandise"}))
        metric = total(projection, "refunds", DEC3, PAGE)
        self.assertIsNone(metric.value)
        self.assertEqual((metric.coverage.state, metric.coverage.reason), ("unavailable", "not qualified"))

    def test_a_component_that_does_not_match_its_reference_stays_off(self):
        # The authoritative Dec 2 total disagrees with the source's 2450, so merchandise is not enabled, while the
        # components that match stay enabled; a claimed component given no reference is never enabled by the import.
        projection = qualified(refs=references({(DEC2, "merchandise"): 2350}))
        self.assertNotIn("merchandise", projection.enabled)
        self.assertIn("merchandise", projection.failed)
        self.assertEqual(total(projection, "merchandise", DEC3, PAGE).coverage.reason, "did not reconcile")
        self.assertEqual(total(projection, "discounts", DEC2, PAGE).value, 100)
        unreferenced = qualified(refs=[r for r in references() if r.component != "orders"])
        self.assertNotIn("orders", unreferenced.enabled)
        self.assertIsNone(total(unreferenced, "orders", DEC2, PAGE).value)

    def test_a_unit_reference_that_merges_units_fails(self):
        projection = qualified(refs=references({(DEC2, "units"): (("each", Decimal("5.5")),)}))
        self.assertNotIn("units", projection.enabled)

    def test_a_missing_amount_is_unavailable_not_zero(self):
        records = [sale_record("A", "OA", z(2026, 12, 2, 18), 1000, discount_cents=None),
                   sale_record("B", "OB", z(2026, 12, 2, 19), 500, units=None, unit=None)]
        qual = Qualification(SALES_SOURCE, "USD", frozenset(COMPONENTS), (COVERED,), AS_OF)
        projection = normalize(records, qual)
        projection = sales_source.Projection(qual, projection.events, enabled=frozenset(COMPONENTS))
        self.assertEqual(total(projection, "merchandise", DEC2, PAGE).value, 1500)
        for component in ("discounts", "units"):
            metric = total(projection, component, DEC2, PAGE)
            self.assertIsNone(metric.value, component)
            self.assertEqual(metric.coverage.reason, "a counted record lacks this amount")
        # Reconciliation cannot enable a component whose records lack the amount.
        self.assertNotIn("discounts", reconcile(normalize(records, qual), [Reference("discounts", DEC2, 0)]).enabled)

    def test_uncovered_time_is_unavailable_and_partial_coverage_is_a_labelled_subtotal(self):
        # A record dated before the proven coverage (Nov 29 Pacific) is present but never counted.
        projection = qualified(DAY_RECORDS + [sale_record("U", "OU", z(2026, 11, 29, 20), 700)])
        self.assertIn("merchandise", projection.enabled)
        outside = total(projection, "merchandise", Range(z(2026, 11, 20, 8), z(2026, 11, 21, 8)), PAGE)
        self.assertIsNone(outside.value)
        self.assertEqual(outside.coverage.state, "unavailable")
        straddle = total(projection, "merchandise", Range(z(2026, 11, 29, 8), z(2026, 12, 2, 8)), PAGE)
        self.assertEqual(straddle.value, 500)
        self.assertEqual(straddle.coverage.state, "partial")
        self.assertEqual(straddle.coverage.gaps, (Range(z(2026, 11, 29, 8), z(2026, 11, 30, 8)),))
        self.assertIsNone(total(projection, "merchandise", None, PAGE).value)     # All time with no range

    def test_conflicting_revisions_leave_the_days_they_touch_unavailable(self):
        clash = [sale_record("X", "OX", z(2026, 12, 2, 20), 300), sale_record("X", "OX", z(2026, 12, 2, 20), 350)]
        for records in (DAY_RECORDS + clash, clash + DAY_RECORDS):
            projection = qualified(records)
            self.assertNotIn("merchandise", projection.enabled)     # Dec 2's reference cannot be checked
            self.assertEqual(projection.enabled, frozenset())
        lenient = sales_source.Projection(QUAL, projection.events, projection.conflicts, enabled=frozenset(COMPONENTS))
        metric = total(lenient, "merchandise", DEC2, PAGE)
        self.assertIsNone(metric.value)
        self.assertEqual(metric.coverage.reason, "conflicting source revisions")
        self.assertEqual(total(lenient, "merchandise", DEC1, PAGE).value, 500)
        # A higher version settles it.
        settled = clash + [sale_record("X", "OX", z(2026, 12, 2, 20), 320, version=2)]
        self.assertEqual(normalize(settled, QUAL).conflicts, ())

    def test_freshness_follows_the_qualified_ceiling(self):
        projection = qualified()
        self.assertEqual(total(projection, "orders", DEC2, z(2026, 12, 3, 10)).coverage.freshness, "stale")
        no_ceiling = qualified(qualification=Qualification(SALES_SOURCE, "USD", frozenset(COMPONENTS), (COVERED,),
                                                           AS_OF))
        self.assertEqual(total(no_ceiling, "orders", DEC2, PAGE).coverage.freshness, "unknown")

    def test_a_source_with_no_update_time_is_refused_not_quoted(self):
        # coverage.quotable lets an unknown freshness with no as-of through; the gate must refuse such a source first.
        unstamped = Qualification(SALES_SOURCE, "USD", frozenset(COMPONENTS), (COVERED,), None, timedelta(hours=1))
        projection = qualified(qualification=unstamped)
        self.assertEqual((projection.refused, projection.enabled), (sales_source.NO_STAMP_REASON, frozenset()))
        for component in COMPONENTS:
            self.assertIsNone(total(projection, component, DEC2, PAGE).value)
        # Built past the gate (enabled by hand, no stamp): total() still quotes nothing.
        lenient = sales_source.Projection(unstamped, qualified().events, enabled=frozenset(COMPONENTS))
        for component in COMPONENTS:
            metric = total(lenient, component, DEC2, PAGE)
            self.assertEqual((metric.value, metric.coverage.reason), (None, sales_source.NO_STAMP_REASON))


class OnlyAllowlistedRecords(unittest.TestCase):
    def refused(self, record):
        projection = reconcile(normalize(DAY_RECORDS + [record], QUAL), references())
        self.assertIsNotNone(projection.refused)
        self.assertEqual((projection.events, projection.enabled), ((), frozenset()))
        self.assertIsNone(total(projection, "merchandise", DEC2, PAGE).value)
        return projection.refused

    def test_private_fields_refuse_the_whole_batch_without_echoing_them(self):
        for extra in ({"customer": "Pat Example"}, {"card_last4": "4242"}, {"employee": "E-77"}, {"tax_cents": 9},
                      {"tip_cents": 100}):
            reason = self.refused(dict(sale_record("P", "OP", z(2026, 12, 2, 18), 100), **extra))
            for value in extra.values():
                self.assertNotIn(str(value), reason)

    def test_inexact_naive_foreign_or_malformed_records_are_refused(self):
        when = z(2026, 12, 2, 18)
        bad = [
            sale_record("F", "OF", when, 10.5),                                    # float money
            sale_record("F", "OF", when, True),                                    # a bool is not cents
            sale_record("F", "OF", when, -100),                                    # negative merchandise
            sale_record("F", "OF", when.replace(tzinfo=None), 100),                # naive time
            sale_record("F", "OF", when, 100, currency="CAD"),                     # another currency
            sale_record("F", "OF", when, 100, source="another-export"),            # another source
            sale_record("F", None, when, 100),                                     # a sale with no order
            dict(sale_record("F", "OF", when, 100), category=["Pantry", "Gifts"]),  # fan-out across categories
            dict(sale_record("F", "OF", when, 100), units=float("1.5")),           # float units
            dict(sale_record("F", "OF", when, 100), units=Decimal("NaN")),
            sale_record("F", "OF", when, 100, unit=None),                          # units with no unit
            dict(sale_record("F", "OF", when, 100), kind="payment"),
            dict(refund_record("F", when, 100), merchandise_cents=100),            # a refund posing as a sale
        ]
        for record in bad:
            with self.subTest(record=sorted(record)):
                self.refused(record)

    def test_one_recorded_category_or_unknown(self):
        projection = normalize([sale_record("C", "OC", z(2026, 12, 2, 18), 100)], QUAL)
        self.assertEqual(projection.events[0].category, sales_source.UNKNOWN_CATEGORY)


class Coverage(unittest.TestCase):
    def test_measured_coverage_is_reused_from_the_shared_coverage_rules(self):
        metric = total(qualified(), "merchandise", DEC2, PAGE)
        self.assertEqual(metric.coverage, coverage.assess((COVERED,), DEC2, freshness="fresh", as_of=AS_OF))


if __name__ == "__main__":
    unittest.main()
