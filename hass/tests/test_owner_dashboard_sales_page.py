"""AGE-596 T016. A missing hour is neither a quiet hour nor a future one.

All figures below use the hand-reconciled records in test_owner_dashboard_sales_figures.
Issue ordinary requests under the same path that the console already accepts.
"""
import re
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from html import unescape
from unittest.mock import Mock

from hass.owner_dashboard import DashboardConfig, access, periods, sales_source, views
from hass.tests import test_owner_dashboard_sales_figures as figures
from hass.tests import test_owner_dashboard_movement as moves
from hass.tests.owner_dashboard_fixtures import IDENTITY, SALES_SOURCE, item, sale_record, till_state

NOW = figures.NOW
ON = DashboardConfig(enabled=True, owners=frozenset({"fixture-reader"}))
REPORT = (("view", "sales"),)


class Owner:
    def verify(self, request):
        return access.Session("fixture-reader", NOW + timedelta(days=1))


def get(projection=None, *, query=REPORT, now=NOW, sign_in=Owner(), path="/sells", **sources):
    if projection is not None:
        sources["sales"] = Mock(projection=Mock(return_value=projection))
    return views.handle(views.Request("GET", path, query), now=now, config=ON, sign_in=sign_in, sources=sources)


def text(fragment):
    return " ".join(unescape(re.sub("<[^>]+>", " ", fragment)).split())


def table(body, caption):
    start = body.index(f'<caption>{caption}</caption>')
    fragment = body[start:body.index("</table>", start)]
    return {text(name): [text(cell) for cell in re.findall(r"<td[^>]*>(.*?)</td>", cells)]
            for name, cells in re.findall(r'<tr><th scope="row">(.*?)</th>(.*?)</tr>', fragment)}


