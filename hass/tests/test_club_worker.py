"""AGE-10269: runs the tests of the club service (deploy/club-worker). Needs node, no network.
Run: python3 -B -m unittest hass.tests.test_club_worker

Believable bugs caught: somebody on a list who never agreed; the last place given twice; "done" when nothing was saved or sent; a stranger who
learns who is on a list; an address that goes out to Hass; a guest deleted because his hike was moved; forms that open before Graham's test.
"""
import json
import re
import subprocess
import unittest
from pathlib import Path

TEST = Path(__file__).resolve().parents[2] / "deploy" / "club-worker" / "worker.test.mjs"


class ClubWorker(unittest.TestCase):
    def test_the_worker(self):
        ran = subprocess.run(["node", "--test", "--test-reporter=tap", str(TEST)], capture_output=True, text=True, timeout=120)
        self.assertEqual(ran.returncode, 0, ran.stdout[-3000:] + ran.stderr[-1000:])
        self.assertRegex(ran.stdout, r"(?m)^# pass [1-9][0-9]+$")   # a file with no tests would pass too

    def test_the_settings_open_one_name_and_hold_no_secret(self):
        text = TEST.with_name("wrangler.jsonc").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r'"pattern": "([^"]+)"', text), ["club.avoshack.com"])
        self.assertEqual(json.loads(re.search(r'"SHOPS": (\[.*?\])', text)[1]), ["https://www.avoshack.com", "https://theavocadoman.com"])
        self.assertIsNone(re.search(r'"(RESEND_KEY|HASS_KEY)"', text))
        self.assertNotRegex(text, r'"OPEN"\s*:')   # a redeploy cannot override Graham's D1 switch


if __name__ == "__main__":
    unittest.main()
