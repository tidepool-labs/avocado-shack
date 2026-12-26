"""AGE-596 T020. A matched fraction must not look like the entire shop or be visible signed out."""
import unittest
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

from hass.owner_dashboard import access, periods, sales_source, views
from hass.tests import test_owner_dashboard_margin as costs
from hass.tests import test_owner_dashboard_sales_figures as figures
from hass.tests.owner_dashboard_fixtures import IDENTITY, SALES_SOURCE, item, sale_record, till_state
from hass.tests.test_owner_dashboard_sales_page import NOW, get, table, text

REPORT = (("view", "margin"),)


def feed(book=None):
    return Mock(book=Mock(return_value=book or costs.book()))


class MarginPage(unittest.TestCase):
    def test_withheld_until_both_sources_qualify(self):
        forbidden = Mock()
        for key in periods.KEYS:
            query = REPORT + (("period", key),)
            page = get(query=query, costs=forbidden)
            self.assertEqual(page.status, 200)
            body = page.body.decode()
            self.assertIn(f'sells?period={key}&amp;view=margin" aria-current="page"', body)
            self.assertIn(f'?period={key}&amp;view=margin" aria-current="true"', body)
            self.assertIn("qualified sales and dated purchase costs", body)
            self.assertNotIn("$", body)
            self.assertNotIn("<table", body)
        self.assertEqual(forbidden.mock_calls, [])
        self.assertIn(b"no qualified cost source", get(figures.qualified(), query=REPORT).body)

    def test_denied_or_bad_selection_reads_nothing(self):
        sources = {key: Mock() for key in ("sales", "costs", "till")}
        for path, query in (("/", ()), ("/sells", REPORT)):
            self.assertIs(get(path=path, query=query, sign_in=access.NO_SIGN_IN, **sources), views.DENIED)
        for query in (REPORT * 2, REPORT + (("period", "other"),)):
            self.assertIs(get(query=query, **sources), views.BAD_REQUEST)
        self.assertFalse(any(reader.mock_calls for reader in sources.values()))

    def test_covered_items_net_profit_weighted_ratio_and_signed_gaps(self):
        with till_state((NOW, [item("I-AVO", "A & <B>"), item("I-HONEY", "Honey"), item("I-LIME", "Lime")])) as state:
            page = get(figures.qualified(), query=REPORT, costs=feed(), till=views.TillSource(state, IDENTITY))
        self.assertEqual(page.status, 200)
        body = page.body.decode()
        self.assertIn(SALES_SOURCE, body)
        self.assertIn("fixture ledger", body)
        self.assertIn("2026-12-03 00:00 PST to 2026-12-03 12:00 PST", body)
        self.assertIn("Partial", body)
        self.assertIn("3 of 5", body)
        self.assertIn("$29.50", body)
        self.assertIn("-$9.00", body)
        self.assertIn("$16.50", body)
        self.assertIn("$13.00", body)
        self.assertIn("44.1%", body)
        self.assertNotIn("Whole shop", body)
        self.assertNotIn("<B>", body)
        self.assertNotIn("I-LIME", body)
        self.assertEqual(table(body, "Costed items"), {
            "A & <B>": ["1", "$18.00", "$10.50", "$7.50", "41.7%"],
            "Lime": ["1", "$4.50", "$1.50", "$3.00", "66.6%"],
            "Honey": ["1", "$7.00", "$4.50", "$2.50", "35.7%"]})
        self.assertEqual(list(table(body, "Without a matched cost").values()), [["2", "-$9.00"]])

    def test_earlier_last_cost_update_stops_costing_and_has_its_own_label(self):
        q = replace(costs.QUAL, as_of=NOW - timedelta(hours=3), source="A <ledger>")
        available = feed(costs.book([dict(c, source=q.source) for c in costs.COSTS], q))
        for path, query in (("/", ()), ("/sells", REPORT)):
            body = get(figures.qualified(), path=path, query=query, costs=available).body.decode()
            self.assertIn("Cost source · A &lt;ledger&gt; · last update 2026-12-03 09:00 PST (stale)", body)
            self.assertIn(f"Sales source · {SALES_SOURCE} · last update 2026-12-03 12:00 PST (fresh)", body)
            self.assertIn("2 of 5", body)
            self.assertNotIn("$13.00", body)

    def test_only_complete_periods_support_a_whole_shop_change(self):
        records, refs = [], []
        for window, amount, key in ((figures.WED, 800, "first"), (figures.THU_TO_NOON, 1000, "second")):
            records.append(sale_record(key, key, window.start + timedelta(hours=9), amount, item="I-AVO"))
            refs.extend(sales_source.Reference(name, window, amount if name == "merchandise" else 0)
                        for name in sales_source.MONEY)
            refs.append(sales_source.Reference("units", window, {"each": 1}))
        projection = figures.qualified(records, references=refs)
        whole = get(projection, query=REPORT, costs=feed()).body.decode()
        self.assertIn("Whole shop", whole)
        self.assertIn("65.0%", whole)
        self.assertIn("62.5%", whole)
        self.assertIn("+2.5 percentage points", whole)
        missing = get(projection, query=REPORT, costs=feed(costs.book(costs.COSTS[1:]))).body.decode()
        self.assertIn("No comparison", missing)
        self.assertNotIn("percentage points", missing)

    def test_overview_and_detail_do_not_impute_unmatched_items(self):
        for path, query in (("/", ()), ("/sells", REPORT)):
            sales = Mock(projection=Mock(return_value=figures.qualified()))
            available = feed(costs.book([]))
            body = get(path=path, query=query, sales=sales, costs=available).body.decode()
            self.assertIn("0 of 5", text(body))
            self.assertIn("No matched costs", body)
            self.assertNotIn("$0.00", body)
            self.assertNotIn("0.0%", body)
            sales.projection.assert_called_once_with()
            available.book.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
