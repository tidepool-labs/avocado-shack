"""Owner dashboard Sales page (AGE-596, Spec Kit hass-owner-dashboard V03-V04 and V07 through the served page; task T016).

Contract: the Sales page shows two panels from two sources that never feed each other. Measured sales come only through
the sales gate: with no qualified source (today) the panel is one stated reason and shows no amount, chart, ranking,
slow mover or runway; with a reconciled source it shows each figure with its coverage, the earlier comparable value and
change, a chart that is a data table with written amounts, rankings that never rank lines linked to no item, hour and
weekday views that say which slots the period does not reach, slow movers within one unit, and no "never sold" claim.
Observed stock decreases come only from the till's reads, under their fixed label that says they include stock edits and
are not sales, with their covered intervals and the items left out.

The expected values are an independent reference written by hand from the invented records in
test_owner_dashboard_sales_figures (Thursday 2026-12-03 to 12:00 Pacific; PST = UTC-8) and the till reads below, not
computed by the code under test. Believable bugs caught: a page that shows $0.00 or an empty chart instead of "not
available" with no source; a stock decrease, or the proxy's label, missing or turned into a sale; a change computed
against a different day, or a percent against a zero baseline; an unlinked refund ranked under no item or dropped from
the note; afternoon hours of an unfinished day shown as zero sales; a repeated fall-back hour merged into one row; pounds
compared with eaches among slow movers; a hidden item listed; an untrusted source stamp still showing figures; a "never
sold" claim; a slow warm load. Extends the sales-figure and movement tests only through the page they feed.
"""
import re
import time
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from html import unescape

from hass.owner_dashboard import DashboardConfig, periods, views
from hass.owner_dashboard.access import Session
from hass.owner_dashboard.sales_source import COMPONENTS, Qualification, Reference, normalize, reconcile
from hass.tests import test_owner_dashboard_sales_figures as figures
from hass.tests.owner_dashboard_fixtures import IDENTITY, SALES_SOURCE, item, sale_record, till_state

OWNER = "sales-page-owner-canary"
ON = DashboardConfig(enabled=True, owners=frozenset({OWNER}))
NOW = figures.NOW                                   # Thursday 2026-12-03 12:00 Pacific
TAG = re.compile(r"<[^>]+>")
ROW = re.compile(r'<tr><th scope="row">(.*?)</th>(.*?)</tr>')
CELL = re.compile(r"<td[^>]*>(.*?)</td>")

# The till: the items the sales records name, plus one with no sales and one hidden. Two reads 15 minutes apart, the
# second the snapshot: Avocado drops 10 -> 7 (an observed decrease of 3), Honey is restocked 4 -> 6 (never negative).
TILL = {"I-AVO": ("Fixture Avocado", "each"), "I-HONEY": ("Fixture Honey", "each"), "I-LIME": ("Fixture Lime", "lb"),
        "I-IDLE": ("Fixture Idle", "each"), "I-HIDE": ("Fixture Hidden", "each")}
READ1, READ2 = NOW - timedelta(minutes=20), NOW - timedelta(minutes=5)
COUNTS = ({"I-AVO": "10", "I-HONEY": "4", "I-LIME": "3", "I-IDLE": "5", "I-HIDE": "5"},
          {"I-AVO": "7", "I-HONEY": "6", "I-LIME": "3", "I-IDLE": "5", "I-HIDE": "5"})
EDITED = datetime(2026, 12, 1, 18, tzinfo=timezone.utc)


def pulls(at=(READ1, READ2), counts=COUNTS, extra=()):
    return [(when, [item(k, TILL[k][0], stock[k], unit_name=TILL[k][1], hidden=k == "I-HIDE", modified=EDITED)
                    for k in TILL] + list(extra)) for when, stock in zip(at, counts)]


class SignIn:
    def verify(self, request):
        return Session(OWNER, NOW + timedelta(days=60))


class Sales:
    """A sales reader handing the page one fixed projection (the host would hand it the gate's projection)."""

    def __init__(self, projection):
        self.value = projection

    def projection(self):
        return self.value


def get(sources, query=(), now=NOW, path="/sales"):
    return views.handle(views.Request("GET", path, tuple(query)), now=now, config=ON, sign_in=SignIn(),
                        sources=sources)


def text(fragment):
    return " ".join(unescape(TAG.sub(" ", fragment)).split())


def panel(body, heading_id):
    page = body.decode()
    start = page.index(f'id="{heading_id}"')
    return page[start:page.index("</section>", start)]


