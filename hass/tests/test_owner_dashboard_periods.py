"""Owner dashboard periods and coverage (AGE-596, Spec Kit hass-owner-dashboard V03; tasks T004/T006).

Contract: every time-based panel uses one of five Pacific periods resolved to half-open UTC ranges with a like-for-like
preceding range, and each metric says how much of that range its source proves. The expected instants below are an
independent table written by hand from the Pacific calendar (PST = UTC-8, PDT = UTC-7; 2026 clocks fall back Sun Nov 1,
2027 clocks spring forward Sun Mar 14, 2028 is a leap year), not computed by the code under test.
Believable bugs caught: an inclusive period end (an event at the boundary counted twice); periods stepped in fixed 24 h
so a clock change moves midnight; a Sunday week start; a prior month or prior year spilling past its own end (March 31
against February, Dec 31 of a leap year); a spring-forward comparison endpoint that does not exist; the repeated
fall-back hour merged into one bucket; All time given a comparison; an unknown period silently shown as Today; a missing
coverage range or an unreachable till reported as a measured zero; a percent change against a zero or negative baseline;
a failed refresh advancing the as-of time; a future stamp treated as fresh; a fully covered value presented or compared
once its freshness is expired (over 24 h for the till) or its stamp cannot be trusted.
"""
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from hass.clover import cache
from hass.owner_dashboard import coverage, periods
from hass.owner_dashboard.periods import Range
from hass.tests.owner_dashboard_fixtures import IDENTITY, NOW, every_status_rows, till_state


