"""V07: repeated warm month loads must serve qualified Sales figures, not just return quickly."""
import time
import unittest

from hass.owner_dashboard import views
from hass.tests import test_owner_dashboard_sales_figures as figures
from hass.tests import test_owner_dashboard_sales_page as sales_page
from hass.tests.owner_dashboard_fixtures import IDENTITY, SALES_SOURCE, item, till_state


class SalesLoading(unittest.TestCase):
    def assert_warm_load_limit(self, elapsed):
        self.assertEqual(len(elapsed), 20)
        fast = sum(seconds < 2.0 for seconds in elapsed)
        self.assertGreaterEqual(fast, 19, f"Only {fast} of 20 warm Sales loads finished under 2 seconds")

    def assert_month_sales(self, page):
        self.assertEqual(page.status, 200)
        body = page.body.decode()
        self.assertIn('<p class="period-range">This month · 2026-12-01 00:00 PST to 2026-12-03 12:00 PST', body)
        self.assertIn(f"Sales source · {SALES_SOURCE}", body)
        totals = sales_page.table(body, "Sales figures")
        # Dec 2: $27.00 net and 3 orders; Dec 3: $20.50 net and 2 orders.
        self.assertEqual(totals["Net item sales"][0], "$47.50")
        self.assertEqual(totals["Completed orders"][0], "5")

    def test_qualified_month_sales_warm_loads(self):
        projection = figures.qualified()
        query = sales_page.REPORT + (("period", "month"),)
        rows = [item("I-AVO", "Fixture Avocado", unit_name="each"),
                item("I-HONEY", "Fixture Honey", unit_name="each"),
                item("I-LIME", "Fixture Lime", unit_name="lb")]
        elapsed = []
        with till_state((figures.NOW, rows)) as state:
            till = views.TillSource(state, IDENTITY)
            self.assert_month_sales(sales_page.get(projection, query=query, till=till))
            for _ in range(20):
                start = time.perf_counter()
                page = sales_page.get(projection, query=query, till=till)
                elapsed.append(time.perf_counter() - start)
                self.assert_month_sales(page)
        self.assert_warm_load_limit(elapsed)

    def test_warm_load_limit_rejects_a_second_slow_load(self):
        self.assert_warm_load_limit([1.99] * 19 + [2.01])
        with self.assertRaisesRegex(AssertionError, "Only 18 of 20"):
            self.assert_warm_load_limit([1.99] * 18 + [2.01, 2.0])
