"""HASS-LINK: a list a person checked (`link review`): count first, write on its code, undo, and reasons in the mismatch report.
Fixtures only: the synthetic till cache and a temp writer folder. No token, network or editor call.
Run: python3 -m unittest discover -s hass/tests -p 'test_clover_link_review.py' -v
"""
import copy
import json

from hass.clover import cache, reports
from hass.clover.config import from_settings
from hass.tests.test_clover_chat import BLOCK
from hass.tests.test_clover_cli import CliCase
from hass.tests.test_clover_links import Fixture

AVOCADO = {"site": "avocado", "siteName": "Hass avocado", "till": "FAKEITEM00002", "tillName": "Hass avocado"}


class LinkReviewTests(Fixture, CliCase):
    def setUp(self):
        super().setUp()
        self.stage(self.state, self.root / "writer")
        till = {i.id: i for i in self.snap().items}
        self.till = till
        tomato = next(i for i in till.values() if i.name == "Heirloom tomatoes")
        oil = till["FAKEITEM00001"]
        self.doc = {"pairs": [{**AVOCADO, "tillName": till["FAKEITEM00002"].name},
                              {"site": "tomato", "siteName": "Heirloom tomato", "till": tomato.id, "tillName": tomato.name}],
                    "unlinked": [{"site": "eggs-1", "siteName": "Eggs, dozen", "why": "shared", "till": oil.id, "tillName": oil.name},
                                 {"site": "lemons", "siteName": "Lemons", "why": "not-on-till", "note": "seasonal"}]}

    def snap(self):
        return cache.read(self.state, cache.identity_of(from_settings(BLOCK)))[0]

    def review(self, doc, *more):
        path = self.root / "list.json"
        path.write_text(json.dumps(doc))
        code, out, _ = self.run_cli("link", "review", "--file", str(path), *more)
        return code, out

    def notes(self):
        path = self.state / "clover/link-notes.json"
        return json.loads(path.read_text()) if path.exists() else None

    def sections(self, notes):
        return reports.till_vs_site(self.snap(), *reports.read_inputs(self.state, self.wt), notes)["sections"]

    def test_count_first_then_write_on_the_code_then_undo(self):
        code, out = self.review(self.doc)
        self.assertEqual((code, out["result"], out["pairs"], out["explained"]), (0, "ready", 2, 2))
        self.assertEqual((self.links(), self.notes()), (None, None))                  # counting writes nothing
        self.assertEqual(self.review(self.doc, "--confirm", "0" * 12)[1]["result"], "stale")
        self.assertIsNone(self.links())
        self.assertEqual(self.review(self.doc, "--confirm", out["confirm"])[1]["result"], "linked")
        self.assertEqual({p: v["cloverId"] for p, v in self.links().items()}, {r["site"]: r["till"] for r in self.doc["pairs"]})
        self.assertEqual({p: v["why"] for p, v in self.notes().items()}, {"eggs-1": "shared", "lemons": "not-on-till"})
        self.assertEqual((self.state / "clover/link-notes.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.review(self.doc, "--confirm", out["confirm"])[1]["result"], "stale")   # a code works once
        code, back = self.review(self.doc, "--undo")
        self.assertEqual((back["result"], back["pairs"], back["explained"], len(self.links())), ("ready", 2, 2, 2))
        self.assertEqual(self.review(self.doc, "--undo", "--confirm", back["confirm"])[1]["result"], "undone")
        self.assertEqual((self.links(), self.notes()), ({}, {}))

    def test_undo_keeps_a_link_that_was_changed_since(self):
        self.review(self.doc, "--confirm", self.review(self.doc)[1]["confirm"])
        path = self.state / "clover/links.json"
        path.write_text(json.dumps({**self.links(), "avocado": {"cloverId": "FAKEITEM00001"}}))
        self.review(self.doc, "--undo", "--confirm", self.review(self.doc, "--undo")[1]["confirm"])
        self.assertEqual(self.links(), {"avocado": {"cloverId": "FAKEITEM00001"}})

    def test_a_faulty_list_writes_nothing(self):
        def bad(problem, change):
            doc = copy.deepcopy(self.doc)
            change(doc)
            with self.subTest(problem):
                code, out = self.review(doc, "--confirm", "0" * 12)
                self.assertEqual((out["result"], out.get("problem")), ("refused", "link review: " + problem))
                self.assertNotEqual(code, 0)
                self.assertEqual((self.links(), self.notes()), (None, None))
        bad("site item changed", lambda d: d["pairs"][0].update(siteName="Fuerte avocado"))
        bad("site item changed", lambda d: d["pairs"][0].update(site="honey", siteName="Old honey jar"))   # hidden on the site
        bad("till item changed", lambda d: d["pairs"][0].update(tillName="Limes"))
        bad("till item changed", lambda d: d["pairs"][0].update(till="NOSUCHITEM"))
        bad("till item held twice", lambda d: d["pairs"][1].update(till=d["pairs"][0]["till"], tillName=d["pairs"][0]["tillName"]))
        bad("product twice", lambda d: d["unlinked"].append({"site": "avocado", "siteName": "Hass avocado", "why": "ask"}))
        bad("reason", lambda d: d["unlinked"][1].update(why="because"))
        bad("shape", lambda d: d["unlinked"][0].pop("till"))
        bad("shape", lambda d: d.update(extra=[]))

    def test_an_existing_other_link_is_never_replaced(self):
        path = self.state / "clover/links.json"
        path.write_text(json.dumps({"avocado": {"cloverId": "FAKEITEM00001"}}))
        path.chmod(0o600)
        self.assertEqual(self.review(self.doc)[1]["problem"], "link review: already linked")

    def test_report_splits_known_reasons_and_drops_a_reason_that_stopped_holding(self):
        self.review(self.doc, "--confirm", self.review(self.doc)[1]["confirm"])
        got = self.sections(reports.read_notes(self.state))
        self.assertEqual(got[reports.EXPLAINED], [f"Eggs, dozen (eggs-1): the till sells it under one shared item ({self.till['FAKEITEM00001'].name})",
                                                  "Lemons (lemons): not on the till; seasonal"])
        self.assertEqual(got[reports.UNLINKED], ["eggs, dozen (eggs-2)", "Sunshine  olive OIL (oil)"])
        stale = {"eggs-1": {"why": "shared", "cloverId": "GONE"}, "oil": {"why": "not-on-till"}, "lemons": {"why": "made up"}}
        got = self.sections(stale)                                                     # the shared item is gone; the till has that very name
        self.assertEqual(got[reports.EXPLAINED], [])
        self.assertEqual(len(got[reports.UNLINKED]), 4)
        self.assertNotIn(reports.EXPLAINED, self.sections({}))                         # no notes: the report is what it was
        self.assertEqual(self.run_cli("report", "mismatch")[0], 0)
