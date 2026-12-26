"""Owner dashboard current inventory (AGE-596, Spec Kit hass-owner-dashboard V02; tasks T007/T008).

Contract: the inventory panel lists every usable till item of the configured till exactly once, from one coherent read
of the private cache, with its count status and the age of the pull it came from; it never writes, syncs or repairs.
The expected statuses below are written by hand from the fixture counts and the data model thresholds (out <= 0, low
above 0 through 5), not computed by the code under test.
Believable bugs caught: a page size or filter that silently drops rows (or shows one twice); hidden or unavailable items
raising alerts or vanishing from the full list; a missing or unreadable (NaN) count shown as zero or as out of stock;
two items with one name merged; a cache written for another till shown as this one; an expired (over 24 h, across a DST
change) or future-stamped pull quoted as current; a failed refresh advancing the as-of time; a pull that lands between
the item read and its record mixed into one view; a cache whose rows disagree with its own record shown as complete;
an empty-key row accepted; unknown counts sorted as zero; a read that creates or changes any file in the state folder.
Extends no cache test: hass/tests cover the cache's own read/refusal; this proves the dashboard's projection of it.
"""
import os
import re
import sqlite3
import time
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from html import unescape
from unittest import mock
from urllib.parse import parse_qsl

from hass.clover import cache
from hass.owner_dashboard import DashboardConfig, inventory, periods, signin, views
from hass.owner_dashboard.access import Session
from hass.tests.owner_dashboard_fixtures import IDENTITY, NOW, OTHER_STORE, every_status_rows, item, till_state

# key -> (count state, on hand), by hand from every_status_rows().
EXPECTED = {
    "FX-NEG": ("out", Decimal("-1")),
    "FX-ZERO": ("out", Decimal("0")),
    "FX-FRAC": ("low", Decimal("2.5")),
    "FX-FIVE": ("low", Decimal("5")),
    "FX-SIX": ("in-stock", Decimal("6")),
    "FX-NONE": ("no-count", None),
    "FX-HIDDEN": ("out", Decimal("0")),
    "FX-OFF": ("low", Decimal("1")),
    "FX-TWIN-A": ("low", Decimal("3")),
    "FX-TWIN-B": ("in-stock", Decimal("8")),
}


def snapshot_files(state):
    """Every file under the state folder with its bytes and modification time."""
    out = {}
    for root, _, names in os.walk(state):
        for name in names:
            path = os.path.join(root, name)
            with open(path, "rb") as f:
                out[path] = (f.read(), os.stat(path).st_mtime_ns)
    return out


def many_rows(n):
    return [item(f"FX-M{i:03d}", f"Fixture Many {i % 7}", str(i % 9)) for i in range(n)]


class CountsAndStatuses(unittest.TestCase):
    def test_each_item_once_with_its_hand_written_status(self):
        with till_state((NOW, every_status_rows())) as state:
            view = inventory.load(state, IDENTITY, NOW + timedelta(minutes=5))
        self.assertEqual((view.state, view.freshness, view.as_of, view.counts_quoted), ("shown", "fresh", NOW, True))
        self.assertEqual({i.key: (i.count_state, i.on_hand) for i in view.items}, EXPECTED)
        self.assertEqual(len(view.items), len(EXPECTED))
        twins = [i for i in view.items if i.name == "Fixture Twin"]
        self.assertEqual(sorted(i.key for i in twins), ["FX-TWIN-A", "FX-TWIN-B"])   # one name, two items

    def test_alerts_out_then_low_for_actionable_items_only(self):
        with till_state((NOW, every_status_rows())) as state:
            view = inventory.load(state, IDENTITY, NOW)
        out, low = inventory.alerts(view)
        self.assertEqual([i.key for i in out], ["FX-NEG", "FX-ZERO"])
        self.assertEqual([i.key for i in low], ["FX-FRAC", "FX-TWIN-A", "FX-FIVE"])
        self.assertEqual([i.key for i in inventory.no_count(view)], ["FX-NONE"])
        listed = {i.key: i.visibility for i in view.items}
        self.assertEqual((listed["FX-HIDDEN"], listed["FX-OFF"]), ("hidden", "unavailable"))   # still in the full list

    def test_unreadable_count_is_neither_zero_nor_out(self):
        rows = [item("FX-NAN", "Fixture NaN", "NaN"), item("FX-INF", "Fixture Inf", "Infinity")]
        with till_state((NOW, rows)) as state:
            view = inventory.load(state, IDENTITY, NOW)
        self.assertEqual({i.key: (i.count_state, i.on_hand) for i in view.items},
                         {"FX-NAN": ("unreadable", None), "FX-INF": ("unreadable", None)})
        self.assertEqual(inventory.alerts(view), ((), ()))
        self.assertEqual(len(inventory.no_count(view)), 2)

    def test_unknown_catalog_fields_stay_unknown(self):
        with till_state((NOW, every_status_rows())) as state:
            items = {i.key: i for i in inventory.load(state, IDENTITY, NOW).items}
        none = items["FX-NONE"]
        self.assertEqual((none.sku, none.barcode, none.price_cents, none.unit, none.categories), (None, None, None, None, ()))
        self.assertEqual((items["FX-FRAC"].unit, items["FX-FIVE"].barcode, items["FX-FIVE"].price_cents),
                         ("lb", "000000000017", 450))
        self.assertEqual(items["FX-SIX"].categories, ("Pantry", "Gifts"))

    def test_empty_till_is_shown_empty_not_unavailable(self):
        with till_state((NOW, [])) as state:
            view = inventory.load(state, IDENTITY, NOW)
        self.assertEqual((view.state, view.items, view.freshness), ("shown", (), "fresh"))


