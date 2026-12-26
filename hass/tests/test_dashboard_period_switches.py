"""AGE-9173: warm period changes must take effect and meet V07 on each dashboard page."""
import unittest
from datetime import timedelta
from itertools import cycle, islice
from time import perf_counter
from unittest.mock import Mock
from urllib.parse import parse_qsl, urlsplit

from hass.clover import cache
from hass.owner_dashboard import display, periods, views
from hass.tests import test_owner_dashboard_margin as costs
from hass.tests import test_owner_dashboard_sales_figures as figures
from hass.tests.owner_dashboard_fixtures import item, till_state
from hass.tests.test_owner_dashboard_ui import Tree, get


SWITCHES = 20
LIMIT = 2.0
CASES = (
    ("/", ()),
    ("/inventory", ()),  # The selector changes, but the stock table is a current snapshot, not a period report.
    ("/item", (("key", "I-AVO"),)),
    ("/sells", ()),
    ("/sells", (("view", "sales"),)),
    ("/sells", (("view", "margin"),)),
)


def require_warm_budget(case, durations):
    slow = [round(elapsed, 3) for elapsed in durations if elapsed >= LIMIT]
    if len(durations) != SWITCHES or len(slow) > 1:
        raise AssertionError(f"{case}: need 19 of 20 switches under {LIMIT}s; "
                             f"got {len(durations) - len(slow)}/{len(durations)} on time, slow seconds: {slow}")


class PeriodSwitches(unittest.TestCase):
    def test_each_reporting_page_honors_warm_period_changes_within_its_own_budget(self):
        self.assertEqual({path for path, _ in CASES}, set(views.ROUTES))
        self.assertEqual({dict(extra)["view"] for path, extra in CASES if path == "/sells" and extra},
                         set(views._REPORTS))
        # A new route that does not accept a period must be accounted for explicitly, not silently skipped.
        self.assertEqual({path for path, (_, params) in views.ROUTES.items() if "period" not in params}, set())

        now = figures.NOW
        old = now - timedelta(days=2)
        rows = [item(key, name, "5", unit_name=unit, modified=old) for key, name, unit in (
            ("I-AVO", "Fixture Avocado", "each"), ("I-LIME", "Fixture Lime", "lb"),
            ("I-HONEY", "Fixture Honey", "each"))]
        rows.extend(item(f"FX-W{i:03d}", f"Fixture Warm {i:03d}", str(i % 11), modified=old,
                         categories=(f"Cat {i % 6}",)) for i in range(297))
        # Only yesterday had a stock decrease, so Today and This week cannot show the same drop report.
        before = [dict(rows[0], stock="8"), *rows[1:]]
        with till_state((now - timedelta(hours=25), before), (now - timedelta(hours=24), rows),
                        (now - timedelta(hours=1), rows), (now - timedelta(minutes=1), rows)) as state:
            console_copy = cache.console_path(state)
            console_copy.parent.mkdir(mode=0o700)
            cache.path_for(state).rename(console_copy)
            sources = {"state": state, "sales": Mock(projection=figures.qualified), "costs": Mock(book=costs.book)}
            for path, extra in CASES:
                with self.subTest(path=path, extra=extra):
                    self.check_switches(path, extra, sources, now)

    def check_switches(self, path, extra, sources, now):
        def request(key):
            return get(path, (("period", key),) + extra, sources, now)

        previous = periods.KEYS[-1]
        self.assertEqual(request(previous).status, 200)
        durations = []
        for key in islice(cycle(periods.KEYS), SWITCHES):
            with self.subTest(period=key):
                self.assertNotEqual(previous, key)
                start = perf_counter()
                response = request(key)
                durations.append(perf_counter() - start)
                self.assertEqual((response.status, response.outcome), (200, "shown"))
                self.check_period(response.body, path, extra, key, now)
            previous = key
        require_warm_budget((path, extra), durations)

    def check_period(self, body, path, extra, key, now):
        nodes = Tree(body).nodes
        selectors = [n for n in nodes if n.tag == "nav" and n.attrs.get("aria-label") == "Period"]
        self.assertEqual(len(selectors), 1)
        active = [n for n in selectors[0].walk() if n.tag == "a" and n.attrs.get("aria-current") == "true"]
        self.assertEqual(len(active), 1)
        self.assertCountEqual(parse_qsl(urlsplit(active[0].attrs["href"]).query), [("period", key), *extra])
        ranges = [n.text() for n in nodes if "period-range" in n.classes()]
        self.assertEqual(len(ranges), 1)
        span = periods.bounds(key, now)
        if span.current is None:
            self.assertIn("earliest proven record", ranges[0])
        else:
            self.assertIn(display.intervals((span.current,)), ranges[0])
            self.assertIn(span.comparison, ranges[0])

        # Check report data as well as the selector: stale data can otherwise pass with updated navigation.
        report = dict(extra).get("view")
        if path == "/" or report == "sales":
            if key in ("today", "week"):
                amount = "$20.50" if key == "today" else "$47.50"
                if path == "/":
                    self.assertIn(f"Net item sales · <strong>{amount}</strong>".encode(), body)
                else:
                    self.assertIn(f"Net item sales</th><td>{amount}</td>".encode(), body)
        elif report == "margin" and key in ("today", "week") and span.current is not None:
            start = display.when(span.current.start)
            self.assertTrue(any(n.text().startswith("Sales coverage ·") and start in n.text() for n in nodes
                                if n.tag == "p"), f"margin coverage did not start at {start}")
        elif path == "/sells" and not report and key in ("today", "week"):
            self.assertEqual([n.text() for n in nodes if n.attrs.get("id") == "drops"],
                             [] if key == "today" else ["1 items with drops"])
        elif path == "/item":
            extra_periods = {"ytd": "Went out, year to date", "all": "Went out, all time"}
            labels = [n.text() for n in nodes if n.tag == "dt" and n.text() in extra_periods.values()]
            self.assertEqual(labels, [extra_periods[key]] if key in extra_periods else [])
            # The selected period's own figure: the one decrease was yesterday, so only Today has none.
            label = {"today": "today", "week": "this week", "month": "this month",
                     "ytd": "year to date", "all": "all time"}[key]
            amount = "0" if key == "today" else "3"
            self.assertIn(f"<dt>Went out, {label}</dt><dd>{amount} each <span".encode(), body)

    def test_two_slow_switches_fail_even_if_another_page_is_fast(self):
        require_warm_budget("fast page", [0.1] * 20)
        require_warm_budget("one slow switch", [0.1] * 19 + [LIMIT])
        with self.assertRaisesRegex(AssertionError, "slow page.*18/20"):
            require_warm_budget("slow page", [0.1] * 18 + [LIMIT, LIMIT + 0.1])
