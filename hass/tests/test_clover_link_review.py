"""HASS-LINK: a list a person checked (`link review`): count first, write on its code, undo, and reasons in the mismatch report.
Fixtures only: the synthetic till cache and a temp writer folder. No token, network or editor call.
Run: python3 -m unittest discover -s hass/tests -p 'test_clover_link_review.py' -v
"""
import copy
import json
import os
import threading
from unittest import mock

from hass.clover import cache, links, reports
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

    def put(self, name, value):
        path = self.state / "clover" / name
        path.write_text(json.dumps(value))
        path.chmod(0o600)

    def applied(self):
        code = self.review(self.doc)[1]["confirm"]
        self.assertEqual(self.review(self.doc, "--confirm", code)[1]["result"], "linked")
        return code

    def undo(self, code):
        _, out, _ = self.run_cli("link", "review", "--undo", code)
        return self.run_cli("link", "review", "--undo", code, "--confirm", out["confirm"])[1] if out["result"] == "ready" else out

    def test_count_first_then_write_on_the_code_then_undo(self):
        code, out = self.review(self.doc)
        self.assertEqual((code, out["result"], out["links"], out["reasons"]), (0, "ready", 2, 2))
        self.assertEqual((self.links(), self.notes()), (None, None))                  # counting writes nothing
        self.assertEqual(self.review(self.doc, "--confirm", "0" * 12)[1]["result"], "stale")
        self.assertIsNone(self.links())
        done = self.applied()
        self.assertEqual({p: v["cloverId"] for p, v in self.links().items()}, {r["site"]: r["till"] for r in self.doc["pairs"]})
        self.assertEqual({p: v["why"] for p, v in self.notes().items()}, {"eggs-1": "shared", "lemons": "not-on-till"})
        self.assertEqual((self.state / "clover/link-notes.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.review(self.doc, "--confirm", done)[1]["result"], "nothing")   # the list is in place: no second write
        self.assertEqual(self.undo(done)["result"], "undone")
        self.assertEqual((self.links(), self.notes()), ({}, {}))
        self.assertEqual(self.undo(done)["problem"], "link review: nothing to undo")          # once
        self.assertEqual(self.undo("0" * 12)["problem"], "link review: nothing to undo")

    def test_undo_restores_exactly_what_was_there_and_keeps_later_changes(self):
        # Bug (review of #857): undo removed a link that was there before the list, and a reason somebody changed after it.
        pair = {"cloverId": "FAKEITEM00002"}
        self.put("links.json", {"avocado": pair})                                      # the very link the list asks for
        self.put("link-notes.json", {"eggs-1": {"why": "ask"}, "tomato": {"why": "ask"}, "oil": {"why": "ask"}})
        done = self.applied()
        self.assertEqual(self.notes().keys(), {"eggs-1", "lemons", "oil"})             # a linked product keeps no reason
        self.put("link-notes.json", {**self.notes(), "lemons": {"why": "ask", "note": "changed since"}})
        self.undo(done)
        self.assertEqual(self.links(), {"avocado": pair})
        self.assertEqual(self.notes(), {"eggs-1": {"why": "ask"}, "tomato": {"why": "ask"}, "oil": {"why": "ask"}, "lemons": {"why": "ask", "note": "changed since"}})

    def test_undo_keeps_a_link_that_was_changed_since(self):
        done = self.applied()
        self.put("links.json", {**self.links(), "avocado": {"cloverId": "FAKEITEM00001"}})
        self.undo(done)
        self.assertEqual(self.links(), {"avocado": {"cloverId": "FAKEITEM00001"}})

    def test_the_same_list_applied_again_has_its_own_undo(self):
        # Bug (second review of #857): apply, undo, apply again gave the first code back, and the second application could not be undone.
        first = self.applied()
        self.undo(first)
        self.put("links.json", {})
        second = self.applied()
        self.assertNotEqual(first, second)
        self.assertEqual((len(self.links()), len(self.notes())), (2, 2))
        self.assertEqual(self.undo(first)["problem"], "link review: nothing to undo")
        self.assertEqual(self.undo(second)["result"], "undone")
        self.assertEqual((self.links(), self.notes()), ({}, {}))

    def racing(self, act):
        """Start ``act`` while another writer holds the lock and changes links.json; return what act answered once the lock is free."""
        got = []
        thread = threading.Thread(target=lambda: got.append(act()))
        with links.locked(self.state):
            thread.start()
            thread.join(0.5)
            self.assertEqual(got, [])                                                  # it waits: nothing is read or written yet
            links.write(links.table(self.state), {**(self.links() or {}), "oil": {"cloverId": "FAKEITEM00001"}})
        thread.join(10)
        return got[0]

    def test_writers_wait_for_each_other_and_look_again(self):
        # Bug (review of #857): two writers read the same table and the later write lost the other's link.
        code = self.review(self.doc)[1]["confirm"]
        cli_args = ("link", "review", "--file", str(self.root / "list.json"), "--confirm", code)
        snapshot, content = self.snap(), json.loads((self.wt / "hass/content/products.json").read_text())
        self.assertEqual(self.racing(lambda: links.review(self.state, snapshot, content, self.doc, None, code))["result"], "stale")
        self.assertEqual(self.links(), {"oil": {"cloverId": "FAKEITEM00001"}})         # the other writer's link is still there
        self.assertEqual(self.run_cli(*cli_args)[1]["result"], "stale")
        done = self.applied()
        undo = links.review(self.state, snapshot, content, undo=done)["confirm"]
        self.put("links.json", {p: v for p, v in self.links().items() if p != "oil"})
        self.assertEqual(self.racing(lambda: links.review(self.state, snapshot, content, None, done, undo))["result"], "undone")
        self.assertEqual(self.links(), {"oil": {"cloverId": "FAKEITEM00001"}})
        self.put("links.json", {"avocado": {"cloverId": "FAKEITEM00002"}})
        self.assertIn("Unlinked", self.racing(lambda: self.ask("unlink Hass avocado")))   # the chat writer takes the same lock
        self.assertEqual(self.links(), {"oil": {"cloverId": "FAKEITEM00001"}})

    def test_an_interrupted_change_is_finished_by_the_next_link_command(self):
        # Bug (review of #857): links.json was replaced, then the reasons failed, and the list was half in place for good.
        code = self.review(self.doc)[1]["confirm"]
        real = links.write

        def fail(path, value):
            if str(path).endswith("link-notes.json"):
                raise OSError("disk")
            real(path, value)
        with mock.patch.object(links, "write", fail):
            self.assertNotEqual(self.review(self.doc, "--confirm", code)[0], 0)
        self.assertEqual((len(self.links()), self.notes()), (2, None))
        self.assertEqual(self.review(self.doc)[1]["result"], "nothing")                # the next command finished it first
        self.assertEqual(self.notes().keys(), {"eggs-1", "lemons"})
        self.assertEqual(self.undo(code)["result"], "undone")
        self.assertEqual((self.links(), self.notes()), ({}, {}))

    def test_an_unsafe_second_file_stops_the_change_before_the_first_write(self):
        self.put("link-notes.json", {})
        os.link(self.state / "clover/link-notes.json", self.root / "second-name")
        self.assertNotEqual(self.review(self.doc, "--confirm", self.review(self.doc)[1]["confirm"])[0], 0)
        self.assertEqual((self.links(), (self.state / "clover/link-reviews.json").exists()), (None, False))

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