class AgeAndSource(unittest.TestCase):
    def test_age_labels_follow_the_till_reader_and_a_failure_never_advances_as_of(self):
        cases = {   # name: (pull at, failure, now, freshness, counts quoted)
            "stale after 75 min": (NOW, None, NOW + timedelta(minutes=76), "stale", True),
            "failed refresh keeps the older pull": (NOW, ("unreachable", NOW + timedelta(minutes=30)),
                                                    NOW + timedelta(minutes=31), "unreachable", True),
            "over 24 h: not quoted": (NOW, None, NOW + timedelta(hours=24, seconds=1), "expired", False),
            # 13:00 PDT Oct 31 to 12:30 PST Nov 1 is 23.5 h on the wall clock but 24.5 h elapsed.
            "over 24 h across fall-back": (datetime(2026, 10, 31, 20, tzinfo=timezone.utc), None,
                                           datetime(2026, 11, 1, 20, 30, tzinfo=timezone.utc), "expired", False),
            "future stamp: age unknown": (NOW + timedelta(hours=1), None, NOW, "unknown", False),
        }
        for name, (taken, failure, now, fresh, quoted) in cases.items():
            with self.subTest(name), till_state((taken, every_status_rows()), failure=failure) as state:
                view = inventory.load(state, IDENTITY, now)
                self.assertEqual((view.state, view.freshness, view.as_of, view.counts_quoted), ("shown", fresh, taken, quoted))
                self.assertEqual(len(view.items), len(EXPECTED))
                if not quoted:   # every status withheld, a missing count included; no alert or no-count group
                    self.assertEqual({i.count_state for i in view.items}, {"not-quoted"})
                    self.assertEqual({i.on_hand for i in view.items}, {None})
                    self.assertEqual(inventory.alerts(view), ((), ()))
                    self.assertEqual(inventory.no_count(view), ())

    def test_fresh_recovery_shows_the_new_pull(self):
        later = NOW + timedelta(hours=2)
        rows = every_status_rows()[:3]
        with till_state((NOW, every_status_rows()), (later, rows)) as state:
            view = inventory.load(state, IDENTITY, later + timedelta(minutes=1))
        self.assertEqual((view.freshness, view.as_of, len(view.items)), ("fresh", later, 3))

    def test_no_cache_wrong_till_and_never_read_show_nothing(self):
        with till_state() as state:
            self.assertEqual(inventory.load(state, IDENTITY, NOW), inventory._unavailable("no-cache"))
        with till_state((NOW, every_status_rows()), identity=OTHER_STORE) as state:
            view = inventory.load(state, IDENTITY, NOW)
            self.assertEqual((view.state, view.reason, view.items, view.as_of), ("unavailable", "wrong-till", (), None))
        with till_state(failure=("unreachable", NOW)) as state:
            view = inventory.load(state, IDENTITY, NOW)
            self.assertEqual((view.state, view.reason, view.freshness), ("unavailable", "never-read", "unreachable"))

    def test_rows_disagreeing_with_their_pull_record_are_refused(self):
        with till_state((NOW, every_status_rows())) as state:
            with sqlite3.connect(cache.path_for(state)) as db:   # the test's own temporary copy, never a real cache
                db.execute("DELETE FROM items WHERE id = 'FX-SIX'")
            view = inventory.load(state, IDENTITY, NOW)
        self.assertEqual((view.state, view.reason, view.items), ("unavailable", "incomplete", ()))

    def test_empty_key_is_refused(self):
        with till_state((NOW, every_status_rows() + [item("", "Fixture No Key", "4")])) as state:
            view = inventory.load(state, IDENTITY, NOW)
        self.assertEqual((view.state, view.reason, view.items), ("unavailable", "bad-key", ()))

    def test_a_pull_landing_mid_read_is_read_again_not_mixed(self):
        later = NOW + timedelta(minutes=15)
        real_facts = cache.facts
        with till_state((NOW, every_status_rows())) as state:
            calls = []

            def facts_after_a_sync(st, ident):
                if not calls:   # the sync lands between the item read and the record read, once
                    cache.write_items(st, every_status_rows()[:2], later, IDENTITY)
                calls.append(1)
                return real_facts(st, ident)

            with mock.patch.object(inventory.cache, "facts", facts_after_a_sync):
                view = inventory.load(state, IDENTITY, later)
        self.assertEqual((view.state, view.as_of, len(view.items), len(calls)), ("shown", later, 2, 2))

    def test_a_cache_changing_on_every_read_is_refused(self):
        with till_state((NOW, every_status_rows())) as state:
            moved = {"asOf": "2000-01-01T00:00:00+00:00", "itemCount": len(EXPECTED)}
            with mock.patch.object(inventory.cache, "facts", return_value=moved):
                view = inventory.load(state, IDENTITY, NOW)
        self.assertEqual((view.state, view.reason, view.items), ("unavailable", "changing", ()))

    def test_reading_writes_nothing(self):
        with till_state((NOW, every_status_rows()), failure=("unreachable", NOW + timedelta(minutes=1))) as state:
            before = snapshot_files(state)
            with mock.patch.object(cache, "write_items", side_effect=AssertionError("write")), \
                    mock.patch.object(cache, "record_failure", side_effect=AssertionError("write")):
                for now in (NOW, NOW + timedelta(days=2)):
                    inventory.load(state, IDENTITY, now)
                inventory.load(state, OTHER_STORE, NOW)
            self.assertEqual(snapshot_files(state), before)


