"""An unchanged render retry is a failed attempt, not an owner correction."""
import unittest
from datetime import datetime, timedelta, timezone

from scripts.hass import npp_metrics


def receipt(*attempts):
    start = datetime(2026, 12, 23, tzinfo=timezone.utc)
    versions, segments = [], []
    for n, (digest, variant) in enumerate(attempts, 1):
        at = start + timedelta(minutes=n)
        versions.append({
            "n": n, "listing_sha": digest, "image_variant": variant,
            "card_png_sha": "c" * 64 if variant else None,
            "outbox_id": n if variant else None, "delivered_at": at.isoformat() if variant else None,
            "state": "approved" if n == len(attempts) else "superseded",
        })
        segments.append({
            "accepted_at": at.isoformat(), "ended_at": (at + timedelta(seconds=10)).isoformat(),
            "outcome": "card" if variant else "render-failed",
        })
    return {"versions": versions[::-1], "segments": segments[::-1]}


class RetryMetricsTests(unittest.TestCase):
    def test_failed_attempts_do_not_inflate_owner_edits(self):
        a, b = "a" * 64, "b" * 64
        shown, failed = (a, "polished"), (a, None)
        edited, edited_failed = (b, "polished"), (b, None)
        for attempts, edits, first_pass in (
            ((shown,), 0, 1),
            ((failed, shown), 0, 0),
            ((failed, failed, shown), 0, 0),
            ((failed, shown, edited), 1, 0),
            ((shown, edited_failed, edited_failed, edited), 1, 1),
            ((failed, edited), 1, 0),
            ((shown, edited), 1, 1),
            ((shown, shown), 1, 1),  # a prior shown card is not an unshown retry
        ):
            with self.subTest(attempts=attempts):
                row = npp_metrics.compute([receipt(*attempts)])
                self.assertEqual((row["jobs"], row["listings"]), (1, 1))
                self.assertEqual(row["edits_per_listing"], edits)
                self.assertEqual(row["approved_no_edit_share"], int(edits == 0))
                self.assertEqual(row["first_card_pass_rate"], first_pass)
                self.assertEqual((row["time_to_card_p90_s"], row["fallback_picture"]), (10, 0))
                self.assertEqual("approved_no_edit" in row["targets_missed"], edits > 0)

    def test_ambiguous_receipts_keep_the_legacy_edit_count(self):
        for case in ("both digests", "one digest", "outbox marker", "version number", "version gap", "queued card",
                     "no render failure"):
            with self.subTest(case=case):
                digest = "a" * 64
                r = receipt((digest, None), (digest, "polished"))
                after, before = r["versions"]
                if case in ("both digests", "one digest"):
                    del before["listing_sha"]
                    if case == "both digests":
                        del after["listing_sha"]
                elif case == "outbox marker":
                    del before["outbox_id"]
                elif case == "version number":
                    del before["n"]
                elif case == "version gap":
                    after["n"] += 1
                elif case == "no render failure":
                    r["segments"][-1]["outcome"] = "superseded"
                else:
                    before["outbox_id"] = 1
                row = npp_metrics.compute([r])
                self.assertEqual((row["edits_per_listing"], row["approved_no_edit_share"]), (1, 0))

    def test_unchanged_retry_can_reach_the_weekly_target(self):
        a, b = "a" * 64, "b" * 64
        jobs = [receipt((a, "polished")) for _ in range(6)]
        jobs += [receipt((a, "polished"), (b, "polished")) for _ in range(3)]
        retry = receipt((a, None), (a, "raw"))
        retry["segments"].append({"outcome": "question"})
        jobs += [retry, {"versions": [], "segments": []}]
        row = npp_metrics.compute(jobs)
        self.assertEqual((row["jobs"], row["listings"]), (11, 10))
        self.assertEqual((row["edits_per_listing"], row["approved_no_edit_share"]), (0.3, 0.7))
        self.assertEqual((row["first_card_pass_rate"], row["questions_per_listing"]), (0.9, 0.1))
        self.assertEqual(row["fallback_picture"], 1 / 13)
        self.assertNotIn("approved_no_edit", row["targets_missed"])
        self.assertIsNone(row["fallback_wording"])
        self.assertIn("approved_no_edit", npp_metrics.compute(jobs[:-2])["targets_missed"])