class SalesPage(unittest.TestCase):
    def test_rates_in_each_unit_and_no_linked_sales_are_separate_from_stock_drops(self):
        def catalog(count):
            return [item(k, name, count, unit_name=unit, modified=NOW - timedelta(days=32), hidden=k == "H")
                    for k, name, unit in (("I-AVO", "Avocado", "each"), ("I-LIME", "Lime", "lb"),
                                          ("I-HONEY", "Honey", "each"), ("N", "Idle", "each"), ("H", "Hidden", "lb"))]

        with till_state((NOW - timedelta(hours=1), catalog("15")), (NOW, catalog("1"))) as state:
            till = views.TillSource(state, IDENTITY)
            body = get(figures.qualified(), till=till).body.decode()
            unavailable = get(till=till).body.decode()
            stock = get(figures.qualified(), query=(), till=till).body.decode()
        self.assertEqual(list(table(body, "Slow movers").items()), [
            ("Honey", ["each", "1", "2"]), ("Avocado", ["each", "3", "6"]), ("Lime", ["lb", "1.5", "3"])])
        self.assertIn("0.5 covered days", body)
        self.assertIn("No recorded sales linked", body)
        self.assertIn("<li>Idle</li>", body)
        self.assertNotIn("Hidden", body)
        self.assertNotIn("never sold", body)
        self.assertIn("Incomplete history", body)   # less than 28 days of sales
        self.assertNotIn("<table", unavailable)
        self.assertNotIn("$20.50", stock)

    def test_estimated_days_have_their_own_dated_basis(self):
        with till_state((moves.NOW_R - timedelta(minutes=5), moves.RUNWAY_ROWS)) as state:
            body = get(moves.projection(), now=moves.NOW_R, till=views.TillSource(state, IDENTITY)).body.decode()
        self.assertEqual(table(body, "Estimated days left"), {"Run Each": ["10 each", "0.5", "20"]})
        self.assertIn("2026-10-23 00:00 PDT to 2026-11-20 00:00 PST", body)
        self.assertIn("2026-11-20 11:55 PST", body)
        self.assertIn("2026-11-20 11:50 PST", body)
        self.assertIn("Unit uncertain", body)
        self.assertNotIn("$", body)

    def test_the_last_hour_of_missing_sales_cannot_lower_a_rate(self):
        with till_state((NOW, [item("I-AVO", "Sample", "3", unit_name="each", modified=NOW - timedelta(days=2))])) as state:
            body = get(figures.qualified(), till=views.TillSource(state, IDENTITY), now=NOW + timedelta(hours=1)).body.decode()
        self.assertEqual(table(body, "Slow movers")["Sample"], ["each", "3", "6"])
        self.assertIn("Partial sales coverage", body)
        self.assertIn("Gaps from 2026-12-03 12:00 PST to 2026-12-03 13:00 PST", body)

    def test_period_and_navigation_and_default_refusal(self):
        for key in periods.KEYS:
            page = get(query=REPORT + (("period", key),))
            self.assertEqual(page.status, 200)
            body = page.body.decode()
            self.assertIn("No qualified sales source", body)
            self.assertIn(f'sells?period={key}&amp;view=sales" aria-current="page"', body)
            self.assertIn(f'href="?period={key}&amp;view=sales" aria-current="true"', body)
            self.assertIn(f'href="sells?period={key}"', body)
            for leaked in ("<table", "<meter", "$", "never sold"):
                self.assertNotIn(leaked, body)

    def test_no_reader_on_denial_or_bad_selection(self):
        sales, till = Mock(), Mock()
        for query in (REPORT * 2, (("view", ""),), (("view", "other"),), REPORT + (("period", "bad"),)):
            self.assertIs(get(query=query, sales=sales, till=till), views.BAD_REQUEST)
        self.assertIs(get(sign_in=access.NO_SIGN_IN, sales=sales, till=till), views.DENIED)
        self.assertEqual(sales.mock_calls + till.mock_calls, [])

    def test_totals_ranks_and_comparisons_match_the_read(self):
        with till_state((NOW, [item("I-AVO", "A & <B>"), item("I-HONEY", "Honey"), item("I-LIME", "Lime")])) as state:
            page = get(figures.qualified(), till=views.TillSource(state, IDENTITY))
            overview = get(figures.qualified(), path="/", query=())
        self.assertEqual(page.status, 200)
        body = page.body.decode()
        self.assertIn("$20.50", overview.body.decode())
        self.assertIn(SALES_SOURCE, body)
        self.assertIn("2026-12-03 12:00 PST", body)
        self.assertIn("2026-12-02 00:00 PST to 2026-12-02 12:00 PST", body)
        totals = table(body, "Sales figures")
        self.assertEqual(totals["Net item sales"][:3], ["$20.50", "$21.00", "-$0.50 (-2.4%)"])
        self.assertEqual(totals["Average sale"][0], "$10.25")
        self.assertEqual(totals["Units sold"][0], "4 each, 1.5 lb")
        self.assertEqual(totals["Completed orders"][:2], ["2", "2"])
        self.assertNotIn("<B>", body)
        self.assertEqual(table(body, "Items by net item sales")["A & <B>"][0], "$12.00")
        self.assertEqual(table(body, "Categories by net item sales")["Produce"][0], "$16.50")
        self.assertIn("-$3.00", body)
        self.assertEqual(table(body, "Net item sales by hour")["11:00 PST"][0], "-$9.00")
        self.assertEqual(table(body, "By weekday")["Thursday"][0], "$20.50")

    def test_a_gap_and_a_partial_hour_never_look_complete_or_outside_the_window(self):
        # Today 00:00–12:00 PST. The source covers 08:00–08:30 and 09:00–10:00.
        # The short bucket contains two lines worth $22.50. The full hour was quiet.
        start = NOW - timedelta(hours=4)
        spans = ((start, start + timedelta(minutes=30)), (start + timedelta(hours=1), start + timedelta(hours=2)))
        q = replace(figures.QUAL, spans=spans)
        refs = [sales_source.Reference(name, periods.Range(*spans[0]), value)
                for name, value in (("merchandise", 2250), ("discounts", 0), ("refunds", 0), ("orders", 1))]
        body = get(figures.qualified(qualification=q, references=refs)).body.decode()
        self.assertIn("Partial subtotal", body)
        self.assertIn("2026-12-03 08:00 PST to 2026-12-03 08:30 PST", body)
        self.assertNotIn("$20.50", body)
        for caption, suffix in (("Net item sales by hour", " PST"), ("By hour of day", "")):
            slots = table(body, caption)
            self.assertEqual(slots["07:00" + suffix][0], "Gap")
            self.assertEqual(slots["08:00" + suffix][0], "$22.50 (partial)")
            self.assertEqual(slots["09:00" + suffix][0], "$0.00")
            self.assertEqual(slots["10:00" + suffix][0], "Gap")
        self.assertEqual(table(body, "By hour of day")["12:00"][0], "Outside period")
        self.assertEqual(table(body, "By weekday")["Thursday"][0], "$22.50 (partial)")
        self.assertEqual(table(body, "By weekday")["Friday"][0], "Outside period")
        self.assertIn("Not compared", table(body, "Sales figures")["Net item sales"][2])

    def test_insufficient_evidence_is_never_money_or_a_chart(self):
        for projection in (figures.qualified(qualification=replace(figures.QUAL, ceiling=None)),
                           figures.qualified(references=[]), sales_source.current()):
            body = get(projection).body.decode()
            self.assertNotIn("$", body)
            self.assertNotIn("<meter", body)

    def test_an_old_stamp_cannot_certify_a_later_interval(self):
        projection = figures.qualified(qualification=replace(figures.QUAL, as_of=NOW - timedelta(hours=2)))
        for path, query in (("/", ()), ("/sells", REPORT)):
            self.assertNotIn(b"$", get(projection, path=path, query=query).body)

    def test_partial_prior_period_is_labeled_and_not_compared(self):
        earlier = figures.WED.start + timedelta(hours=8)
        qualification = replace(figures.QUAL, spans=((earlier, NOW),))
        refs = [replace(r, window=periods.Range(earlier, r.window.end)) if r.window == figures.WED else r
                for r in figures.REFERENCES]
        body = get(figures.qualified(qualification=qualification, references=refs)).body.decode()
        row = table(body, "Sales figures")["Net item sales"]
        self.assertEqual(row[:2], ["$20.50", "$21.00 (partial)"])
        self.assertIn("Not compared", row[2])
        self.assertIn("2026-12-02 08:00 PST to 2026-12-02 12:00 PST", row[3])

    def test_fall_back_distinguishes_the_two_occurrences_but_marks_the_combined_hour_partial(self):
        now = datetime(2026, 11, 1, 11, tzinfo=timezone.utc)
        start = now - timedelta(hours=3)
        window = periods.Range(start, start + timedelta(hours=1))
        qual = replace(figures.QUAL, spans=((start, window.end),), as_of=now)
        refs = [sales_source.Reference(name, window, value)
                for name, value in (("merchandise", 110), ("discounts", 0), ("refunds", 0))]
        record = sale_record("Fall", "F", start, 110)
        body = get(figures.qualified([record], qual, refs), now=now).body.decode()
        series = table(body, "Net item sales by hour")
        self.assertEqual((series["01:00 PDT"][0], series["01:00 PST"][0]), ("$1.10", "Gap"))
        self.assertEqual(table(body, "By hour of day")["01:00"][0], "$1.10 (partial)")

    def test_no_bar_for_zero_and_a_single_scale_for_both_signs(self):
        body = get(figures.qualified()).body.decode()
        self.assertEqual(re.findall(r'<meter class="(\w+)" min="0" max="(\d+)" value="(\d+)"', body),
                         [("pos", "2250", "2250"), ("pos", "2250", "700"), ("neg", "2250", "900")])

    def test_spring_forward_is_neither_a_gap_nor_a_quiet_hour(self):
        now = datetime(2026, 3, 8, 12, tzinfo=timezone.utc)
        window = periods.bounds("today", now).current
        qual = replace(figures.QUAL, spans=((window.start, window.end),), as_of=now)
        refs = [sales_source.Reference(name, window, 0) for name in sales_source.MONEY]
        body = get(figures.qualified([], qual, refs), now=now).body.decode()
        self.assertEqual(table(body, "By hour of day")["02:00"][0], "Not applicable · clocks moved forward")
        self.assertEqual(table(body, "By hour of day")["03:00"][0], "$0.00")

    def test_an_update_after_page_time_is_not_a_receipt(self):
        projection = figures.qualified(qualification=replace(figures.QUAL, as_of=NOW + timedelta(seconds=1)))
        page = get(projection)
        self.assertIn(b"No qualified sales source", page.body)
        self.assertNotIn(b"$", page.body)

    def test_the_small_chart_matches_the_amounts_above_below_and_on_the_zero_line(self):
        body = get(figures.qualified(), now=NOW + timedelta(minutes=1)).body.decode()
        plot = body.split('<figure class="trend">')[1].split("</figure>")[0]
        self.assertIn("Net item sales by hour · partial", plot)
        self.assertIn('aria-hidden="true" focusable="false"', plot)
        self.assertEqual(plot.count('class="quiet"'), 9)
        self.assertEqual(plot.count('class="gap"'), 1)
        # One scale. The 2250-cent and 700-cent bars end at the zero line. -900 starts there.
        self.assertEqual(re.findall(r'<rect class="(\w+)" x="\d+" y="([\d.]+)" width="8" height="([\d.]+)"', plot),
                         [("positive", "0.000", "71.429"), ("positive", "49.206", "22.222"),
                          ("negative", "71.429", "28.571")])
        self.assertNotIn(b"<svg", get().body)
