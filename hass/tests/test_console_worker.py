"""AGE-8149: runs the tests of the Worker in front of the owners' console (deploy/console-worker). Needs node, no network.
Run: python3 -B -m unittest hass.tests.test_console_worker

Believable bugs caught: a page of the shop taken over by the route; a second address that leads to the console; a visitor's own claim about who he is
handed on; a form sent twice, or longer than the console takes; two cookies made into one; a page kept in a cache; a secret in a log.
"""
import json
import re
import subprocess
import unittest
from pathlib import Path

from hass import console_server
from hass.owner_dashboard import signin, views

TEST = Path(__file__).resolve().parents[2] / "deploy" / "console-worker" / "worker.test.mjs"


class Worker(unittest.TestCase):
    def test_the_worker(self):
        ran = subprocess.run(["node", "--test", "--test-reporter=tap", str(TEST)], capture_output=True, text=True, timeout=120)
        self.assertEqual(ran.returncode, 0, ran.stdout[-3000:] + ran.stderr[-1000:])
        self.assertIn("# pass 9", ran.stdout)   # a file with no test in it would pass too

    def test_it_knows_every_page_of_the_console_and_no_other(self):
        """A new page has to be named in the Worker too. Else it works here and is a 404 on the website."""
        source = TEST.with_name("worker.mjs").read_text(encoding="utf-8")
        named = {name: json.loads(found) for name, found in re.findall(r"^const (NUMBERS|SEND|GO) = (\[.*?\]);", source, re.M)}
        look = json.loads(re.search(r"^const LOOK = (\[.*?\]);", source, re.M)[1].replace("...NUMBERS, ", ""))
        self.assertEqual(sorted(named["NUMBERS"]), sorted(views.ROUTES))
        self.assertEqual(sorted(look), sorted(["", *(path for path, (page, _, _) in signin.PAGES.items() if page)]))
        self.assertEqual(sorted(named["SEND"]), sorted(path for path, (_, post, _) in signin.PAGES.items() if post))
        code = Path(signin.__file__).read_text(encoding="utf-8")
        calls = re.findall(r"(?<!def )\b(?:_go\(|_signed_in\(visit, got, )([^,)]+)", code)
        self.assertEqual(calls.count("where"), 1)   # _signed_in hands on what it was given; every other one is written out
        self.assertEqual({json.loads(where) for where in calls if where != "where"} | {console_server.MOUNT + "/"}, set(named["GO"]))


if __name__ == "__main__":
    unittest.main()
