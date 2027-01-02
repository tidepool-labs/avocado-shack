"""The private inventory board: stages worked out from the catalog, links, till cache and live checkout; faults with cause and fix.
Fixtures only. Run: python3 -m unittest discover -s hass/tests -p 'test_inventory_board.py' -v
"""
import contextlib
import hashlib
import io
import json
import tempfile
import threading
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as Item
from unittest import mock

from PIL import Image

from hass import inventory_board as board

T = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)
P = lambda pid, name="Fig jam", **more: {"id": pid, "name": name, "image": f"assets/{pid}.webp", "description": "d", "status": "active", **more}  # noqa: E731


def till(**items):
    return {k: Item(id=k, name=k, code=v.get("code", ""), hidden=v.get("hidden", False), price=1234, stock=77) for k, v in items.items()}


class BoardTests(unittest.TestCase):
    def one(self, link=None, note=None, items=None, live=True, look="floating", known=None, same=True):
        p = P("p-001")
        shown = {p["id"]: dict(p)} if live is True else live
        table = board.rows({"products": [p, P("p-002", status="hidden")]}, {"p-001": {"cloverId": link}} if link else {}, {"p-001": note} if note else {},
                           items or {}, shown, lambda _: look, {"p-001": known} if known else {}, lambda _: same)
        self.assertEqual(len(table), 1)                                        # a hidden product is not on the board
        return [s for s, _ in table[0][2]], table[0][3]

    def test_all_good(self):
        self.assertEqual(self.one(link="T1", items=till(T1={"code": "0123"})), (["ok"] * 5, []))

    def test_every_fault_is_seen(self):
        items = till(T1={"hidden": True}, T2={"code": "9"}, T3={"code": "9"})
        for want, stage, kw in [("photo-missing", 0, {"look": None}), ("not-live", 3, {"live": {}}), ("till-gone", 4, {"link": "GONE"}),
                                ("till-hidden", 4, {"link": "T1", "items": items}), ("title-label", 1, {"known": ["title-label"]})]:
            with self.subTest(want):
                states, faults = self.one(**{"link": "T2", "items": till(T2={}), **kw})
                self.assertEqual((states[stage], faults), ("bad", [want]))
        self.assertEqual(self.one(link="T2", items=items)[1], ["barcode-twice"])
        self.assertEqual(self.one(link="T2", items=till(T2={}), live={"p-001": P("p-001", "Old name")})[1], ["live-old"])
        self.assertEqual(self.one(link="T2", items=till(T2={}), same=False), (["ok", "ok", "ok", "wait", "ok"], ["live-old"]))   # same name, other picture
        self.assertEqual(self.one(look="unchecked", link="T2", items=till(T2={}))[0][0], "wait")
        self.assertEqual(self.one(look="old", link="T2", items=till(T2={}))[0][0], "wait")

    def test_duplicate_barcodes_on_both_rows_and_the_page(self):
        upc = "036000291452"
        ean = "0" + upc
        padded = "0" + ean
        products = [P("p-001"), P("p-002")]
        links = {"p-001": {"cloverId": "T1"}, "p-002": {"cloverId": "T2"}}
        live = {p["id"]: p for p in products}
        warning = board.CLASSES["barcode-twice"]
        for left, right, duplicate in (
            (upc, ean, True), (ean, upc, True), (upc, upc, True), ("9", "9", True),
            (padded, upc, True), (upc, padded, True), (ean, padded, True), (padded, ean, True),
            ("4006381333931", "04006381333931", True), ("96385074", "00000096385074", True),
            ("10036000291459", upc, False), (padded[:-1] + "3", upc, False),
            ("0 " + upc, upc, False), ("0" * 14, "0" * 13, False), ("17", "00000017", False),
            (upc, "012345678905", False), ("9", "009", False), ("", "", False),
            ("036000291453", "0036000291453", False), ("0" * 12, "0" * 13, False),
        ):
            with self.subTest(left=left, right=right):
                items = till(T1={"code": left}, T2={"code": right})
                table = board.rows({"products": products}, links, {}, items, live, lambda _: "floating", {}, lambda _: True)
                self.assertEqual([row[3] for row in table], [["barcode-twice"] if duplicate else []] * 2)
                self.assertEqual(board.page(table, {}, T, T).count(warning), 3 if duplicate else 0)

    def test_competing_direct_owners_are_not_clean_links(self):
        target, neighbor = "fictional-till-fig", "fictional-till-other-fig"
        warning = "Multiple active listings claim the same till item"
        for count in (1, 2, 3):
            for reverse in (False, True):
                with self.subTest(count=count, reverse=reverse):
                    owners = [f"p-{i:03}" for i in range(1, count + 1)]
                    products = [P(pid) for pid in [*owners, "p-004", "p-005"]] + [P("p-006", status="hidden")]
                    content = {"products": products}
                    links = {pid: {"cloverId": target} for pid in [*owners, "p-006", "p-007"]}
                    links["p-004"] = {"cloverId": neighbor}
                    notes = {"p-005": {"why": "shared", "cloverId": target}}
                    items = till(**{target: {"code": "036000291452"}, neighbor: {"code": "012345678905"}})
                    for item in items.values():
                        item.name = "Fig jam"
                    if reverse:
                        products.reverse()
                        links = dict(reversed(links.items()))
                    live = {p["id"]: p for p in products}
                    inputs = (content, links, notes, items, live)
                    before = deepcopy(inputs)
                    table = board.rows(*inputs, lambda _: "floating", {}, lambda _: True)
                    conflict = owners if count > 1 else []
                    self.assertEqual([pid for pid, _, _, _ in table], [*owners, "p-004", "p-005"])
                    for pid, _, stages, faults in table:
                        self.assertEqual(stages[2][0], board.BAD if pid in conflict else board.OK)
                        self.assertEqual(faults, ["link-conflict"] if pid in conflict else [])
                    text = board.page(table, {}, T, T)
                    self.assertIn(f"<th>Linked</th><td>{len(table) - len(conflict)} of {len(table)}</td>", text)
                    self.assertEqual(text.count(warning), len(conflict) + 1 if conflict else 0)
                    self.assertEqual(text.count(f'<p class="wait">Wrong: {warning}</p>'), len(conflict))
                    self.assertEqual("<p>Nothing.</p>" in text, not conflict)
                    if conflict:
                        who = ", ".join(pid.split("-")[1] for pid in conflict)
                        self.assertIn(f"<b>{warning}</b><br>{len(conflict)}: {who}</td>", text)
                    self.assertIn('content="noindex"', text)
                    for item in items.values():
                        self.assertNotIn(item.id, text)
                        self.assertNotIn(item.code, text)
                    self.assertEqual(inputs, before)

    def test_owner_conflict_keeps_existing_till_faults(self):
        products = [P("p-001"), P("p-002")]
        links = {p["id"]: {"cloverId": "T1"} for p in products}
        live = {p["id"]: p for p in products}
        for items, fault in [({}, "till-gone"), (till(T1={"hidden": True}), "till-hidden"),
                             (till(T1={"code": "036000291452"}, T2={"code": "0036000291452"}), "barcode-twice")]:
            with self.subTest(fault=fault):
                table = board.rows({"products": products}, links, {}, items, live, lambda _: "floating", {"p-001": ["link-conflict"]}, lambda _: True)
                self.assertEqual([row[3] for row in table], [["link-conflict", fault]] * 2)

    def test_a_reason_counts_but_a_missing_one_is_a_fault(self):
        self.assertEqual(self.one()[1], ["no-reason"])
        self.assertEqual(self.one(note={"why": "not-on-till"}), (["ok", "ok", "ok", "ok", "wait"], []))
        self.assertEqual(self.one(note={"why": "shared", "cloverId": "T1"}, items=till(T1={}))[0][4], "ok")
        self.assertEqual(self.one(note={"why": "ask", "cloverId": "T1"}, items=till(T1={}))[0][2:], ["wait", "ok", "wait"])   # a guess is not a till state

    def test_only_usable_claims_and_current_reasons_count_on_the_page(self):
        products = [P("p-001", "Pear’s Jam & <Co>"), P("p-002", "Fig jam")]
        live = {p["id"]: p for p in products}
        items = till(FIXMATCH={}, FIXHIDDEN={"hidden": True}, FIXNEAR={}, FIXNEIGHBOR={})
        for cid, name in (("FIXMATCH", " ＰＥＡＲ'S   JAM & <CO> "), ("FIXHIDDEN", "Hidden jam"),
                          ("FIXNEAR", "Plum jam plus"), ("FIXNEIGHBOR", "Fig jam")):
            items[cid].name = name
        absence = {"why": "not-on-till"}
        share = {"why": "shared", "cloverId": "FIXMATCH"}
        no_link = object()
        unknown = (board.WAIT, "unknown until linked")
        cases = [
            (no_link, absence, "Pear’s Jam & <Co>", board.BAD, unknown, "absence-expired"),
            (no_link, absence, "Hidden jam", board.BAD, unknown, "absence-expired"),
            (no_link, absence, "Plum jam", board.OK, (board.WAIT, "not on the till"), None),
            (no_link, share, "Plum jam", board.OK, (board.OK, "on the till, no barcode"), None),
            (no_link, {**share, "cloverId": "FIXGONE"}, "Plum jam", board.BAD, (board.BAD, "till item is gone"), "till-gone"),
            (no_link, {**share, "cloverId": "FIXHIDDEN"}, "Plum jam", board.BAD, (board.BAD, "hidden on the till"), "till-hidden"),
            (no_link, {"why": "shared"}, "Plum jam", board.BAD, unknown, "share-incomplete"),
            (no_link, {**share, "cloverId": []}, "Plum jam", board.BAD, unknown, "share-incomplete"),
            (no_link, {**share, "why": "ask"}, "Plum jam", board.WAIT, unknown, None),
            ({"cloverId": "FIXMATCH"}, absence, "Pear’s Jam & <Co>", board.OK, (board.OK, "on the till, no barcode"), None),
            ({"sku": "FIXSKU"}, None, "Pear’s Jam & <Co>", board.BAD, unknown, "link-incomplete"),
            ("FIXMATCH", share, "Plum jam", board.BAD, unknown, "link-incomplete"),
            ({"cloverId": None}, absence, "Pear’s Jam & <Co>", board.BAD, unknown, "link-incomplete"),
            ({"cloverId": " "}, share, "Plum jam", board.BAD, unknown, "link-incomplete"),
            (None, share, "Plum jam", board.BAD, unknown, "link-incomplete"),
        ]
        for direct, reason, name, linked, till_stage, fault in cases:
            with self.subTest(direct=direct, reason=reason, name=name):
                products[0]["name"] = name
                links = {"p-002": {"cloverId": "FIXNEIGHBOR"}}
                if direct is not no_link:
                    links["p-001"] = direct
                inputs = ({"products": products}, links, {"p-001": reason}, items, live)
                before = deepcopy(inputs)
                table = board.rows(*inputs, lambda _: "floating", {}, lambda _: True)
                self.assertEqual(table[0][2][2][0], linked)
                self.assertEqual(table[0][2][4], till_stage)
                self.assertEqual(table[0][3], [fault] if fault else [])
                self.assertEqual([state for state, _ in table[1][2]], [board.OK] * 5)
                self.assertEqual(table[1][3], [])
                text = board.page(table, {}, T, T)
                self.assertIn(f"<th>Linked</th><td>{2 if linked == board.OK else 1} of 2</td>", text)
                self.assertEqual("<p>Nothing.</p>" in text, fault is None)
                if fault:
                    self.assertIn(f"Wrong: {board.CLASSES[fault]}", text)
                if name == "Pear’s Jam & <Co>":
                    self.assertIn("Pear’s Jam &amp; &lt;Co&gt;", text)
                self.assertIn('content="noindex"', text)
                self.assertNotIn("FIX", text)
                self.assertEqual(inputs, before)

    def test_the_photo_intake_shows_how_far_it_is_and_when_it_stands(self):
        with tempfile.TemporaryDirectory() as d:
            work = Path(d)
            put = lambda **kw: (work / "progress.json").write_text(json.dumps({"photos": 300, "done": 120, "waiting": 0, "state": "reading", "at": T.isoformat(), **kw}))  # noqa: E731
            self.assertEqual(board.intake(work, T), [])                                                              # no run, no section
            put()
            self.assertEqual(board.intake(work, T), [("wait", "120 of 300 photos looked at")])
            put(at=(T - timedelta(minutes=31)).isoformat(), waiting=4)
            self.assertEqual([s for s, _ in board.intake(work, T)], ["wait", "bad"])
            self.assertIn("4 waiting", board.intake(work, T)[0][1])
            put(done=300, state="finished", at=(T - timedelta(days=2)).isoformat())                                   # finished long ago is fine
            (work / "report.json").write_text(json.dumps({"products": [{"verdict": "linked"}, {"verdict": "ask"}, {"verdict": "ask"}], "unusable": []}))
            got = board.intake(work, T)
            self.assertEqual([s for s, _ in got], ["ok", "ok"])
            self.assertIn("3 products in the last report: 1 found on the till, 2 questions, 0 not", got[1][1])
            self.assertIn("freshness not verified", got[1][1])
            self.assertIn("300 of 300 photos", board.page([], {}, T, T, got))
            self.assertNotIn("New photos", board.page([], {}, T, T))
            (work / "progress.json").write_text("{")
            self.assertEqual(board.intake(work, T)[0][0], "bad")

    def test_new_photos_are_current_even_if_a_run_stops_or_the_report_changes(self):
        with tempfile.TemporaryDirectory() as d:
            work = Path(d)
            progress, report = work / "progress.json", work / "report.json"
            ready = {"state": "finished", "photos": 3, "done": 3, "waiting": 0, "other_files": 1, "at": T.isoformat()}
            rows = {"products": [{"verdict": "ask", "photos": ["PRIVATE front", "PRIVATE back"], "why": "PRIVATE question"}],
                    "unusable": [{"photo": "PRIVATE file", "why": "other"}, {"photo": "PRIVATE unread", "why": "damaged"}]}
            raw = json.dumps(rows).encode()
            digest = hashlib.sha256(raw).hexdigest()
            report.write_bytes(raw)

            def check(**kw):
                progress.write_text(json.dumps({**ready, **kw}))
                got = board.intake(work, T)
                self.assertNotIn("PRIVATE", board.page([], {}, T, T, got))
                return [s for s, _ in got], " ".join(t for _, t in got)

            for n in (0, 3):
                states, words = check(state="reading", photos=n, done=n)
                self.assertEqual(states, ["wait"])
                self.assertNotIn("questions", words)
            states, words = check(report_sha256=digest, state="waiting", done=2, waiting=1)
            self.assertEqual(states, ["wait", "wait"])
            self.assertIn("1 waiting", words)
            self.assertIn("1 other file", words)
            self.assertIn("1 question,", words)
            for problem in ({}, {"report_sha256": None}, {"report_sha256": "0" * 64}, {"done": 4},
                            {"at": T.replace(tzinfo=None).isoformat(), "state": "reading"}, {"waiting": 1},
                            {"state": "unknown"}, {"photos": True}, {"other_files": -1}):
                with self.subTest(problem=problem):
                    states, words = check(**problem)
                    self.assertIn("bad", states)
                    self.assertNotIn("ok", states)
                    self.assertNotIn("questions", words)
            for broken in (raw + b" ", b"{", raw.replace(b"ask", b"other"), raw.replace(b"PRIVATE back", b"PRIVATE front"),
                           raw.replace(b"PRIVATE question", b"  ")):
                report.write_bytes(broken)
                states, words = check(report_sha256=digest if broken.startswith(raw) else hashlib.sha256(broken).hexdigest())
                self.assertIn("bad", states)
                self.assertNotIn("questions", words)
            report.write_bytes(raw)
            states, words = check(report_sha256=digest)
            self.assertEqual(states, ["ok", "ok"])
            self.assertIn("1 photo not used", words)
            self.assertIn("1 other file", words)
            self.assertIn("1 question,", words)

    def test_missing_report_or_a_new_run_during_the_board_read_never_looks_complete(self):
        with tempfile.TemporaryDirectory() as d:
            work = Path(d)
            progress, report = work / "progress.json", work / "report.json"
            raw = b'{"products": [], "unusable": []}'
            progress.write_text(json.dumps({"state": "finished", "photos": 0, "done": 0, "waiting": 0, "at": T.isoformat(),
                                            "other_files": 0, "report_sha256": hashlib.sha256(raw).hexdigest()}))
            self.assertIn("bad", [s for s, _ in board.intake(work, T)])
            report.write_bytes(raw)
            read = Path.read_bytes

            def racing(path):
                data = read(path)
                if path == report:
                    progress.write_text(json.dumps({"state": "reading", "photos": 0, "done": 0, "waiting": 0, "at": T.isoformat()}))
                return data

            with mock.patch.object(Path, "read_bytes", racing):
                self.assertEqual([s for s, _ in board.intake(work, T)], ["wait"])

    def test_page_escapes_names_shows_missing_fixes_and_never_a_price_or_count(self):
        table = board.rows({"products": [P("p-001", "<b>Jam & Co</b>")]}, {"p-001": {"cloverId": "T1"}}, {}, till(T1={}), {}, lambda _: "old", {}, lambda _: True)
        text = board.page(table, {}, T, T)
        self.assertIn("&lt;b&gt;Jam &amp; Co&lt;/b&gt;", text)
        self.assertIn("no fix filed", text)
        self.assertNotIn("1234", text)
        self.assertNotIn("77", text)
        fixed = board.page(table, {"not-live": {"cause": "release waits", "fix": "AGE-1", "test": "t"}}, T, T)
        self.assertIn("release waits", fixed)
        self.assertNotIn("no fix filed", fixed)

    def test_every_item_names_its_own_faults(self):
        many = [P(f"p-{i:03}") for i in range(1, 31)]
        text = board.page(board.rows({"products": many}, {}, {}, {}, {}, lambda _: "old", {"p-030": ["title-label"]}, lambda _: True), {"title-label": {"title": "Title <says> more"}}, T, T)
        parts = text.split("<article>")[1:]
        self.assertEqual(len(parts), 30)
        self.assertTrue(all(board.CLASSES["not-live"] in part and board.CLASSES["no-reason"] in part for part in parts))
        self.assertEqual([part[4:7] for part in parts if "Title &lt;says&gt; more" in part], ["030"])

    def test_a_slow_older_run_does_not_land_on_a_newer_page(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "problems.json").write_text("{}")
            out, fact, first_in, go = Path(d) / "board.html", ["old"], threading.Event(), threading.Event()

            def build(*_):
                read = fact[0]
                if not first_in.is_set():
                    first_in.set()
                    go.wait(10)
                return read, []
            run = lambda: board.main(["--host", "h", "--site", d, "--problems", f"{d}/problems.json", "--out", str(out)])  # noqa: E731
            with mock.patch.object(board, "build", build), mock.patch("hass.clover.cli._setup", lambda _: (None, d)), mock.patch("hass.editor._load", lambda _: (0, 0, d)), \
                    contextlib.redirect_stdout(io.StringIO()):
                slow, quick = threading.Thread(target=run), threading.Thread(target=run)
                slow.start()
                self.assertTrue(first_in.wait(10))
                fact[0] = "new"
                quick.start()
                quick.join(.3)
                self.assertTrue(quick.is_alive())      # waits for the first one
                go.set()
                slow.join(10)
                quick.join(10)
            self.assertEqual(out.read_text(), "new")

    def test_picture_kind_and_live_catalog(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            goods = Image.new("RGBA", (200, 200), (180, 40, 40, 255))
            for name, ground in (("clear", (0, 0, 0, 0)), ("page", (*board.PAGE, 255)), ("white", (255, 255, 255, 255)), ("ivory", (254, 248, 236, 255))):
                im = Image.new("RGBA", (400, 400), ground)
                im.paste(goods, (100, 100))
                im.save(d / f"{name}.webp", lossless=True)
                im.convert("RGB").save(d / f"{name}.png")
            framed = Image.new("RGB", (400, 400), board.PAGE)                       # a page-coloured frame round a photo with its own white ground
            framed.paste(Image.new("RGB", (340, 340), (255, 255, 255)), (30, 30))
            framed.paste(goods.convert("RGB"), (100, 100))
            framed.save(d / "framed.png")
            sha = lambda n: hashlib.sha256((d / n).read_bytes()).hexdigest()  # noqa: E731
            names = ("clear.webp", "page.webp", "page.png", "framed.png", "white.webp", "white.png", "ivory.webp", "none.webp")
            (d / "checked.json").write_text(json.dumps({"pictures": {n: sha(n) for n in ("clear.webp", "page.png", "white.png")}}))
            checked = board.checked_pictures(d / "checked.json")
            self.assertEqual({n: board.picture(d / n, checked) for n in names},
                             {"clear.webp": "floating", "page.png": "floating",                  # see-through or painted, checked: both float
                              "page.webp": "unchecked", "framed.png": "unchecked",               # a bare rim alone is no proof
                              "white.webp": "old", "white.png": "old", "ivory.webp": "old", "none.webp": None})   # a box stays a box, listed or not
            self.assertEqual(board.picture(d / "clear.webp"), "unchecked")                       # no record, no claim
            self.assertEqual(board.checked_pictures(d / "none.json"), frozenset())
            (d / "checked.json").write_text("{")
            with self.assertRaises(ValueError):
                board.checked_pictures(d / "checked.json")
            (d / "twin.png").write_bytes((d / "page.png").read_bytes())
            self.assertEqual([board.same_file(d / "page.png", d / n) for n in ("twin.png", "white.png", "none.png")], [True, False, False])
            (d / "catalog-products.js").write_text("const catalog=" + json.dumps([P("p-001")]) + ";\nlet more = [1];")
            self.assertEqual(list(board.live_catalog(d)), ["p-001"])


if __name__ == "__main__":
    unittest.main()