class FindingAndPaging(unittest.TestCase):
    def setUp(self):
        with till_state((NOW, every_status_rows() + many_rows(117))) as state:
            self.view = inventory.load(state, IDENTITY, NOW)

    def walk(self, items, size):
        first = inventory.page(items, 1, size)
        rows = list(first.rows)
        for n in range(2, first.pages + 1):
            rows.extend(inventory.page(items, n, size).rows)
        return rows

    def test_every_row_reachable_once_at_any_page_size_and_order(self):
        keys = sorted(i.key for i in self.view.items)
        self.assertEqual(len(keys), 127)
        for by in inventory.SORTS:
            for descending in (False, True):
                ordered = inventory.sort_items(self.view.items, by, descending)
                for size in (1, 3, 50, 127, 500):
                    with self.subTest(by=by, descending=descending, size=size):
                        self.assertEqual(sorted(i.key for i in self.walk(ordered, size)), keys)
        self.assertEqual(inventory.page(self.view.items).pages, 3)   # 50 + 50 + 27 at the default size

    def test_filtered_pages_keep_every_match(self):
        low = inventory.select(self.view.items, stock="low")
        expected = {k for k, (s, _) in EXPECTED.items() if s == "low"} | {
            f"FX-M{i:03d}" for i in range(117) if 0 < i % 9 <= 5}
        self.assertEqual({i.key for i in self.walk(low, 4)}, expected)

    def test_a_page_past_the_end_is_refused(self):
        for number in (0, 4, -1, True, "2"):
            with self.subTest(number=number), self.assertRaises(ValueError):
                inventory.page(self.view.items, number)
        self.assertEqual(inventory.page((), 1).rows, ())

    def test_count_sort_puts_unknowns_last_both_ways(self):
        for descending in (False, True):
            ordered = inventory.sort_items(self.view.items, "count", descending)
            self.assertEqual(ordered[-1].key, "FX-NONE")
            counts = [i.on_hand for i in ordered[:-1]]
            self.assertEqual(counts, sorted(counts, reverse=descending))

    def test_search_by_name_sku_barcode_and_filters(self):
        find = lambda **c: sorted(i.key for i in inventory.select(self.view.items, **c))   # noqa: E731
        self.assertEqual(find(text="fx-02"), ["FX-ZERO"])
        self.assertEqual(find(text="17"), ["FX-FIVE"])
        self.assertEqual(find(text="  FIXTURE   twin"), ["FX-TWIN-A", "FX-TWIN-B"])
        self.assertEqual(find(category="pantry"), ["FX-NEG", "FX-SIX", "FX-ZERO"])
        self.assertEqual(find(visibility="hidden"), ["FX-HIDDEN"])
        self.assertEqual(find(stock="no-count"), ["FX-NONE"])
        self.assertEqual(find(text=""), [])
        with self.assertRaises(ValueError):
            inventory.sort_items(self.view.items, "price")