def rows(fragment):
    """{row header: [cell text, ...]} for every table row in `fragment`, in order."""
    return [(text(head), [text(c) for c in CELL.findall(cells)]) for head, cells in ROW.findall(fragment)]


def table(fragment, caption):
    start = fragment.index(caption)
    return rows(fragment[start:fragment.index("</table>", start)])


class NoSalesSource(unittest.TestCase):
    def test_every_period_says_not_available_and_shows_no_sales_number(self):
        with till_state(*pulls()) as state:
            till = views.TillSource(state, IDENTITY)
            for key in periods.KEYS:
                with self.subTest(period=key):
                    page = get({"till": till}, (("period", key),))
                    self.assertEqual((page.status, page.outcome), (200, "shown"))
                    sales = panel(page.body, "sales-heading")
                    self.assertIn("Not available: no qualified sales source.", sales)
                    for shown in ("$", "<table", "<meter", "Slow movers", "Days left", "never sold"):
                        self.assertNotIn(shown, sales)
                    self.assertIn(b'href="sales?period=' + key.encode() + b'" aria-current="page"', page.body)

    def test_observed_decreases_keep_their_label_and_are_never_sales(self):
        with till_state(*pulls()) as state:
            page = get({"till": views.TillSource(state, IDENTITY)})
        stock = panel(page.body, "stock-heading")
        self.assertTrue(stock.startswith('id="stock-heading">Observed stock decreases \u2014 includes stock edits; '
                                         "not sales</h2>"))
        # By hand: one pair (READ1 -> READ2), wholly inside today. Avocado 10 -> 7; Honey's restock is not negative.
        # Every till item is listed in name order (the proxy is not an alert: hidden items count too), each with
        # exactly the interval it was counted over.
        pair = "partial: 2026-12-03 11:40 to 2026-12-03 11:55 Pacific"
        self.assertEqual(table(stock, "<caption"), [
            ("Fixture Avocado", ["each", "3", "1", "0", pair]), ("Fixture Hidden", ["each", "0", "1", "0", pair]),
            ("Fixture Honey", ["each", "0", "1", "0", pair]), ("Fixture Idle", ["each", "0", "1", "0", pair]),
            ("Fixture Lime", ["lb", "0", "1", "0", pair])])
        self.assertIn("Total, per unit (never added across units), only over the intervals counted for every item of "
                      f"that unit: each: 3, {pair} lb: 0, {pair}", text(stock))
        self.assertIn("Counted for every item listed: Partial, estimated. covers 2026-12-03 11:40 to 2026-12-03 11:55 "
                      "Pacific", text(stock))
        self.assertNotIn("$", stock)
        # All time starts at the till's earliest read, so the same pair is counted there too.
        with till_state(*pulls()) as state:
            all_time = panel(get({"till": views.TillSource(state, IDENTITY)}, (("period", "all"),)).body,
                             "stock-heading")
        first = table(all_time, "<caption")[0]
        self.assertEqual((first[0], first[1][:4]), ("Fixture Avocado", ["each", "3", "1", "0"]))
        # One read only: no pair, so no covered interval. That is a gap, never a total of zero, and every counted
        # item is still listed as left out.
        with till_state(*pulls(at=(READ2,), counts=COUNTS[1:])) as state:
            single = panel(get({"till": views.TillSource(state, IDENTITY)}).body, "stock-heading")
        self.assertIn("No covered interval in this period, so no decrease is shown (not zero).", single)
        self.assertNotIn("Total", single)
        self.assertIn("Fixture Avocado: no comparable pair of reads", text(single))


