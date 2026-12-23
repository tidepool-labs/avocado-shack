"""The private inventory board: stages worked out from the catalog, links, till cache and live checkout; faults with cause and fix.
Fixtures only. Run: python3 -m unittest discover -s hass/tests -p 'test_inventory_board.py' -v
"""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as Item

from PIL import Image

from hass import inventory_board as board

T = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)
P = lambda pid, name="Fig jam", **more: {"id": pid, "name": name, "image": f"assets/{pid}.webp", "description": "d", "status": "active", **more}  # noqa: E731


def till(**items):
    return {k: Item(id=k, name=k, code=v.get("code", ""), hidden=v.get("hidden", False), price=1234, stock=77) for k, v in items.items()}


class BoardTests(unittest.TestCase):
    def one(self, link=None, note=None, items=None, live=True, look="floating", known=None):
        p = P("p-001")
        shown = {p["id"]: dict(p)} if live is True else live
        table = board.rows({"products": [p, P("p-002", status="hidden")]}, {"p-001": {"cloverId": link}} if link else {}, {"p-001": note} if note else {},
                           items or {}, shown, lambda _: look, {"p-001": known} if known else {})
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
        self.assertEqual(self.one(look="old", link="T2", items=till(T2={}))[0][0], "wait")

    def test_a_reason_counts_but_a_missing_one_is_a_fault(self):
        self.assertEqual(self.one()[1], ["no-reason"])
        self.assertEqual(self.one(note={"why": "not-on-till"}), (["ok", "ok", "ok", "ok", "wait"], []))
        self.assertEqual(self.one(note={"why": "shared", "cloverId": "T1"}, items=till(T1={}))[0][4], "ok")
        self.assertEqual(self.one(note={"why": "ask", "cloverId": "T1"}, items=till(T1={}))[0][2:], ["wait", "ok", "wait"])   # a guess is not a till state

    def test_page_escapes_names_shows_missing_fixes_and_never_a_price_or_count(self):
        table = board.rows({"products": [P("p-001", "<b>Jam & Co</b>")]}, {"p-001": {"cloverId": "T1"}}, {}, till(T1={}), {}, lambda _: "old", {})
        text = board.page(table, {}, T, T)
        self.assertIn("&lt;b&gt;Jam &amp; Co&lt;/b&gt;", text)
        self.assertIn("no fix filed", text)
        self.assertNotIn("1234", text)
        self.assertNotIn("77", text)
        fixed = board.page(table, {"not-live": {"cause": "release waits", "fix": "AGE-1", "test": "t"}}, T, T)
        self.assertIn("release waits", fixed)
        self.assertNotIn("no fix filed", fixed)

    def test_picture_kind_and_live_catalog(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            Image.new("RGBA", (4, 4), (0, 0, 0, 0)).save(d / "a.webp", lossless=True)
            Image.new("RGB", (4, 4)).save(d / "b.webp")
            self.assertEqual([board.picture(d / n) for n in ("a.webp", "b.webp", "none.webp")], ["floating", "old", None])
            (d / "catalog-products.js").write_text("const catalog=" + json.dumps([P("p-001")]) + ";\nlet more = [1];")
            self.assertEqual(list(board.live_catalog(d)), ["p-001"])


if __name__ == "__main__":
    unittest.main()