# T009: the inventory journey through the served pages (views.handle), behind a stand-in owner sign-in.
OWNER = "inventory-owner-canary"
ON = DashboardConfig(enabled=True, owners=frozenset({OWNER}))
LATER = NOW + timedelta(minutes=5)
ROW = re.compile(r'<tr><th scope="row">(.*?)</th>(.*?)</tr>')
CELL = re.compile(r"<td[^>]*>(.*?)</td>")
TAG = re.compile(r"<[^>]+>")


class SignIn:
    def verify(self, request):
        return Session(OWNER, NOW + timedelta(days=2))


def get(state, path="/", query=(), now=LATER, identity=IDENTITY):
    return views.handle(views.Request("GET", path, tuple(query)), now=now, config=ON, sign_in=SignIn(),
                        sources={"till": views.TillSource(state, identity)})


def text(fragment):
    return unescape(TAG.sub("", fragment))


def listed(body):
    """(name, [cell text...]) for each table row of an inventory page."""
    return [(text(name), [text(c) for c in CELL.findall(cells)]) for name, cells in ROW.findall(body.decode())]


def walk(state, query=(), now=LATER):
    """Every row of every page, reached only by following each page's own "Next page" link."""
    rows, seen = [], 0
    while True:
        page = get(state, "/inventory", query, now)
        assert page.status == 200, page.status
        rows += listed(page.body)
        seen += 1
        nxt = re.search(r'<a href="\?([^"]*)" rel="next">', page.body.decode())
        if nxt is None:
            return rows, seen
        query = parse_qsl(unescape(nxt.group(1)))


def section(body, start, end):
    page = body.decode()
    return page[page.index(start):page.index(end, page.index(start))]


