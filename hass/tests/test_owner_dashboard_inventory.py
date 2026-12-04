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
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

from hass.clover import cache
from hass.owner_dashboard import inventory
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
            "stale after 20 min": (NOW, None, NOW + timedelta(minutes=21), "stale", True),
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


if __name__ == "__main__":
    unittest.main()