class QualifiedSource(unittest.TestCase):
    def setUp(self):
        self._cm = till_state(*pulls())
        state = self._cm.__enter__()
        self.addCleanup(self._cm.__exit__, None, None, None)
        self.sources = {"till": views.TillSource(state, IDENTITY), "sales": Sales(figures.qualified())}

    def test_figures_with_coverage_earlier_value_and_change(self):
        sales = panel(get(self.sources).body, "sales-heading")
        got = {name: cells for name, cells in table(sales, 'id="figures-caption"')}
        # (this period, earlier period to the same clock, change): figures.TODAY and figures.YESTERDAY_TO_NOON by hand
        expected = {
            "Net item sales": ("$20.50", "$21.00", "-$0.50 (-2.4%)"),
            "Completed orders": ("2", "2", "+0 (0.0%)"),
            "Average sale (net item sales / completed orders)": ("$10.25", "$10.50", "-$0.25 (-2.4%)"),
            "Merchandise refunds": ("$9.00", "$0.00", "+$9.00 (no percent: the earlier value is zero or less)"),
            "Units sold": ("4 each, 1.5 lb", "4 each",
                           "+0 each (0.0%); +1.5 lb (no percent: the earlier value is zero or less)"),
        }
        for name, (value, prior, change) in expected.items():
            with self.subTest(name):
                self.assertEqual((got[name][0], got[name][2], got[name][3]), (value, prior, change))
                self.assertTrue(got[name][1].startswith("Measured. covers 2026-12-03 00:00 to 2026-12-03 12:00 "
                                                        "Pacific. source current, last update 2026-12-03 12:00"))
        all_time = {n: c for n, c in table(panel(get(self.sources, (("period", "all"),)).body, "sales-heading"),
                                           'id="figures-caption"')}
        self.assertEqual(all_time["Net item sales"][2:], ["Not applicable", "Not applicable"])

    def test_chart_is_a_table_of_written_amounts_for_each_hour(self):
        sales = panel(get(self.sources).body, "sales-heading")
        chart = table(sales, 'id="chart-caption"')
        self.assertEqual(len(chart), 12)                                  # 00:00 to 11:00 PST, the hours so far
        self.assertEqual(sales.count("<meter"), 12)
        by_hour = {name: cells for name, cells in chart}
        # B1+B2 at 08:15 PST; B3 at 10:40 PST less B3's discount; R1+R2 refunds at 11:05/11:10 PST.
        self.assertEqual(by_hour["08:00 PST"], ["2026-12-03 08:00 to 2026-12-03 09:00", "$22.50", "1", ""])
        self.assertEqual(by_hour["10:00 PST"][1:3], ["$7.00", "1"])
        self.assertEqual(by_hour["11:00 PST"][1:3], ["-$9.00", "0"])
        self.assertEqual(by_hour["09:00 PST"][1:3], ["$0.00", "0"])     # covered and quiet: a genuine zero
        self.assertIn("By hour, 12 buckets. Shown total $20.50; highest 08:00 PST at $22.50.", text(sales))
        self.assertNotIn(" style=", sales)                                # bars need no inline style

    def test_rankings_name_items_and_keep_unlinked_lines_out(self):
        sales = panel(get(self.sources).body, "sales-heading")
        # Avocado: B1 $18.00 less R1 $6.00 (refund of A4, an Avocado line); Honey B3 $8.00 - $1.00; Lime B2 $4.50.
        self.assertEqual(table(sales, "Items by net item sales: highest"), [
            ("Fixture Avocado", ["$12.00", "2"]), ("Fixture Honey", ["$7.00", "1"]), ("Fixture Lime", ["$4.50", "1"])])
        self.assertIn("1 lines (-$3.00) are linked to no item: they are in net item sales but not ranked.", text(sales))
        self.assertEqual(table(sales, "Categories by net item sales: highest"), [
            ("Produce", ["$16.50", "3"]), ("Pantry", ["$7.00", "1"]), ("Unknown category", ["-$3.00", "1"])])

    def test_hours_after_the_page_instant_are_not_in_the_period(self):
        sales = panel(get(self.sources).body, "sales-heading")
        hours = dict(table(sales, "Hour (Pacific)"))
        self.assertEqual(hours["08:00"], ["$22.50", "1"])
        self.assertEqual(hours["11:00"], ["-$9.00", "0"])
        self.assertEqual(hours["12:00"], ["not in the period", ""])
        self.assertEqual(hours["23:00"], ["not in the period", ""])
        days = dict(table(sales, "Weekday</th>"))
        self.assertEqual((days["Thursday"], days["Wednesday"]), (["$20.50", "2"], ["not in the period", ""]))

    def test_slow_movers_within_one_unit_and_no_never_sold(self):
        body = get(self.sources).body
        sales = panel(body, "sales-heading")
        # Covered today: 00:00 to 12:00 = 0.5 day. Honey 1 each -> 2/day, Avocado 3 each -> 6/day, Lime 1.5 lb -> 3/day.
        self.assertEqual(table(sales, 'aria-label="Slow movers"'), [
            ("Fixture Honey", ["each", "1", "2"]), ("Fixture Avocado", ["each", "3", "6"]),
            ("Fixture Lime", ["lb", "1.5", "3"])])
        self.assertIn("over 0.5 covered days", text(sales))
        self.assertIn("No recorded sales in the covered dates (sales before them are not known): Fixture Idle.",
                      text(sales))
        self.assertNotIn("Fixture Hidden", sales)
        self.assertNotIn(b"never sold", body)
        # The source proves coverage only from Nov 23: the 28 days before today are not all covered.
        self.assertIn("No estimate for 4 items: the 28 completed days before today are not all covered.", text(sales))
        self.assertNotIn("Days left (estimate)", sales)

    def test_an_untrusted_source_stamp_shows_no_figure_or_chart(self):
        untrusted = figures.qualified(qualification=Qualification(
            SALES_SOURCE, "USD", frozenset(COMPONENTS), (figures.PROVEN,), figures.NOW, None))   # no qualified ceiling
        sales = panel(get(dict(self.sources, sales=Sales(untrusted))).body, "sales-heading")
        self.assertNotIn("$", sales)
        self.assertNotIn("<meter", sales)
        self.assertIn("Chart not available: the sales source's last update is too old or cannot be trusted.",
                      text(sales))
        self.assertIn("Withheld: the sales source's last update is too old or cannot be trusted.", text(sales))

    def test_sales_without_a_till_and_a_till_without_sales_stay_apart(self):
        no_till = get({"sales": self.sources["sales"]}).body
        self.assertIn("$20.50", panel(no_till, "sales-heading"))
        self.assertIn("Not available: no till snapshot.", panel(no_till, "stock-heading"))
        self.assertIn("<h3>Slow movers</h3><p>Not available: no till snapshot.</p>", panel(no_till, "sales-heading"))
        with_both = get(self.sources).body
        self.assertEqual(panel(with_both, "stock-heading"),
                         panel(get({"till": self.sources["till"]}).body, "stock-heading"))

    def test_bad_parameters_are_refused(self):
        for query in ((("period", "zz"),), (("q", "x"),), (("period", "today"), ("period", "week"))):
            with self.subTest(query=query):
                self.assertIs(get(self.sources, query), views.BAD_REQUEST)

    def test_twenty_warm_loads_each_within_two_seconds(self):
        # V07 for the Sales page: at least 19 of 20 warm loads within 2 s for a month, with a qualified source.
        get(self.sources, (("period", "month"),))
        times = []
        for _ in range(20):
            start = time.perf_counter()
            self.assertEqual(get(self.sources, (("period", "month"),)).status, 200)
            times.append(time.perf_counter() - start)
        self.assertGreaterEqual(sum(t < 2.0 for t in times), 19)


