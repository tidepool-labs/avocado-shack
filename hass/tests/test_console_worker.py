"""AGE-8149: runs the tests of the Worker in front of the owners' console (deploy/console-worker). Needs node, no network.
Run: python3 -B -m unittest hass.tests.test_console_worker

Believable bugs caught: a page of the shop taken over by the route; a second address that leads to the console; a visitor's own claim about who he is
handed on; a form sent twice, or longer than the console takes; two cookies made into one; a page kept in a cache; a secret in a log.
"""
import subprocess
import unittest
from pathlib import Path

TEST = Path(__file__).resolve().parents[2] / "deploy" / "console-worker" / "worker.test.mjs"


class Worker(unittest.TestCase):
    def test_the_worker(self):
        ran = subprocess.run(["node", "--test", "--test-reporter=tap", str(TEST)], capture_output=True, text=True, timeout=120)
        self.assertEqual(ran.returncode, 0, ran.stdout[-3000:] + ran.stderr[-1000:])
        self.assertIn("# pass 6", ran.stdout)   # a file with no test in it would pass too


if __name__ == "__main__":
    unittest.main()