class SellsAndItemPages(unittest.TestCase):
    """AGE-7674: what left the counts, worked out by hand from four reads half an hour apart, and one item in full."""
    OLD = NOW - timedelta(days=30)
    COUNTS = {"FX-JAM": ("10", "8", "9", "5"),            # 2 out, 1 in, 4 out -> 6 went out
              "FX-HAM": ("-1", "-1.5", "-1.5", "-3.25"),   # 0.5 + 1.75 -> 2.25 lb
              "FX-TEA": ("3", "3", "4", "4"),              # only a delivery -> nothing went out
              "FX-NEW": ("9", "7", "6", "1"),              # edited at the last read -> not counted
              "FX-NIL": (None,) * 4}

    def pulls(self):
        about = {"FX-JAM": {"sku": "J-1", "code": "000000000017", "price_cents": 1250, "categories": ("Pantry",)},
                 "FX-HAM": {"price_cents": 1999, "price_type": "PER_UNIT", "unit_name": "lb"}, "FX-NEW": {"modified": NOW}}
        names = {"FX-JAM": "Jam & <b>co</b>", "FX-HAM": "Ham", "FX-TEA": "Tea", "FX-NEW": "New cheese", "FX-NIL": "Gift card"}
        return [(NOW - timedelta(minutes=30 * (3 - n)), [item(k, names[k], c[n], **{"modified": self.OLD, **about.get(k, {})}) for k, c in self.COUNTS.items()])
                for n in range(4)]

    def test_what_went_out_most_first_and_nothing_just_missing(self):
        with till_state(*self.pulls()) as state:
            for key, over in (("today", "1h 30m of 12h 5m (partial)"), ("all", "1h 30m of 1h 35m (partial)")):
                with self.subTest(period=key):
                    body = get(state, "/sells", (("period", key),)).body.decode()
                    rows = [[text(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", r)] for r in re.findall(r"<tr><td.*?</tr>", body)]
                    self.assertEqual(rows, [["1", "Jam & <b>co</b>", "6", over], ["2", "Ham", "2.25 lb", over]])
                    self.assertIn(f"<summary>No drop seen: 1</summary><ul><li>Tea: counted over {over}</li></ul>", body)
                    self.assertIn("<summary>Not counted: 2</summary><ul><li>Gift card: the till keeps no count</li>"
                                  "<li>New cheese: earlier item details could not be verified</li></ul>", body)
                    self.assertIn("Counted from 2026-12-02 10:30 PST to 2026-12-02 12:00 PST.", body)
                    self.assertIn("2026-12-02 12:00 PST to 2026-12-02 12:05 PST", body)
                    self.assertIn("<strong>2.25 lb</strong>", body)
                    self.assertNotIn("<strong>8.25", body)
                    self.assertIn("includes stock edits; not sales", body)
                    self.assertNotIn("<b>", body)
            self.assertIs(get(state, "/sells", (("sort", "count"),)), views.BAD_REQUEST)

    def test_no_usable_reading_or_a_short_one_is_never_nothing(self):
        """Not seen is not zero: one read alone, reads too far apart, and a zero that stands on a small part of the day."""
        first, *_, last = self.pulls()
        for pulls in ([last], [(NOW - timedelta(hours=9), first[1]), last]):
            with self.subTest(pulls=len(pulls)), till_state(*pulls) as state:
                body = get(state, "/sells").body.decode()
                self.assertIn("Nothing could be counted in this period, so this page can't say what went out.", body)
                self.assertNotIn("No drop seen", body)
                self.assertIn("<li>Tea: no two readings close enough together</li>", body)
        tea = [item("FX-TEA", "Tea", "3", modified=self.OLD)]
        with till_state((NOW - timedelta(minutes=20), tea), (NOW, tea)) as state:
            body = get(state, "/sells").body.decode()
        self.assertIn("No count went down in the hours that could be counted.", body)
        self.assertIn("<li>Tea: counted over 20m of 12h 5m (partial)</li>", body)

    def test_no_reads_or_old_counts_say_so(self):
        with till_state(*self.pulls()) as state:
            self.assertIn("Not available: till counts not quoted.", get(state, "/sells", now=NOW + timedelta(hours=25)).body.decode())
        with till_state() as state:
            self.assertNotIn("<table", get(state, "/sells").body.decode())
            self.assertIs(get(state, "/item", (("key", "FX-JAM"),)), views.BAD_REQUEST)

    def test_item_name_stays_inside_the_private_page_and_out_of_tab_history(self):
        with till_state(*self.pulls()) as state:
            page = get(state, "/item", (("key", "FX-JAM"),)).body.decode()
        head, body = page.split("<main>")
        self.assertIn("<title>Item details</title>", head)
        self.assertNotIn("Jam", head)
        self.assertIn("<h1>Jam &amp; &lt;b&gt;co&lt;/b&gt;</h1>", body)

    def test_one_item_in_full(self):
        with till_state(*self.pulls()) as state:
            facts = lambda key: dict((text(a), text(b)) for a, b in re.findall(  # noqa: E731
                r"<dt>(.*?)</dt><dd>(.*?)</dd>", get(state, "/item", (("key", key), ("period", "week"))).body.decode()))
            self.assertEqual(facts("FX-JAM"), {
                "Price": "$12.50", "Count": "5 Low", "On the till": "Shown", "SKU": "J-1", "Barcode": "000000000017", "Category": "Pantry",
                "Last edited on the till": "2026-11-02 12:00 PST", "Went out, today": "6 counted over 1h 30m of 12h 5m (partial)",
                "Went out, this week": "6 counted over 1h 30m of 60h 5m (partial)", "Went out, this month": "6 counted over 1h 30m of 36h 5m (partial)"})
            ham, new = facts("FX-HAM"), facts("FX-NEW")
            self.assertEqual((ham["Price"], ham["Count"], ham["SKU"], ham["Went out, today"]),
                             ("$19.99 / lb", "-3.25 lb Out", "none", "2.25 lb counted over 1h 30m of 12h 5m (partial)"))
            self.assertEqual(new["Went out, today"], "not counted")
            self.assertIn("A count below zero is not the shelf count", get(state, "/item", (("key", "FX-HAM"),)).body.decode())
            self.assertNotIn("below zero", get(state, "/item", (("key", "FX-JAM"),)).body.decode())
            self.assertIn("Below zero: 1. ", get(state).body.decode())
            for query in ((), (("key", ""),), (("key", "NOPE"),), (("key", "Ham"),), (("key", "FX-JAM"), ("key", "FX-HAM")), (("key", "x" * 81),)):
                with self.subTest(query=query):
                    self.assertIs(get(state, "/item", query), views.BAD_REQUEST)

    def test_shared_intervals_and_item_periods_exclude_missing_counts(self):
        # A drops by six, but only the last drop of four overlaps B's counted interval.
        pulls = [(NOW - timedelta(hours=3 - n),
                  [item("A", "First", a, unit_name="each", modified=self.OLD),
                   item("B", "Second", b, unit_name="each", modified=self.OLD)])
                 for n, (a, b) in enumerate((("10", "3"), ("8", None), ("9", "2"), ("5", "1")))]
        with till_state(*pulls) as state:
            stock = get(state, "/sells").body.decode()
            one = get(state, "/item", (("key", "B"), ("period", "all"))).body.decode()
        self.assertIn("<strong>5 each</strong> · Counted from 2026-12-02 11:00 PST to 2026-12-02 12:00 PST", stock)
        self.assertIn("<strong>Second</strong> · 1 pair. Counted from 2026-12-02 11:00 PST", stock)
        self.assertIn("<strong>All time</strong> · Counted from 2026-12-02 11:00 PST", one)
        self.assertIn("Gaps from 2026-12-02 09:00 PST to 2026-12-02 11:00 PST", one)

    def test_every_link_on_the_pages_leads_to_a_page(self):
        with till_state(*self.pulls()) as state:
            for path in ("/sells", "/inventory", "/item"):
                query = (("key", "FX-JAM"),) if path == "/item" else ()
                for href in re.findall(r'href="([^"]*)"', get(state, path, query).body.decode()):
                    target, _, asked = unescape(href).partition("?")
                    if signin.PAGES.get("/" + target, (None,))[0]:   # opened over the socket in test_console_server
                        continue
                    with self.subTest(page=path, href=href):
                        self.assertEqual(get(state, {"": path, "./": "/"}.get(target, "/" + target), parse_qsl(asked)).status, 200)


class InventoryPages(unittest.TestCase):
    """V02 through the pages: each usable item exactly once on some page, statuses in words, unknown never zero, the
    snapshot unchanged by the period selector, and counts withheld once expired. Believable bugs caught: a pager link
    that skips or repeats a page; a filter lost between pages; a missing count rendered as 0; hidden items alerting;
    the period selector changing the snapshot; expired counts still shown on the card or the list; a search echoed
    unescaped; another till's rows rendered; a malformed page or filter value served instead of refused."""

    def test_only_fixed_prices_look_fixed_in_the_list_and_item_details(self):
        """A missing unit or leftover cents on a variable-price row must not imply a price per item."""
        cases = [
            ("FIXED", 0, "", "$0.00"),
            ("FIXED", None, "", "not set"),
            ("PER_UNIT", 890, "lb", "$8.90 / lb"),
            ("PER_UNIT", 890, "", "$8.90 / unknown unit"),
            ("PER_UNIT", 890, "  ", "$8.90 / unknown unit"),
            ("PER_UNIT", 890, "\u200b", "$8.90 / unknown unit"),
            ("PER_UNIT", 890, "<bag>", "$8.90 / <bag>"),
            ("VARIABLE", None, "", "variable"),
            ("VARIABLE", 390, "", "variable"),
            ("", 390, "", "price type unknown"),
        ]
        rows = [item(f"FX-{i}", f"Price {i}", price_type=kind, price_cents=cents, unit_name=unit)
                for i, (kind, cents, unit, _) in enumerate(cases)]
        with till_state((NOW, rows)) as state:
            prices = dict(listed(get(state, "/inventory").body))
            for i, (_, _, _, expected) in enumerate(cases):
                with self.subTest(row=i):
                    page = get(state, "/item", (("key", f"FX-{i}"),)).body.decode()
                    facts = dict(re.findall(r"<dt>(.*?)</dt><dd>(.*?)</dd>", page))
                    self.assertEqual((prices[f"Price {i}"][-1], text(facts["Price"])), (expected, expected))

    def test_every_item_once_across_the_pages_in_any_order_or_filter(self):
        extra = [item(f"FX-P{i:03d}", f"Fixture Page {i:03d}", str(i % 9)) for i in range(127)]
        with till_state((NOW, every_status_rows() + extra)) as state:
            everything = Counter(r["name"] for r in every_status_rows() + extra)
            for query in ((), (("sort", "count"), ("order", "desc")), (("sort", "category"),), (("period", "all"),)):
                with self.subTest(query=query):
                    rows, pages = walk(state, query)
                    self.assertEqual((Counter(name for name, _ in rows), pages), (everything, 3))
            low, _ = walk(state, (("stock", "low"),))
            expected = Counter(["Fixture Fraction", "Fixture Five", "Fixture Unavailable", "Fixture Twin"]) + \
                Counter(f"Fixture Page {i:03d}" for i in range(127) if 0 < i % 9 <= 5)
            self.assertEqual(Counter(name for name, _ in low), expected)
            self.assertIs(get(state, "/inventory", (("page", "4"),)), views.BAD_REQUEST)   # past the end

    def test_each_status_in_words_and_a_missing_count_never_zero(self):
        with till_state((NOW, every_status_rows())) as state:
            rows = listed(get(state, "/inventory").body)
        # name -> [(count cell, status cell, on the till)], by hand from every_status_rows()
        cells = {}
        for name, row in rows:
            cells.setdefault(name, []).append((row[3], row[4], row[5]))
        self.assertEqual(cells["Fixture Negative"], [("-1", "Out", "Shown")])
        self.assertEqual(cells["Fixture Zero"], [("0", "Out", "Shown")])
        self.assertEqual(cells["Fixture Fraction"], [("2.5 lb", "Low", "Shown")])
        self.assertEqual(cells["Fixture Uncounted"], [("no count", "No count", "Shown")])
        self.assertEqual(cells["Fixture Hidden"], [("0", "Out", "Hidden")])
        self.assertEqual(cells["Fixture Unavailable"], [("1", "Low", "Unavailable")])
        self.assertEqual(sorted(cells["Fixture Twin"]), [("3", "Low", "Shown"), ("8", "In stock", "Shown")])
        self.assertEqual(len(rows), 10)

    def test_overview_alerts_out_then_low_for_actionable_items_and_no_count_apart(self):
        with till_state((NOW, every_status_rows())) as state:
            body = get(state).body
        card = section(body, 'id="inventory-heading"', "</section>")
        tally = re.findall(r"<li>([A-Za-z ]+)<strong>(\d+)</strong></li>", card)
        self.assertEqual(tally, [("Items listed", "10"), ("Out", "2"), ("Low", "3"), ("No count", "1")])
        names = lambda start, end: [n.strip() for n in re.findall(r"<li>([^:<]+)", section(body, start, end))]  # noqa: E731
        self.assertEqual(names("<h3>Out of stock", "<h3>Low"), ["Fixture Negative", "Fixture Zero"])
        self.assertEqual(names("<h3>Low", "<h3>No count"), ["Fixture Fraction", "Fixture Twin", "Fixture Five"])
        self.assertEqual(names("<h3>No count", "</ul>"), ["Fixture Uncounted"])
        self.assertNotIn("Fixture Hidden", card)
        self.assertNotIn("Fixture Unavailable", card)
        self.assertIn('href="inventory?period=today&amp;stock=out&amp;visibility=visible"', card)

    def test_the_snapshot_does_not_change_with_the_period(self):
        with till_state((NOW, every_status_rows())) as state:
            cards = {section(get(state, query=(("period", k),)).body, 'id="inventory-heading"', "<p><a href=")
                     for k in periods.KEYS}
            tables = {text(section(get(state, "/inventory", (("period", k),)).body, "<table", "</table>")) for k in periods.KEYS}
        self.assertEqual((len(cards), len(tables)), (1, 1))

    def test_expired_counts_are_withheld_on_the_card_and_the_list(self):
        later = NOW + timedelta(hours=25)
        with till_state((NOW, every_status_rows())) as state:
            card = section(get(state, now=later).body, 'id="inventory-heading"', "</section>")
            rows = listed(get(state, "/inventory", now=later).body)
        self.assertIn("Till snapshot (too old to quote)", card)
        self.assertIn("withheld", card)
        self.assertNotIn("<h3>", card)
        self.assertEqual(len(rows), 10)
        for name, row in rows:      # a missing count is withheld too: an old "no count" is not stated as current
            with self.subTest(name=name):
                self.assertEqual((row[3], row[4]), ("withheld", "Count withheld"))
        with till_state((NOW + timedelta(hours=1), every_status_rows())) as state:     # future stamp: age unknown
            card = section(get(state, now=NOW).body, 'id="inventory-heading"', "</section>")
            rows = listed(get(state, "/inventory", now=NOW).body)
        self.assertIn("Till snapshot (age unknown)", card)
        self.assertNotIn("<h3>", card)
        self.assertEqual({(row[3], row[4]) for _, row in rows}, {("withheld", "Count withheld")})

    def test_search_finds_a_known_item_and_shows_the_query_back_escaped(self):
        with till_state((NOW, every_status_rows())) as state:
            find = lambda q: [n for n, _ in listed(get(state, "/inventory", (("q", q),)).body)]  # noqa: E731
            self.assertEqual(find("fx-02"), ["Fixture Zero"])
            self.assertEqual(find("000000000017"), ["Fixture Five"])
            self.assertEqual(find("fixture twin"), ["Fixture Twin", "Fixture Twin"])
            odd = get(state, "/inventory", (("q", '<b>"x'),)).body
            self.assertIn(b'value="&lt;b&gt;&quot;x"', odd)
            self.assertNotIn(b'<b>"x', odd)
            self.assertIn(b"No items match.", odd)
            blank = get(state, "/inventory", (("q", ""), ("category", ""), ("stock", ""), ("visibility", ""),
                                              ("sort", ""), ("order", ""), ("period", "week")))
            self.assertEqual(len(listed(blank.body)), 10)                  # an empty form field is no filter

    def test_another_till_or_no_cache_lists_nothing(self):
        with till_state((NOW, every_status_rows()), identity=OTHER_STORE) as state:
            for path in ("/", "/inventory"):
                body = get(state, path).body
                self.assertIn(b"belongs to a different till", body)
                self.assertNotIn(b"Fixture", body)
        with till_state() as state:
            self.assertIn(b"Till snapshot: none read yet.", get(state, "/inventory").body)

    def test_bad_filter_sort_or_page_values_are_refused(self):
        bad = (("stock", "zero"), ("visibility", "public"), ("sort", "price"), ("order", "up"), ("page", "0"),
               ("page", "01"), ("page", "-1"), ("page", "\uff12"), ("page", "999999"), ("q", "x" * 81),
               ("q", "a\x00b"), ("category", "a\nb"))
        with till_state((NOW, every_status_rows())) as state:
            for pair in bad:
                with self.subTest(pair=pair):
                    self.assertEqual(get(state, "/inventory", (pair,)).outcome, "bad-request")
            self.assertEqual(get(state, "/inventory", (("q", "a"), ("q", "b"))).outcome, "bad-request")

    def test_twenty_warm_loads_each_within_two_seconds(self):
        # V07 for the inventory journey: at least 19 of 20 warm loads of each page within 2 s, on a 300-item till.
        rows = [item(f"FX-W{i:03d}", f"Fixture Warm {i:03d}", str(i % 11), categories=(f"Cat {i % 6}",))
                for i in range(300)]
        with till_state((NOW, rows)) as state:
            for path, query in (("/", (("period", "month"),)), ("/inventory", (("q", "warm 1"), ("sort", "count")))):
                get(state, path, query)
                times = []
                for _ in range(20):
                    start = time.perf_counter()
                    self.assertEqual(get(state, path, query).status, 200)
                    times.append(time.perf_counter() - start)
                with self.subTest(path=path):
                    self.assertGreaterEqual(sum(t < 2.0 for t in times), 19)


if __name__ == "__main__":
    unittest.main()