def z(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


class FallBack(unittest.TestCase):
    def test_the_repeated_hour_is_two_rows_told_apart_by_offset(self):
        # Sunday 2026-11-01: 01:00-02:00 Pacific happens twice (PDT, UTC-7, then PST, UTC-8). Page at 12:00 PST.
        now = z(2026, 11, 1, 20)
        day = periods.Range(z(2026, 11, 1, 7), now)
        qual = Qualification(SALES_SOURCE, "USD", frozenset(COMPONENTS), ((z(2026, 10, 30, 7), now),), now,
                             timedelta(hours=1))
        records = [sale_record("FB1", "FB-O1", z(2026, 11, 1, 8, 30), 1000, item="I-AVO"),    # 01:30 PDT
                   sale_record("FB2", "FB-O2", z(2026, 11, 1, 9, 30), 500, item="I-AVO")]     # 01:30 PST
        refs = [Reference("merchandise", day, 1500), Reference("discounts", day, 0), Reference("refunds", day, 0),
                Reference("orders", day, 2), Reference("units", day, {"each": Decimal(2)}),
                Reference("returned_units", day, {})]
        projection = reconcile(normalize(records, qual), refs)
        self.assertEqual(projection.enabled, frozenset(COMPONENTS))
        sales = panel(get({"sales": Sales(projection)}, now=now).body, "sales-heading")
        chart = dict(table(sales, 'id="chart-caption"'))
        self.assertEqual(len(chart), 13)                                 # 00, 01 PDT, 01 PST, 02 ... 11
        self.assertEqual((chart["01:00 PDT"][1], chart["01:00 PST"][1]), ("$10.00", "$5.00"))
        self.assertEqual(dict(table(sales, "Hour (Pacific)"))["01:00"], ["$15.00", "2"])   # both in the civil hour


if __name__ == "__main__":
    unittest.main()