def z(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


# (period, now, current [start, end), prior [start, end)), all hand-written.
EXPECTED = {
    "today, ordinary Wednesday noon PST": (
        "today", z(2026, 12, 2, 20), (z(2026, 12, 2, 8), z(2026, 12, 2, 20)), (z(2026, 12, 1, 8), z(2026, 12, 1, 20))),
    "week starts Monday": (
        "week", z(2026, 12, 2, 20), (z(2026, 11, 30, 8), z(2026, 12, 2, 20)), (z(2026, 11, 23, 8), z(2026, 11, 25, 20))),
    "week after fall-back: prior week in PDT, same local clock": (
        "week", z(2026, 11, 3, 20), (z(2026, 11, 2, 8), z(2026, 11, 3, 20)), (z(2026, 10, 26, 7), z(2026, 10, 27, 19))),
    "month: March 31 against February is capped at February's end": (
        "month", z(2027, 3, 31, 19), (z(2027, 3, 1, 8), z(2027, 3, 31, 19)), (z(2027, 2, 1, 8), z(2027, 3, 1, 8))),
    "month: leap February keeps Feb 29 and the 10 am local clock across DST": (
        "month", z(2028, 3, 29, 17), (z(2028, 3, 1, 8), z(2028, 3, 29, 17)), (z(2028, 2, 1, 8), z(2028, 2, 29, 18))),
    "ytd: Dec 31 of a leap year against a 365-day year is capped": (
        "ytd", z(2028, 12, 31, 20), (z(2028, 1, 1, 8), z(2028, 12, 31, 20)), (z(2027, 1, 1, 8), z(2028, 1, 1, 8))),
    "ytd: Feb 29 is day index 59, which is Mar 1 the year before": (
        "ytd", z(2028, 2, 29, 17), (z(2028, 1, 1, 8), z(2028, 2, 29, 17)), (z(2027, 1, 1, 8), z(2027, 3, 1, 17))),
    "today: comparison endpoint 2:30 am skipped by spring-forward resolves to 3:00 am PDT": (
        "today", z(2027, 3, 15, 9, 30), (z(2027, 3, 15, 7), z(2027, 3, 15, 9, 30)), (z(2027, 3, 14, 8), z(2027, 3, 14, 10))),
    "today: ambiguous comparison endpoint 1:30 am takes its first occurrence": (
        "today", z(2026, 11, 2, 9, 30), (z(2026, 11, 2, 8), z(2026, 11, 2, 9, 30)), (z(2026, 11, 1, 7), z(2026, 11, 1, 8, 30))),
    "today: during the repeated hour (second 1:30 am)": (
        "today", z(2026, 11, 1, 9, 30), (z(2026, 11, 1, 7), z(2026, 11, 1, 9, 30)), (z(2026, 10, 31, 7), z(2026, 10, 31, 8, 30))),
    "week at exactly Monday midnight: nothing has elapsed": (
        "week", z(2026, 11, 30, 8), (z(2026, 11, 30, 8), z(2026, 11, 30, 8)), (z(2026, 11, 23, 8), z(2026, 11, 23, 8))),
}


class PeriodBounds(unittest.TestCase):
    def test_every_period_matches_the_hand_written_table(self):
        for name, (key, now, current, prior) in EXPECTED.items():
            with self.subTest(name):
                b = periods.bounds(key, now)
                self.assertEqual((b.current.start, b.current.end), current)
                self.assertEqual((b.prior.start, b.prior.end), prior)
                self.assertNotEqual(b.comparison, "not applicable")

    def test_now_in_any_zone_gives_the_same_bounds(self):
        pacific_noon = datetime(2026, 12, 2, 12, tzinfo=periods.PACIFIC)
        self.assertEqual(periods.bounds("week", pacific_noon), periods.bounds("week", z(2026, 12, 2, 20)))

    def test_all_time_starts_at_proven_coverage_and_has_no_comparison(self):
        earliest = z(2026, 6, 15, 7)
        b = periods.bounds("all", NOW, earliest=earliest)
        self.assertEqual((b.current, b.prior, b.comparison), (Range(earliest, NOW), None, "not applicable"))
        self.assertIsNone(periods.bounds("all", NOW).current)                                  # no coverage: no range
        self.assertIsNone(periods.bounds("all", NOW, earliest=NOW + timedelta(days=1)).current)  # future stamp

    def test_keys_default_to_today_and_anything_else_is_refused_without_echo(self):
        self.assertEqual(periods.parse_key(None), "today")
        self.assertEqual([periods.parse_key(k) for k in periods.KEYS], list(periods.KEYS))
        for bad in ("", "Today", "yesterday", "week ", "<script>", 3, ["today"]):
            with self.subTest(bad=bad):
                with self.assertRaises(periods.InvalidPeriod) as raised:
                    periods.bounds(bad, NOW)
                self.assertEqual(str(raised.exception), "unknown period")

    def test_a_naive_time_is_refused(self):
        with self.assertRaises(ValueError):
            periods.bounds("today", datetime(2026, 12, 2, 12))
        with self.assertRaises(ValueError):
            periods.bounds("all", NOW, earliest=datetime(2026, 1, 1))

    def test_a_repeated_wall_time_follows_the_fold_and_a_skipped_one_lands_after_the_gap(self):
        day = datetime(2026, 11, 1).date()
        clock = datetime(2026, 11, 1, 1, 30).time()
        self.assertEqual(periods.local_instant(day, clock, fold=0), z(2026, 11, 1, 8, 30))
        self.assertEqual(periods.local_instant(day, clock, fold=1), z(2026, 11, 1, 9, 30))
        skipped = datetime(2027, 3, 14, 2, 59).time()
        self.assertEqual(periods.local_instant(datetime(2027, 3, 14).date(), skipped), z(2027, 3, 14, 10))


class Buckets(unittest.TestCase):
    def test_spring_forward_day_has_23_hours_and_no_2_am(self):
        b = periods.bounds("today", z(2027, 3, 15, 6, 59))   # 11:59 pm PDT on Sun Mar 14
        hours = periods.buckets(b.current, b.grain)
        self.assertEqual(len(hours), 23)
        self.assertEqual([h.local.hour for h in hours], [0, 1] + list(range(3, 24)))
        self.assertEqual((hours[0].start, hours[-1].end), (z(2027, 3, 14, 8), z(2027, 3, 15, 6, 59)))

    def test_fall_back_day_has_25_hours_with_the_repeated_hour_told_apart(self):
        b = periods.bounds("today", z(2026, 11, 2, 7, 59))   # 11:59 pm PST on Sun Nov 1
        hours = periods.buckets(b.current, b.grain)
        self.assertEqual(len(hours), 25)
        ones = [h for h in hours if h.local.hour == 1]
        self.assertEqual([h.start for h in ones], [z(2026, 11, 1, 8), z(2026, 11, 1, 9)])
        self.assertEqual([h.local.utcoffset() for h in ones], [timedelta(hours=-7), timedelta(hours=-8)])

    def test_day_and_month_buckets_follow_pacific_midnights(self):
        b = periods.bounds("week", z(2026, 11, 3, 20))
        self.assertEqual([(d.start, d.end) for d in periods.buckets(b.current, b.grain)],
                         [(z(2026, 11, 2, 8), z(2026, 11, 3, 8)), (z(2026, 11, 3, 8), z(2026, 11, 3, 20))])
        self.assertEqual([(d.start, d.end) for d in periods.buckets(b.prior, b.grain)],
                         [(z(2026, 10, 26, 7), z(2026, 10, 27, 7)), (z(2026, 10, 27, 7), z(2026, 10, 27, 19))])
        y = periods.bounds("ytd", z(2028, 3, 29, 17))
        self.assertEqual([(m.start, m.end) for m in periods.buckets(y.current, y.grain)],
                         [(z(2028, 1, 1, 8), z(2028, 2, 1, 8)), (z(2028, 2, 1, 8), z(2028, 3, 1, 8)),
                          (z(2028, 3, 1, 8), z(2028, 3, 29, 17))])
        a = periods.bounds("all", z(2026, 12, 2, 20), earliest=z(2026, 10, 15, 19))
        self.assertEqual([m.start for m in periods.buckets(a.current, a.grain)],
                         [z(2026, 10, 15, 19), z(2026, 11, 1, 7), z(2026, 12, 1, 8)])
        self.assertEqual(periods.buckets(None, "month"), ())

    def test_each_event_lands_in_exactly_one_bucket_and_the_end_is_exclusive(self):
        b = periods.bounds("week", z(2026, 11, 3, 20))
        days = periods.buckets(b.current, b.grain)
        cases = {z(2026, 11, 2, 8): 0, z(2026, 11, 3, 7, 59): 0, z(2026, 11, 3, 8): 1, z(2026, 11, 3, 19, 59): 1,
                 z(2026, 11, 3, 20): None, z(2026, 11, 2, 7, 59): None}
        for moment, index in cases.items():
            with self.subTest(moment=moment):
                self.assertEqual(periods.bucket_index(days, moment), index)
                self.assertEqual(moment in b.current, index is not None)
        # The prior range ends where the current one starts: the boundary event belongs to the current period only.
        m = periods.bounds("month", z(2027, 3, 31, 19))
        self.assertNotIn(z(2027, 3, 1, 8), m.prior)
        self.assertIn(z(2027, 3, 1, 8), m.current)


WEEK = periods.bounds("week", z(2026, 12, 2, 20))   # current [Nov 30 08:00, Dec 2 20:00), prior [Nov 23 08:00, Nov 25 20:00)


class Coverage(unittest.TestCase):
    def test_spans_merge_and_bad_evidence_is_refused(self):
        merged = coverage.spans([(z(2026, 12, 1), z(2026, 12, 2)), (z(2026, 11, 30), z(2026, 12, 1)),
                                 (z(2026, 12, 1, 12), z(2026, 12, 1, 13))])
        self.assertEqual(merged, (Range(z(2026, 11, 30), z(2026, 12, 2)),))
        for bad in ([(z(2026, 12, 2), z(2026, 12, 1))], [(z(2026, 12, 1), z(2026, 12, 1))],
                    [(datetime(2026, 12, 1), z(2026, 12, 2))]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    coverage.spans(bad)

    def test_full_partial_and_missing_coverage_are_told_apart(self):
        full = coverage.assess([(z(2026, 11, 1), z(2026, 12, 3))], WEEK.current)
        self.assertEqual((full.state, full.basis, full.gaps), ("measured", "measured", ()))
        part = coverage.assess([(z(2026, 11, 30, 8), z(2026, 12, 1, 8)), (z(2026, 12, 2, 8), z(2026, 12, 3))],
                               WEEK.current, basis="estimated")
        self.assertEqual((part.state, part.basis), ("partial", "estimated"))   # an estimated basis survives as a label
        self.assertEqual(part.gaps, (Range(z(2026, 12, 1, 8), z(2026, 12, 2, 8)),))
        self.assertEqual(part.spans, (Range(z(2026, 11, 30, 8), z(2026, 12, 1, 8)),
                                      Range(z(2026, 12, 2, 8), z(2026, 12, 2, 20))))
        none = coverage.assess([(z(2026, 1, 1), z(2026, 2, 1))], WEEK.current)
        self.assertEqual((none.state, none.basis, none.gaps), ("unavailable", None, (WEEK.current,)))
        self.assertEqual(coverage.assess([], None).state, "unavailable")                         # All time, no coverage
        self.assertEqual(coverage.assess([(z(2026, 11, 1), z(2026, 12, 3))],
                                         periods.bounds("week", z(2026, 11, 30, 8)).current).state, "unavailable")

    def test_a_missing_range_is_never_a_zero(self):
        zero = Decimal("0.00")
        covered = coverage.assess([(z(2026, 11, 1), z(2026, 12, 3))], WEEK.current)
        missing = coverage.assess([], WEEK.current)
        self.assertEqual(coverage.shown(zero, covered), zero)        # a covered, genuine zero
        self.assertIsNone(coverage.shown(zero, missing))             # never presented without coverage
        self.assertIsNone(coverage.shown(None, covered))             # the source gave nothing: still not zero
        with self.assertRaises(TypeError):
            coverage.shown(0.0, covered)

    def test_comparison_needs_both_ranges_covered_on_one_basis_and_a_positive_baseline(self):
        proven = [(z(2026, 11, 1), z(2026, 12, 3))]
        cur, pri = coverage.assess(proven, WEEK.current), coverage.assess(proven, WEEK.prior)
        ok = coverage.compare(Decimal("150.00"), Decimal("120.00"), cur, pri)
        self.assertEqual((ok.state, ok.change, ok.percent), ("compared", Decimal("30.00"), Decimal("25")))
        self.assertEqual(coverage.compare(5, 0, cur, pri), coverage.Comparison("compared", 5, None))
        self.assertEqual(coverage.compare(5, -2, cur, pri), coverage.Comparison("compared", 7, None))
        gap = coverage.assess([(z(2026, 11, 24), z(2026, 12, 3))], WEEK.prior)   # prior week partly covered
        self.assertEqual(coverage.compare(5, 3, cur, gap), coverage.Comparison("not-covered"))
        self.assertEqual(coverage.compare(5, None, cur, pri), coverage.Comparison("not-covered"))
        est = coverage.assess(proven, WEEK.prior, basis="estimated")
        self.assertEqual(coverage.compare(5, 3, cur, est), coverage.Comparison("basis-differs"))
        alltime = periods.bounds("all", NOW, earliest=z(2026, 1, 1))
        self.assertEqual(coverage.compare(5, None, coverage.assess(proven, alltime.current), None),
                         coverage.Comparison("not-applicable"))


class Freshness(unittest.TestCase):
    def test_till_freshness_and_as_of_come_from_the_last_good_pull(self):
        with till_state((NOW, every_status_rows())) as state:
            snap, ok = cache.read(state, IDENTITY)
            self.assertEqual(snap.fetched_at, NOW)
            ages = {timedelta(minutes=10): "fresh", timedelta(minutes=21): "stale", timedelta(hours=25): "expired",
                    -timedelta(minutes=2): "fresh", -timedelta(hours=1): "unknown"}
            for age, word in ages.items():
                with self.subTest(age=age):
                    self.assertEqual(coverage.inventory_freshness(snap.fetched_at, NOW + age, ok), word)
        with till_state((NOW, every_status_rows()), failure=("unreachable", NOW + timedelta(minutes=15))) as state:
            snap, ok = cache.read(state, IDENTITY)
            self.assertEqual(snap.fetched_at, NOW)    # the failed attempt did not advance as-of
            self.assertEqual(coverage.inventory_freshness(snap.fetched_at, NOW + timedelta(minutes=16), ok), "unreachable")
            self.assertEqual(coverage.inventory_freshness(snap.fetched_at, NOW + timedelta(hours=25), ok), "expired")
        with till_state() as state:
            snap, ok = cache.read(state, IDENTITY)
            self.assertIsNone(snap)
            self.assertEqual(coverage.inventory_freshness(None, NOW, ok), "unknown")

    def test_a_value_is_shown_and_compared_only_while_its_freshness_is_quotable(self):
        # The freshness verdict joined to the presented value (RETURN 1 on #750), across the 24 h boundary: a fully
        # covered till count read 24 h ago still shows (labelled not current); a microsecond later, or with a stamp
        # from the future, it is withheld and not compared, however well covered.
        count, proven, part = Decimal("42"), [(z(2026, 11, 1), z(2026, 12, 3))], [(z(2026, 11, 1), z(2026, 12, 1))]
        prior = coverage.assess(proven, WEEK.prior, freshness="fresh", as_of=NOW)
        ages = {timedelta(minutes=10): count, timedelta(minutes=21): count, timedelta(hours=24): count,
                timedelta(hours=24, microseconds=1): None, timedelta(hours=25): None, -timedelta(minutes=2): count,
                -timedelta(hours=1): None}
        for failure, ok_label in ((None, "stale"), (("unreachable", NOW + timedelta(minutes=1)), "unreachable")):
            with till_state((NOW, every_status_rows()), failure=failure) as state:
                snap, ok = cache.read(state, IDENTITY)
            assert snap is not None
            for age, expected in ages.items():
                with self.subTest(failure=ok_label, age=age):
                    fresh = coverage.inventory_freshness(snap.fetched_at, NOW + age, ok)
                    full = coverage.assess(proven, WEEK.current, freshness=fresh, as_of=snap.fetched_at)
                    partial = coverage.assess(part, WEEK.current, freshness=fresh, as_of=snap.fetched_at)
                    self.assertEqual((full.state, partial.state), ("measured", "partial"))
                    self.assertEqual((coverage.shown(count, full), coverage.shown(count, partial)), (expected, expected))
                    self.assertEqual(coverage.compare(count, Decimal(40), full, prior).state,
                                     "not-covered" if expected is None else "compared")
                    self.assertEqual(coverage.compare(count, Decimal(40), prior, full).state,
                                     "not-covered" if expected is None else "compared")
            self.assertEqual(coverage.inventory_freshness(snap.fetched_at, NOW + timedelta(hours=24), ok), ok_label)
        # A source that keeps no read time at all still shows a covered value; an unqualified ceiling with a read does not.
        self.assertEqual(coverage.shown(count, coverage.assess(proven, WEEK.current)), count)
        unqualified = coverage.freshness(NOW, NOW + timedelta(hours=1), None)
        self.assertIsNone(coverage.shown(count, coverage.assess(proven, WEEK.current, freshness=unqualified, as_of=NOW)))

    def test_other_sources_are_unknown_until_a_ceiling_is_qualified(self):
        hour = timedelta(hours=1)
        self.assertEqual(coverage.freshness(NOW, NOW + hour, None), "unknown")
        self.assertEqual(coverage.freshness(None, NOW, hour), "unknown")
        self.assertEqual(coverage.freshness(NOW, NOW + hour, hour), "fresh")
        self.assertEqual(coverage.freshness(NOW, NOW + 2 * hour, hour), "stale")
        self.assertEqual(coverage.freshness(NOW + hour, NOW, hour), "unknown")
        self.assertEqual(coverage.assess([], WEEK.current, freshness="stale", as_of=NOW).as_of, NOW)
        with self.assertRaises(ValueError):
            coverage.assess([], WEEK.current, freshness="ok")


if __name__ == "__main__":
    unittest.main()
