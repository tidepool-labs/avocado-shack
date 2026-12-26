"""An imported cadence receipt must not promote partial or unbound evidence."""
import contextlib
import io
import unittest

from scripts.hass import f38_eligibility


class EligibilityTests(unittest.TestCase):
    def test_project_cadence_and_independent_host_binding(self):
        for cadence, host_bind, expected in (
            ("36 175 4.86 MAC-OWNER", "Y", "HOST=YES MAC=YES BOTH=YES"),
            ("36 175 4.86 MAC-OWNER", "N", "HOST=NO MAC=YES BOTH=NO"),
            ("36 36 1.0 MAC-NOT-OWNER", "Y", "HOST=YES MAC=NO BOTH=NO"),
            ("0 0 inf INCONCLUSIVE", "Y", "HOST=YES MAC=INCONCLUSIVE BOTH=UNVERIFIED"),
            ("36 0 0.0 MAC-NOT-OWNER", "Y", "HOST=YES MAC=INCONCLUSIVE BOTH=UNVERIFIED"),
            ("36 36 1.0 MAC-OWNER", "Y", "HOST=YES MAC=INCONCLUSIVE BOTH=UNVERIFIED"),
        ):
            with self.subTest(cadence=cadence, host_bind=host_bind):
                before, after, ratio, verdict = cadence.split()
                line = f"F72 CADENCE before={before} after={after} ratio={ratio} verdict={verdict} [detail]"
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(f38_eligibility.main(["--cadence", line, "--host-bind", host_bind]), 0)
                self.assertEqual(out.getvalue(), f"G-own-chat {expected}\n")

    def test_missing_and_malformed_receipts_do_not_claim_eligibility(self):
        for args, expected in (
            ([], "HOST=UNKNOWN MAC=NOT_CHECKED BOTH=UNVERIFIED"),
            (["--cadence", "not a counts-only receipt", "--host-bind", "Y"],
             "HOST=YES MAC=INCONCLUSIVE BOTH=UNVERIFIED"),
        ):
            with self.subTest(args=args), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(f38_eligibility.main(args), 0)
                self.assertEqual(out.getvalue(), f"G-own-chat {expected}\n")
