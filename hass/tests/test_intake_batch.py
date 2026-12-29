"""Bulk intake: photos to products to a till verdict, never guessed. Fixtures only: no model, scanner, network or till.
Run: python3 -m unittest discover -s hass/tests -p 'test_intake_batch.py' -v
"""
import hashlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as Item
from unittest import mock

from PIL import Image

from hass import intake_batch as intake
from hass import label_reader

JAM, TEA, UNKNOWN = "036000291452", "012345678905", "4006381333931"
T = lambda id_, name, code="", hidden=False: Item(id=id_, name=name, code=code, hidden=hidden)  # noqa: E731
TILL = [T("T1", "Linns Boysenberry Preserves 10 Oz", JAM), T("T2", "Green Tea", TEA), T("T3", "Green Tea Loose", TEA), T("T4", "Jayleaf Arugula", "073366118108"),
        T("T5", "Organic Lemons"), T("T6", "Old Syrup", "5901234123457", True)]
FRONT = {"name": "Boysenberry preserves", "brand": "Linn's", "size": "10 oz"}


class IntakeTests(unittest.TestCase):
    def run_(self, photos, site=(), links=None, makers=()):
        """photos: {name: (codes, label)}"""
        looks = [{"photo": n, "sha": n, "codes": c, "label": v} for n, (c, v) in photos.items()]
        return intake.run(looks, TILL, list(site), links or {}, makers)

    def one(self, codes, label, **kw):
        rows = self.run_({"a.jpg": (codes, label)}, **kw)["products"]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_barcode_links_and_ean13_is_the_same_as_upc(self):
        for code in (JAM, "0" + JAM):
            row = self.one([code], FRONT)
            self.assertEqual((row["verdict"], row["till"][0]["id"]), ("linked", "T1"))

    def test_only_a_label_that_agrees_with_the_till_item_links(self):
        """Bug: the maker's name in both was enough, so Calabrese photos were linked to Barolo when its barcode was on it."""
        def till(*names):
            return [T(f"S{n}", name, JAM if n == 0 else None) for n, name in enumerate(names)]
        pia = till("Alle Pia Barolo Salami 4 Oz", "Alle Pia Calabrese Salami 4 Oz", "Alle Pia Coppa")
        for brand, name, size, items, say, shown in (
                ("Alle Pia", "Barolo salami", "4 oz", pia, "linked", ["S0"]),
                ("Alle Pia", "Barolo", "4 oz", pia, "ask", ["S0"]),
                ("Alle Pia", "Calabrese salami", "4 oz", pia, "ask", ["S0", "S1"]),
                ("Alle Pia", "Finocchiona", "4 oz", pia, "ask", ["S0"]),
                (None, "Alle Pia Calabrese salami", "4 oz", pia, "ask", ["S0", "S1"]),          # the maker not read as one
                ("Linn's", "Orange marmalade", "10 oz", till("Linns Blood Orange Marmalade 10oz", "Linns Orange Marmalade 10oz"), "ask", ["S0", "S1"]),
                ("Linn's", "Blood orange marmalade", "10 oz", till("Linns Blood Orange Marmalade 10oz", "Linns Orange Marmalade 10oz"), "linked", ["S0"]),
                ("Pinetree", "Corn flakes", "12 oz", till("Birch Corn Flakes 12 oz"), "ask", ["S0"]),                       # another maker
                ("Pinetree", "Chili salt", "12 oz", till("Pinetree Garlic Salt 12 oz"), "ask", ["S0"]),                     # another kind
                ("Pinetree", "Milk chocolate", "12 oz", till("Pinetree Chocolate Milk 12 oz"), "ask", ["S0"]),              # another order
                ("Cayucos", "Original hot sauce", "5 oz", till("Original Cayucos Hot Sauce 5oz"), "linked", ["S0"]),        # only the maker's place differs
                ("Fir", "Hot tomato sauce", "12 oz", till("Fir Tomato Sauce 12 oz"), "ask", ["S0"]),                        # a word more on the label
                ("Fir", "Tomato sauce", "12 oz", till("Fir Hot Tomato Sauce 12 oz"), "ask", ["S0"]),                        # or on the till
                ("Fir", "Tomato sauce", "12 oz", till("Organic Fir Tomato Sauce 12 oz"), "ask", ["S0"]),
                ("Fir", "Tomato sauce", "12 oz", till("Tomato Sauce 12 oz"), "ask", ["S0"]),                                # the maker is not on the till
                (None, "Fir tomato sauce", "12 oz", till("Fir Tomato Sauce 12 oz"), "ask", ["S0"]),
                ("Fir", "Tart salad", "12 oz", till("Fir 12 oz"), "ask", ["S0"]),
                ("Fir", "Fir", "12 oz", till("Fir 12 oz"), "ask", ["S0"]),
                ("Fir", "No 1 sauce", "12 oz", till("Fir No 2 Sauce 12 oz"), "ask", ["S0"]),
                ("Fir", "No. 1 sauce", "12 oz", till("Fir No 1 Sauce 12 oz"), "linked", ["S0"]),
                ("Fir", "Vitamin C drink", "12 oz", till("Fir Vitamin D Drink 12 oz"), "ask", ["S0"]),
                ("Fir", "Fir Salt & Pepper Nuts", "12 oz", till("Fir Salt and Pepper Nut 12 oz"), "linked", ["S0"]),
                ("Stepladder", "Chèvre", "4 oz", till("Stepladder Chevre 4 oz"), "linked", ["S0"]),
                ("Alle Pia", "Barolo salami", "4 oz", till("Alle Pia Barolo Salami 4 oz", "Alle Pia Barolo Salami 4 oz"), "linked", ["S0"])):
            with self.subTest(name=name, till=items[0].name):
                got, why, hits = intake.verdict({JAM}, {"brand": brand, "name": name, "size": size}, items, {})
                self.assertEqual((got, [h.id for h in hits]), (say, shown), why)
                self.assertEqual("maker is not readable" in why, brand is None)
        hidden = [T("S0", "Alle Pia Salami 4 oz", JAM), T("S1", "Alle Pia Calabrese Salami 4 oz", None, hidden=True)]
        got, _, hits = intake.verdict({JAM}, {"brand": "Alle Pia", "name": "Calabrese salami", "size": "4 oz"}, hidden, {})
        self.assertEqual((got, [h.id for h in hits]), ("ask", ["S0", "S1"]))      # the right item may be the hidden one

    def test_only_the_same_size_links(self):
        for size, name, say in (("10 oz", "Linns Boysenberry Preserves 18 Oz", "differ"), ("10 oz (284 g)", "Linns Boysenberry Preserves 10oz", "linked"),
                                ("284 g", "Linns Boysenberry Preserves 10 Oz", "linked"), ("284 g", "Linns Boysenberry Preserves 18 Oz", "differ"),
                                ("296 ml", "Linns Boysenberry Preserves 10oz", "linked"), ("300 ml", "Linns Boysenberry Preserves 10oz", "differ"),
                                ("16 oz", "Linns Boysenberry Preserves 17 Oz", "differ"), ("454 g", "Linns Boysenberry Preserves 1 Lb", "linked"),
                                ("450 g", "Linns Boysenberry Preserves 454 g", "differ"), ("Net wt. .5 oz", "Linns Boysenberry Preserves 5 oz", "differ"),
                                ("10 oz (500 g)", "Linns Boysenberry Preserves 10 Oz", "compared"), ("2 lb 3 oz", "Linns Boysenberry Preserves 2 Lb", "compared"),
                                ("1 1/2 oz", "Linns Boysenberry Preserves 2 Oz", "compared"), ("10 oz, twin pack", "Linns Boysenberry Preserves 10 Oz", "compared"), ("1 lb", "Linns Boysenberry Preserves 16 Oz", "linked"),
                                ("1,000 g", "Linns Boysenberry Preserves 1 Kg", "linked"), ("10 oz", "Linns Boysenberry Preserves", "compared"),
                                (None, "Linns Boysenberry Preserves 18 Oz", "compared"), ("large", "Linns Boysenberry Preserves 18 Oz", "compared"),
                                ("4 x 10 oz", "Linns Boysenberry Preserves 10 Oz", "compared"), ("10 fl oz", "Linns Boysenberry Preserves 284 g", "compared")):
            with self.subTest(size=size, name=name):
                got, why, hits = intake.verdict({JAM}, {**FRONT, "size": size}, [T("T1", name, JAM)], {})
                self.assertEqual((got, [h.id for h in hits]), ("linked" if say == "linked" else "ask", ["T1"]), why)
                self.assertIn({"linked": "same barcode"}.get(say, say), why)
        honey = intake.verdict({JAM}, {"brand": "Big Sur", "name": "Honey 5.6 oz"}, [T("T1", "Big Sur Honey 11.3 Oz", JAM)], {})
        self.assertIn("differ", honey[1])      # the size was read into the name

    def test_equivalent_package_units_do_not_stop_a_match_or_draft(self):
        for size, ounces in (("20 oz (1 lb. 4 oz) (567 g)", "20 oz"),
                             ("18 oz (1 lb 2 oz) (510 g)", "18 oz"),
                             ("24 oz (1 lb 8 oz)", "24 oz")):
            with self.subTest(size=size):
                # An older or partial view may give just the ounces, or no size at all.
                looks = [{"photo": n, "sha": n, "codes": c, "label": label} for n, c, label in (
                    ("front.jpg", [], {**FRONT, "size": size}), ("back.jpg", [JAM], {**FRONT, "size": size}),
                    ("detail.jpg", [JAM], {"size": ounces}), ("partial.jpg", [JAM], {}))]
                till = [T("T1", "Linns Boysenberry Preserves " + ounces, JAM)]
                for items, verdict in ((till, "linked"), ([], "not on the till")):
                    row, = intake.run(looks, items, [], {})["products"]
                    self.assertEqual(row["verdict"], verdict, row["why"])
                    self.assertEqual(row["draft"]["size"], size)
                self.assertIs(intake.same_size({**FRONT, "size": ounces}, "Linns Boysenberry Preserves " + size), True)

    def test_declared_volume_and_weight_are_not_converted_to_each_other(self):
        size = "12 fl. oz. (354 g)"
        label = {**FRONT, "size": size}
        looks = [{"photo": n, "sha": n, "codes": c, "label": label} for n, c in (("front.jpg", []), ("back.jpg", [JAM]))]
        row, = intake.run(looks, [], [], {})["products"]
        self.assertEqual(row["verdict"], "not on the till", row["why"])
        self.assertEqual(row["draft"]["size"], size)
        for till_size, verdict in (("12 fl oz", "linked"), ("354 g", "linked"),
                                   ("400 ml", "ask"), ("354 ml 400 g", "ask"),
                                   ("12 fl oz 350 g", "ask"), ("12 oz", "ask")):
            with self.subTest(till_size=till_size):
                till = [T("T1", "Linns Boysenberry Preserves " + till_size, JAM)]
                got, why, _ = intake.verdict({JAM}, label, till, {})
                self.assertEqual(got, verdict, why)
        self.assertIsNone(intake.same_size({**FRONT, "size": "12 fl. oz."}, "354 g"))

    def test_equivalent_units_do_not_hide_real_size_or_count_conflicts(self):
        for front, back, why in (
                ({**FRONT, "size": "24 oz (1 lb 8 oz) 630 g"}, {}, "conflicting package sizes"),
                ({**FRONT, "size": "18 oz (1 lb 2 oz) (506 g)"}, {}, "conflicting package sizes"),
                (FRONT, {"size": "18 oz"}, "conflicting package sizes"),
                (FRONT, {"size": "1 bar"}, "conflicting package sizes"),
                ({**FRONT, "size": "20 oz (1 lb. 4 oz) (567 g)", "count": "1"},
                 {"size": "20 oz", "count": "2"}, "disagree on how many")):
            with self.subTest(front=front, back=back):
                looks = [{"photo": n, "sha": n, "codes": c, "label": label} for n, c, label in (
                    ("front.jpg", [], front), ("back.jpg", [JAM], front), ("detail.jpg", [JAM], back))]
                row, = intake.run(looks, [], [], {})["products"]
                self.assertEqual((row["verdict"], row["draft"]), ("ask", None))
                self.assertIn(why, row["why"])

    def test_front_and_back_of_one_product_make_one_row(self):
        out = self.run_({"1.jpg": ([], FRONT), "2.jpg": ([JAM], FRONT), "3.jpg": ([JAM], {}), "4.jpg": ([], {"name": "Lemons"}),
                         "5.jpg": (["0" + JAM], {**FRONT, "size": " 10OZ "})})
        self.assertEqual([r["photos"] for r in out["products"]], [["1.jpg", "2.jpg", "3.jpg", "5.jpg"], ["4.jpg"]])
        self.assertEqual(out["products"][0]["verdict"], "linked")

    def test_only_a_complete_unambiguous_product_can_send_verified_views_to_the_renderer(self):
        for codes, label in (([TEA], FRONT), ([], FRONT), ([JAM, UNKNOWN], FRONT), ([UNKNOWN], {"name": "Guava"})):
            with self.subTest(codes=codes):
                row = self.one(codes, label)
                self.assertIsNone(row["draft"])
                self.assertTrue(row["why"])
        views = {"front.jpg": ([], FRONT), "rear.jpg": ([JAM], FRONT)}
        row, = self.run_(views)["products"]
        self.assertEqual(row["draft"]["photo_sha256"], {n: n for n in views})
        guava = {"name": "Guava", "brand": "Acme", "size": "8 oz"}
        self.assertIsNotNone(self.run_({"front.jpg": ([], guava), "rear.jpg": ([UNKNOWN], guava)})["products"][0]["draft"])

    def test_a_complete_label_beats_the_code_panel_even_when_the_panel_arrives_first(self):
        for panel in (([JAM], {**FRONT, "category": "Jam"}), ([], {**FRONT, "barcode": JAM})):
            views = [("a.jpg", panel), ("z.jpg", ([], FRONT)), ("b.jpg", ([JAM], {}))]
            for order in (views, views[::-1]):
                with self.subTest(order=order):
                    row, = self.run_(dict(order))["products"]
                    self.assertEqual((row["verdict"], row["till"][0]["id"]), ("linked", "T1"))
                    draft = row["draft"]
                    self.assertEqual(draft["photo"], "z.jpg")
                    self.assertEqual(draft["picture_photos"], ["z.jpg"])
                    self.assertFalse(draft["check_front"])
                    self.assertEqual(draft["photo_sha256"], {n: n for n, _ in views})

    def test_a_barcode_side_alone_is_never_drafted(self):
        """AGE-8150: the back of a chocolate bar was drafted by itself, with the company of the small print as its maker."""
        back = {"name": "Dark Chocolate Bar", "brand": "Acme Sweets", "size": "1 bar"}
        for photos, say in (({"b.jpg": ([JAM], FRONT)}, "linked"), ({"b.jpg": ([JAM], FRONT), "a.jpg": ([JAM], {"brand": FRONT["brand"]})}, "linked"),
                            ({"b.jpg": ([UNKNOWN], back)}, "not on the till"), ({"b.jpg": ([], {**FRONT, "barcode": JAM})}, "linked")):
            with self.subTest(photos=photos):
                row, = self.run_(photos)["products"]
                self.assertEqual((row["verdict"], row["draft"]), (say, None))   # what the till says still counts
                self.assertIn("no draft until a photo shows the front without the barcode", row["why"])

    def test_a_maker_repeated_in_the_name_is_the_same_product(self):
        """AGE-8150: "PineTree / PineTree Pear Tea" in front and "Pinetree / Pear Tea" behind came out as a question and a draft of the back."""
        front, rear = {**FRONT, "name": "LINN'S Boysenberry Preserves"}, ([JAM], FRONT)
        for photos in ({"f.jpg": ([], front), "r.jpg": rear}, {"r.jpg": rear, "x.jpg": ([], {}), "f.jpg": ([], front)}):
            row = self.run_(photos)["products"][0]
            self.assertEqual((sorted(row["photos"]), row["verdict"], row["draft"]["photo"]), (["f.jpg", "r.jpg"], "linked", "f.jpg"))
            self.assertEqual((row["draft"]["maker"], row["draft"]["name"]), ("Linn's", "Boysenberry Preserves"))   # the website shows the maker by itself
        for other in ({**front, "name": "Linn's Fig Preserves"}, {**front, "size": "12 oz"}, {**front, "brand": "Linn"},
                      {**front, "name": "Boysenberry Preserves by Linn's"}, {**front, "name": "Linn's"}):
            with self.subTest(other=other):
                self.assertEqual([r["photos"] for r in self.run_({"f.jpg": ([], other), "r.jpg": rear})["products"]], [["f.jpg"], ["r.jpg"]])
        juice = {"brand": "Pine", "size": "8 oz"}   # only a whole word is the maker
        self.assertEqual(len(self.run_({"1.jpg": ([], {**juice, "name": "Pineapple Juice"}), "2.jpg": ([], {**juice, "name": "Apple Juice"})})["products"]), 2)

    def test_only_equally_complete_views_are_alternatives(self):
        photos = {"b.jpg": ([JAM], FRONT), "a.jpg": ([JAM], {"brand": FRONT["brand"]}), "z.jpg": ([], FRONT), "y.jpg": ([], FRONT)}
        a, = self.run_(photos)["products"]
        b, = self.run_(dict(reversed(list(photos.items()))))["products"]
        self.assertEqual(a["draft"]["picture_photos"], b["draft"]["picture_photos"])
        self.assertEqual(set(a["draft"]["picture_photos"]), {"y.jpg", "z.jpg"})
        self.assertEqual(a["draft"]["photo"], b["draft"]["photo"])

    def test_a_lone_barcode_photo_is_never_joined_to_its_neighbour(self):
        """Its place in the folder is no reason. Only the till can bring the two together, as a question (the test with one till item below)."""
        for code in (UNKNOWN, TEA, "073366118108"):   # not on the till, on two items, on another item
            out = self.run_({"1.jpg": ([], FRONT), "2.jpg": ([code], {})})
            self.assertEqual([(r["photos"], r["verdict"], r["draft"]) for r in out["products"]], [(["1.jpg"], "ask", None), (["2.jpg"], "ask", None)])
            self.assertEqual(out["products"][1]["neighbours"], ["1.jpg"])
            self.assertEqual("The till has this barcode on Jayleaf Arugula" in out["products"][1]["why"], code == "073366118108")
        self.assertNotIn("Old Syrup", self.one(["5901234123457"], {})["why"])   # hidden on the till

    def test_shared_barcode_with_conflicting_sizes_needs_review(self):
        shots = [("front.jpg", ([JAM], FRONT)), ("back.jpg", ([JAM], {**FRONT, "size": "5 oz"}))]
        site = [{"id": "p-4", "name": FRONT["name"], "brand": FRONT["brand"]}]
        for ordered in (shots, shots[::-1]):
            for context in ({}, {"site": site}, {"links": {"p-9": {"cloverId": "T1"}}}):
                photos = dict(ordered)
                with self.subTest(order=list(photos), context=context):
                    row, = self.run_(photos, **context)["products"]
                    self.assertEqual(row["photos"], list(photos))
                    self.assertEqual((row["verdict"], row["size"], row["till"], row["on_site"], row["draft"]), ("ask", None, [], None, None))
                    self.assertIn("10 oz", row["why"])
                    self.assertIn("5 oz", row["why"])

    def test_shared_barcode_with_fluid_and_plain_ounces_needs_review(self):
        fluid = {**FRONT, "size": "10 fl oz"}
        front = {"photo": "front.jpg", "sha": "front", "codes": [JAM], "label": FRONT}
        back = {"photo": "back.jpg", "sha": "back", "codes": [JAM], "label": fluid}
        saved_back = {**back, "label": FRONT, "earlier_label": fluid}
        for panel, reason in ((back, "conflicting package sizes: 10 fl oz / 10 oz"),
                              (saved_back, "the saved label readings may disagree")):
            for looks in ([front, panel], [panel, front]):
                with self.subTest(saved=panel is saved_back, first=looks[0]["photo"]):
                    row, = intake.run(looks, TILL, [], {})["products"]
                    self.assertEqual(row["photos"], [look["photo"] for look in looks])
                    self.assertEqual((row["verdict"], row["till"], row["draft"]), ("ask", [], None), row["why"])
                    self.assertIn(reason, row["why"])

    def test_a_size_in_any_view_has_to_agree(self):
        """Bug: only the chosen view's size was compared, so "Boysenberry preserves 16 oz" on the back went along with a 10 oz front."""
        for back, say in (({"name": "Boysenberry preserves 16 oz"}, "ask"), ({"name": "Boysenberry preserves 16 oz", "brand": "Linn's"}, "ask"),
                          ({"name": "Boysenberry preserves 454 g"}, "ask"), ({"name": "Boysenberry preserves 500 ml"}, "ask"),
                          ({"name": "Boysenberry preserves 10 oz 16 oz"}, "ask"), ({**FRONT, "name": "Boysenberry preserves 16 oz"}, "ask"),
                          ({"name": "Boysenberry preserves 10 oz"}, "linked"), ({"name": "Boysenberry preserves 284 g"}, "linked"),
                          ({**FRONT, "name": "Boysenberry preserves 284 g"}, "linked"), ({"name": "Boysenberry preserves"}, "linked")):
            for photos in ({"1.jpg": ([JAM], FRONT), "2.jpg": ([JAM], back)}, {"1.jpg": ([JAM], back), "2.jpg": ([JAM], FRONT)}):
                with self.subTest(back=back, first=next(iter(photos.values()))[1]):
                    row, = self.run_({**photos, "front.jpg": ([], FRONT)})["products"]
                    self.assertEqual((row["verdict"], bool(row["draft"])), (say, say == "linked"), row["why"])
                    self.assertEqual("conflicting package sizes" in row["why"], say == "ask")
        inline = {"name": "Boysenberry preserves 10 oz", "brand": "Linn's"}
        self.assertEqual(self.run_({"1.jpg": ([JAM], inline), "2.jpg": ([JAM], {"size": "1 pint"})})["products"][0]["verdict"], "ask")
        new = self.one([UNKNOWN], {"brand": "Acme", "name": "Guava 8 oz 12 oz", "size": "8 oz"})      # one view, two sizes, not on the till
        self.assertEqual((new["verdict"], new["draft"]), ("ask", None))

    def test_a_pack_count_in_any_view_has_to_agree_with_the_till(self):
        """The reader keeps count separately; one unit's matching weight does not establish the package."""
        front = {"name": "Milk Chocolate", "brand": "Fir", "size": "6 oz"}
        six = {"count": "6 pack"}
        till = [T("T1", "Fir Milk Chocolate 6 oz", JAM)]
        cases = (
            ([front], "linked", "same barcode"),
            ([{**front, "count": "1"}], "linked", "same barcode"),
            ([{**front, "size": "6 oz (170 g)", "count": "1"}], "linked", "same barcode"),
            ([{**front, "size": "6 x 6 oz"}], "ask", "size can't be compared"),
            ([{**front, "count": "6"}], "ask", "6 to a pack"),
            ([{**front, **six}], "ask", "6 to a pack"),
            ([{**front, "count": "Pack of 6"}], "ask", "6 to a pack"),
            ([{**front, "count": "six pack"}], "ask", "6 to a pack"),
            ([{**front, "count": "6 bars"}], "ask", "6 to a pack"),
            ([{**front, "count": "6 ct."}], "ask", "6 to a pack"),
            ([{**front, "count": "1 box of 6 bars"}], "ask", "pack count is not clear"),
            ([front, six], "ask", "6 to a pack"),
            ([front, {"count": "Pack of 6"}], "ask", "6 to a pack"),
            ([{**front, "count": "1"}, six], "ask", "disagree on how many"),
            ([{**front, "count": "6"}, {"count": "12"}], "ask", "disagree on how many"),
        )
        codes = (JAM, "0" + JAM)
        for panels, expected, why in cases:
            for ordered in (panels, panels[::-1]) if len(panels) > 1 else (panels,):
                with self.subTest(ordered=ordered):
                    looks = []
                    for i, panel in enumerate(ordered):
                        label = intake.OneProductReader.keep(panel, ["pantry"])
                        self.assertEqual(label.get("count"), panel.get("count"))
                        looks.append({"photo": f"{i}.jpg", "sha": str(i), "codes": [codes[i]], "label": label})
                    looks.append({"photo": "front.jpg", "sha": "front", "codes": [], "label": next(x["label"] for x in looks if x["label"].get("name"))})
                    row, = intake.run(looks, till, [], {})["products"]
                    self.assertEqual(row["photos"], [look["photo"] for look in looks])
                    self.assertEqual((row["verdict"], bool(row["draft"])), (expected, expected == "linked"), row["why"])
                    self.assertIn(why, row["why"])

    def test_a_pack_count_needs_an_explicit_till_count(self):
        for name, count, has_till, expected in (("Milk Chocolate 6", "6", True, "ask"),
                                                ("Milk Chocolate 6 Pack", "6", True, "linked"),
                                                ("Milk Chocolate Pack of 6", "six pack", True, "linked"),
                                                ("Milk Chocolate Six Pack", "6 bars", True, "linked"),
                                                ("Milk Chocolate 6 ct.", "Pack of 6", True, "linked"),
                                                ("Milk Chocolate Pack of Six", "6 ct.", True, "linked"),
                                                ("Milk Chocolate Pack of 12", "six pack", True, "ask"),
                                                ("Milk Chocolate Pack of 6", "1", True, "ask"),
                                                ("Milk Chocolate 12 Pack", "6", True, "ask"),
                                                ("Milk Chocolate 6 x 6 oz", "6", True, "linked"),
                                                ("Milk Chocolate", "6 pack", False, "ask")):
            with self.subTest(name=name, count=count, has_till=has_till):
                label = intake.OneProductReader.keep({"name": name, "brand": "Fir", "size": "6 oz", "count": count}, ["pantry"])
                looks = [{"photo": n, "sha": n, "codes": c, "label": label} for n, c in (("front.jpg", []), ("rear.jpg", [JAM]))]
                till = [T("T1", f"Fir {name} 6 oz", JAM)] if has_till else []
                row, = intake.run(looks, till, [], {})["products"]
                self.assertEqual((row["verdict"], bool(row["draft"])), (expected, expected == "linked"), row["why"])

    def test_a_size_of_nothing_never_links_or_drafts(self):
        """Bug: "0 oz" agreed with "1 g" by the rounding allowance, and a zero size still made a draft."""
        def row(size, till_size=None, name="Sage"):
            till = [] if till_size is None else [T("T1", "Pine Sage " + till_size, JAM)]
            label = {"name": name, "brand": "Pine", "size": size}
            got, = intake.run([{"photo": n, "sha": n, "codes": c, "label": label} for n, c in (("front.jpg", []), ("rear.jpg", [JAM]))], till, [], {})["products"]
            return got

        for size, till_size, name in (("0 oz", "1 g", "Sage"), ("0 fl oz", "1 ml", "Sage"), ("1 g", "0 oz", "Sage"), ("0 ml", "0 ml", "Sage"),
                                      ("0.00 kg", "0 kg", "Sage"), ("1 g", "1 g", "Sage 0 oz"), ("3 g", "0/3 g", "Sage"),
                                      ("0 oz", None, "Sage"), ("Net wt. 0.0 oz", None, "Sage"), ("0,0 ml", None, "Sage"), ("0 mg", None, "Sage"),
                                      ("0/3 g", None, "Sage"), ("0 0/3 lb", None, "Sage"), ("1/0 oz", None, "Sage"), ("1 1/0 lb", None, "Sage")):
            with self.subTest(size=size, till=till_size, name=name):
                got = row(size, till_size, name)
                self.assertEqual((got["verdict"], got["draft"]), ("ask", None), got["why"])
        for size, till_size, say in (("16 oz", "1 lb", "linked"), ("0.035 oz", "1 g", "linked"), (".5 fl oz", "15 ml", "linked"),
                                     ("1,000 g", "1 kg", "linked"), ("10 oz", "10 oz", "linked"), ("0,5 kg", None, "not on the till"),
                                     ("1/2 lb", None, "not on the till"), ("1 0/3 lb", None, "not on the till"),
                                     ("0 1/3 lb", None, "not on the till"), ("wt.0.5 oz", None, "not on the till")):
            with self.subTest(size=size, till=till_size):
                got = row(size, till_size)
                self.assertEqual((got["verdict"], bool(got["draft"])), (say, True), got["why"])

    def test_a_front_and_a_barcode_side_of_one_till_item_are_one_question(self):
        """AGE-8149: the back often shows only the barcode. Each such product came out as two questions that did not name each other."""
        till = [T("T1", "Linns Boysenberry Preserves 10 oz", JAM), T("T2", "Linns Plum Preserves 10 oz", TEA)]
        front = {"name": "Boysenberry Preserves", "brand": "Linns", "size": "10 oz"}

        def rows(*photos, till=till):
            looks = [{"photo": n, "sha": n, "codes": codes, "label": label} for n, codes, label in photos]
            return intake.run(looks, till, [], {})["products"]

        for back in ({}, {"brand": "Linns"}, {"name": "Linns"}, {"brand": "Linns", "name": "Boysenberry Preserves"}, {"size": "10 oz"}):
            pair = ("f.jpg", [], front), ("b.jpg", [JAM], back)
            for photos in (pair, pair[::-1], (pair[1], ("x.jpg", [TEA], {}), pair[0])):
                with self.subTest(back=back, order=[p[0] for p in photos]):
                    row, *rest = rows(*photos)
                    self.assertEqual((sorted(row["photos"]), row["verdict"], [t["id"] for t in row["till"]], row["draft"], row["name"], row["neighbours"]),
                                     (["b.jpg", "f.jpg"], "ask", ["T1"], None, "Boysenberry Preserves", []))
                    self.assertIn("same product?", row["why"])
                    self.assertEqual([r["photos"] for r in rest], [["x.jpg"]] * (len(photos) - 2))

        def apart(*photos, **kw):
            got = rows(*photos, **kw)
            self.assertEqual([len(r["photos"]) for r in got], [1] * len(photos))
            self.assertEqual({(r["verdict"], r["draft"]) for r in got}, {("ask", None)})
        f, b = ("f.jpg", [], front), ("b.jpg", [JAM], {})
        apart(f, ("b.jpg", [TEA], {}))                                              # the barcode of another item
        apart(f, ("b.jpg", [UNKNOWN], {}))                                          # not on the till
        apart(f, ("b.jpg", [JAM], {"brand": "Other Maker"}))                        # the back names another maker
        apart(f, ("b.jpg", [JAM], {"size": "12 oz"}))                               # or another size
        apart(("f.jpg", [], {**front, "size": "12 oz"}), b)                         # the front is another size
        apart(("f.jpg", [], {**front, "size": None}), b)                            # or shows none
        apart(("f.jpg", [], {**front, "barcode": "036000291453"}), b)               # its own barcode was misread
        apart(f, b, till=[*till, T("T3", "Linns Boysenberry Preserves 10 oz")])     # two till items with that name
        apart(f, b, till=[*till, T("T3", "Linns Fig Preserves 10 oz", JAM)])        # or with that barcode
        apart(f, b, till=[T("T1", "Linns Boysenberry Preserves 10 oz", JAM, hidden=True)])
        apart(f, ("g.jpg", [], {**front, "size": "10oz"}), b)                       # two fronts whose labels were read differently
        alone, linked = rows(f, ("b.jpg", [JAM], {**front, "size": "10oz"}))        # a barcode side with a whole label links by itself, as before
        self.assertEqual((alone["photos"], alone["verdict"], linked["photos"], linked["verdict"]), (["f.jpg"], "ask", ["b.jpg"], "linked"))

    def test_a_front_that_fits_the_scanned_till_item_best_is_asked_with_its_barcode_side(self):
        """AGE-8149: a shop's own till names are short, and a back names the company. 13 products of a real batch came out as two questions each."""
        till = [T("T1", "Linns Strawberry Preserves 10oz", JAM), T("T2", "Linns Plum Preserves 10oz", TEA), T("T3", "Linns Plum Preserves 18oz")]
        front = {"name": "California Strawberry Preserves", "brand": "Linn's", "size": "10 oz. (283g)"}
        back = {"name": "Strawberry Jam", "brand": "Linn's Fruit Bin, Inc.", "size": None}

        def rows(*photos, till=till, links=None, site=()):
            looks = [{"photo": n, "sha": n, "codes": codes, "label": label} for n, codes, label in photos]
            return intake.run(looks, till, list(site), links or {})["products"]

        f, b, other = ("f.jpg", [], front), ("b.jpg", [JAM], back), ("x.jpg", [TEA], {})
        for photos in ((f, b), (b, f), (b, other, f)):   # any order, and never by the place in the folder
            with self.subTest(order=[p[0] for p in photos]):
                row, *rest = rows(*photos)
                self.assertEqual((sorted(row["photos"]), row["verdict"], [t["id"] for t in row["till"]], row["draft"], row["on_site"], row["name"]),
                                 (["b.jpg", "f.jpg"], "ask", ["T1"], None, None, "California Strawberry Preserves"))
                for said in ("same product?", "Linn's California Strawberry Preserves", "Linns Strawberry Preserves 10oz"):
                    self.assertIn(said, row["why"])
                self.assertEqual([r["photos"] for r in rest], [["x.jpg"]] * (len(photos) - 2))

        def apart(*photos, **kw):
            got = rows(*photos, **kw)
            self.assertEqual([len(r["photos"]) for r in got], [1] * len(photos), [r["why"] for r in got])
            self.assertEqual({(r["verdict"], r["draft"]) for r in got}, {("ask", None)})
        apart(f, ("b.jpg", [TEA], {}))                                                     # the barcode of another item
        apart(f, ("b.jpg", [JAM], {**back, "brand": "Other Maker"}))                       # the back names another maker
        apart(f, ("b.jpg", [JAM], {**back, "name": "Plum Jam"}))                           # or another product
        apart(f, ("b.jpg", [JAM], {**back, "size": "18 oz"}))                              # or another size
        apart(("f.jpg", [], {**front, "size": "18 oz"}), b)                                # the front is another size
        apart(("f.jpg", [], {**front, "brand": "Cal Poly"}), b)                            # or another maker's
        apart(("f.jpg", [], {**front, "brand": None}), b)                                  # or shows none
        apart(("f.jpg", [], {**front, "brand": "Cal Poly"}), ("b.jpg", [JAM], {}))         # the same when the back says nothing
        apart(("f.jpg", [], {**front, "name": "Olive Oil"}), ("b.jpg", [JAM], {}), till=till[:1])   # only the maker is the same
        apart(f, b, till=[T("T1", "Linns Strawberry Preserves 10oz", JAM, hidden=True)])
        apart(("f.jpg", [], {**front, "name": "Preserves"}), b)                            # it fits three till items the same
        apart(f, b, till=[*till, T("T4", "Linns California Strawberry Preserves")])        # another till item fits it better
        apart(f, b, till=[*till, T("T4", "Linns Strawberry Preserves Seedless 10oz")][1:] + [T("T1", "Linns Preserves 10oz", JAM)])
        apart(f, ("g.jpg", [], {**front, "name": "Strawberry Preserves Homestyle"}), b)    # two fronts fit it

    def test_a_barcode_of_zeros_is_no_barcode(self):
        for zeros in ("00000000", "000000000000", "0000000000000", "00000000000000"):
            self.assertFalse(intake.check_digit(zeros))
            got = intake.run([{"photo": "a", "sha": "a", "codes": [zeros], "label": FRONT}], [T("T1", "Linns Boysenberry Preserves 10 Oz", zeros)], [], {})["products"][0]
            self.assertEqual((got["verdict"], got["barcode"], got["draft"]), ("ask", [], None))

    def test_one_barcode_on_two_different_products_is_a_question(self):
        """Bug: the second product went into the first one's row and was linked with it."""
        other = {"name": "Plum chutney", "brand": "Test Maker", "size": "10 oz"}
        for photos in ({"1.jpg": ([JAM], FRONT), "2.jpg": ([JAM], other)}, {"1.jpg": ([JAM], other), "2.jpg": ([JAM], FRONT)}):
            row, = self.run_(photos)["products"]
            self.assertEqual((row["photos"], row["verdict"], row["till"], row["draft"]), (["1.jpg", "2.jpg"], "ask", [], None))
            self.assertIn("different products", row["why"])
            self.assertIn("Plum chutney", row["why"])
        for one, two in (("Honey sauce", "Molasses sauce"), ("Milk chocolate", "Chocolate milk")):
            row, = self.run_({"1.jpg": ([JAM], {**FRONT, "name": one}), "2.jpg": ([JAM], {**FRONT, "name": two})})["products"]
            self.assertIn("different products", row["why"])
        row, = self.run_({"1.jpg": ([JAM], FRONT), "2.jpg": ([JAM], {**FRONT, "brand": "Birchtree"})})["products"]
        self.assertIn("different products", row["why"])
        for other in ({"name": "Preserves", "brand": "Linn's"}, {"name": "Hot boysenberry preserves"}, {"brand": "Test Maker"}):
            self.assertIn("different products", self.run_({"1.jpg": ([JAM], FRONT), "2.jpg": ([JAM], other)})["products"][0]["why"], other)
        for back in ({"name": "Linn's Boysenberry Preserves"}, {"brand": "LINN’S"}, {}):     # the back of the same jar
            self.assertEqual(self.run_({"1.jpg": ([JAM], FRONT), "2.jpg": ([JAM], back)})["products"][0]["verdict"], "linked", back)

    def test_the_same_words_in_another_order_are_a_question(self):
        # Bugs: two photos of one pancake mix made two drafts (rehearsal); then sorted words joined different products (review of #860).
        mix = {"name": "Complete Pancake & Waffle Mix", "brand": "Pearl", "size": "32 oz"}
        cases = [(mix, {**mix, "name": "Pancake & Waffle Mix, Complete"}),
                 ({**mix, "name": "Chocolate milk"}, {**mix, "name": "Milk chocolate"}),
                 ({**mix, "size": "12 x 6 oz"}, {**mix, "size": "6 x 12 oz"})]
        for one, two in cases:
            out = self.run_({"1.jpg": ([], one), "2.jpg": ([], two)})["products"]
            self.assertEqual([(r["photos"], r["verdict"], r["draft"]) for r in out], [(["1.jpg"], "ask", None), (["2.jpg"], "ask", None)], two)
            self.assertIn("one product, or two", out[0]["why"])
            self.assertEqual(out[1]["neighbours"], ["1.jpg"])
            out = self.run_({"1.jpg": ([JAM], one), "2.jpg": ([UNKNOWN], two)})["products"]   # two barcodes: two products, nothing lent
            self.assertEqual([r["barcode"] for r in out], [[JAM.lstrip("0")], [UNKNOWN]])

    def test_the_same_name_in_another_size_is_another_product(self):
        self.assertEqual(len(self.run_({"1.jpg": ([], FRONT), "2.jpg": ([], {**FRONT, "size": "5 oz"})})["products"]), 2)

    def test_a_size_nobody_could_read_joins_nothing(self):
        # Bug (review of #860): two missing sizes counted as the same size, so two pack sizes became one product.
        bare = {k: v for k, v in FRONT.items() if k != "size"}
        for one, two in ((bare, bare), (FRONT, bare), (bare, FRONT)):
            out = self.run_({"1.jpg": ([], one), "2.jpg": ([], two)})["products"]
            self.assertEqual([r["photos"] for r in out], [["1.jpg"], ["2.jpg"]])
            self.assertEqual([(r["verdict"], r["draft"]) for r in out], [("ask", None)] * 2)
            self.assertIn("one product, or two", out[0]["why"])
            self.assertEqual(out[0]["neighbours"], ["2.jpg"])
        out = self.run_({"1.jpg": ([JAM], bare), "2.jpg": ([UNKNOWN], bare)})["products"]                      # two barcodes: never lent to each other
        self.assertEqual([(r["verdict"], r["barcode"], bool(r["draft"])) for r in out], [("ask", [JAM.lstrip("0")], False), ("ask", [UNKNOWN], False)])
        self.assertIn("size", out[0]["why"])

    def test_questions_instead_of_guesses(self):
        for codes, label, why in [([TEA], {"name": "Green tea", "brand": "X"}, "more than one item"),
                                  (["073366118108"], {"name": "Wild rocket", "brand": "Boca Roots"}, "do not agree"),
                                  (["5901234123457"], {"name": "Old syrup", "brand": "X"}, "hidden"),
                                  ([JAM, UNKNOWN], FRONT, "more than one barcode"), ([JAM], {}, "not readable"), ([], FRONT, "names are close"),
                                  ([UNKNOWN], FRONT, "names are close"), ([], {"name": "Dragonfruit", "brand": "Zed"}, "barcode side is needed")]:
            with self.subTest(why):
                row = self.one(codes, label)
                self.assertEqual(row["verdict"], "ask")
                self.assertIn(why, row["why"])

    def test_a_brand_alone_on_the_back_is_not_a_product(self):
        # Bug (rehearsal on 20 shop photos): the back of a bouillon jar became a second product named after its brand.
        out = self.run_({"front.jpg": ([], {"name": "Chicken Base", "brand": "Better Than Bouillon"}), "back.jpg": ([UNKNOWN], {"name": "Better than bouillon"})})
        back = out["products"][1]
        self.assertEqual((back["verdict"], back["draft"], back["neighbours"]), ("ask", None, ["front.jpg"]))
        self.assertIn("name is not readable", back["why"])

    def test_suggestions_share_more_than_the_brand_when_they_can(self):
        till = [T(str(i), n) for i, n in enumerate(("Cal Poly Hickory Bbq Sauce", "Cal Poly Chocolate", "Cal Poly Mustard", "Plain Bbq Sauce", "Organic Hickory"))]
        names = lambda label: [t.name for t in intake.candidates(label, till)]  # noqa: E731
        self.assertEqual(names({"name": "Sweet Hickory BBQ Sauce", "brand": "Cal Poly"}), ["Cal Poly Hickory Bbq Sauce"])
        self.assertEqual(names({"name": "Olive Oil", "brand": "Cal Poly"}), ["Cal Poly Chocolate", "Cal Poly Mustard", "Cal Poly Hickory Bbq Sauce"])

    def test_not_on_the_till_needs_a_readable_barcode(self):
        self.assertEqual(self.one([UNKNOWN], {"name": "Dragonfruit", "brand": "Zed"})["verdict"], "not on the till")

    def test_a_misread_barcode_does_not_count(self):
        self.assertEqual(self.one([JAM[:-1] + "9"], FRONT)["barcode"], [])
        self.assertEqual(self.one([], {**FRONT, "barcode": JAM})["verdict"], "linked")

    def test_a_shelf_photo_with_several_products_is_reported_not_split(self):
        out = self.run_({"shelf.jpg": ([JAM], {**FRONT, "several": True}), "1.jpg": ([], FRONT)})
        self.assertEqual([r["photos"] for r in out["products"]], [["1.jpg"]])          # its barcode is not lent to the front photo either
        self.assertEqual(out["products"][0]["barcode"], [])
        self.assertIn("one photo per product", out["unusable"][0]["why"])

    def test_the_same_picture_twice_counts_once(self):
        looks = [{"photo": n, "sha": "s", "codes": [], "label": FRONT} for n in ("a.jpg", "b.jpg")]
        out = intake.run(looks, TILL, [], {})
        self.assertEqual((len(out["products"]), out["unusable"]), (1, [{"photo": "b.jpg", "why": "the same picture as a.jpg"}]))

    def test_already_listed_products_get_no_second_draft(self):
        row = self.one([JAM], FRONT, links={"p-9": {"cloverId": "T1"}})
        self.assertEqual((row["on_site"], row["draft"]), ("p-9", None))
        row = self.one([], FRONT, site=[{"id": "p-4", "name": "Boysenberry Preserves", "brand": "Linn's"}])
        self.assertEqual((row["on_site"], row["draft"]), ("p-4", None))

    def test_a_website_name_cannot_overrule_the_till_or_break_a_tie(self):
        looks = [{"photo": "jar.jpg", "sha": "jar", "codes": [JAM], "label": FRONT}]
        till = [TILL[0], T("large", "Linns Boysenberry Preserves 16 Oz", UNKNOWN)]
        first = {"id": "a", "name": "Boysenberry Preserves", "displayBrand": "Linn's"}
        second = {"id": "b", "name": FRONT["name"], "brand": FRONT["brand"]}
        cases = (
            ([first], {"a": "large"}, None),
            ([first], {"a": "missing"}, None),
            ([first, second], {}, None),
            ([first, second], {"a": "large"}, None),
            ([first, second], {"a": "T1", "b": "T1"}, None),
            ([first, second], {"a": "large", "b": "T1"}, "b"),
            ([first], {}, "a"),
        )
        for site, targets, expected in cases:
            for order in (1, -1):
                with self.subTest(targets=targets, order=order, names=len(site)):
                    links = {pid: {"cloverId": targets[pid]} for pid in list(targets)[::order]}
                    report = intake.run(looks, till[::order], site[::order], links)
                    row, = report["products"]
                    self.assertEqual(row["till"], [{"id": "T1", "name": TILL[0].name}])
                    self.assertEqual((row["on_site"], row["draft"]), (expected, None))
                    self.assertEqual(row["verdict"], "linked" if expected else "ask")
                    page = intake.page(report, looks, datetime(2026, 12, 26))
                    self.assertEqual("Already on the website" in page, bool(expected))
                    if not expected:
                        self.assertIn("website", row["why"])
                        self.assertIn("<h2>Questions: 1</h2>", page)
                        self.assertIn("Till: " + TILL[0].name, page)
                        self.assertNotIn("Draft:", page)

    def test_a_stored_website_link_does_not_confirm_an_unverified_pack(self):
        site = [{"id": "a", "brand": FRONT["brand"], "name": FRONT["name"]}]
        row = self.one([JAM], {**FRONT, "count": "6 pack"}, site=site, links={"a": {"cloverId": "T1"}})
        self.assertEqual((row["verdict"], row["on_site"], row["draft"]), ("ask", None, None))
        self.assertIn("6 to a pack", row["why"])
        self.assertIn("website", row["why"])
        self.assertEqual(row["till"][0]["id"], "T1")

    def test_a_product_that_may_be_listed_under_a_longer_name_is_asked_not_drafted(self):
        site = [{"id": "p-1", "name": "True Boysenberry Preserves Jar", "brand": "Linn's"}, {"id": "p-2", "name": "Blueberry Preserves", "brand": "Linn's"}]
        row = self.one([JAM], FRONT, site=site)
        self.assertEqual((row["draft"], [p["id"] for p in row["maybe_on_site"]]), (None, ["p-1"]))

    def test_a_draft_uses_the_makers_name_on_the_site_and_flags_claims(self):
        def draft_of(label, **kw):
            return self.run_({"front.jpg": ([], label), "rear.jpg": ([JAM], label)}, **kw)["products"][0]["draft"]
        draft = draft_of({**FRONT, "brand": "LINN'S", "printed_claims": ["organic"]}, makers=["Linn's"])
        self.assertEqual((draft["name"], draft["maker"], draft["maker_known"], draft["check"]), ("Boysenberry Preserves", "Linn's", True, ["organic"]))
        self.assertFalse(draft_of(FRONT)["maker_known"])

    def test_the_page_escapes_label_text(self):
        looks = [{"photo": "a.jpg", "sha": "a", "codes": [], "label": {"name": "<script>x</script>", "brand": "B"}, "thumb": "AA=="}]
        text = intake.page(intake.run(looks, TILL, [], {}), looks, datetime(2026, 12, 22, 9, 5))
        self.assertNotIn("<script>", text)
        self.assertIn("Questions: 1", text)


class Reader:
    def __init__(self, label, error=None):
        self.label, self.last_error, self.seen = label, error, []

    def read(self, data, categories):
        self.seen.append(data)
        return self.label


class LookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        settled = mock.patch.object(intake, "SETTLED", 0)   # the photos here are made a moment ago
        settled.start()
        self.addCleanup(settled.stop)

    def photo(self, name="IMG_1.jpg"):
        exif = Image.Exif()
        exif[0x0112], exif[0x010F] = 6, "SecretPhone"                                      # lying on its side; the phone's maker
        exif.get_ifd(0x8825)[1] = "N"                                                      # GPS
        Image.new("RGB", (60, 40), "red").save(self.dir / name, exif=exif)
        return self.dir / name

    def look(self, path, reads, reader):
        return intake.look(path, path.name, reads, reader, ("general",), scanner=lambda im: [JAM])

    def test_the_reader_gets_an_upright_copy_without_metadata(self):
        path, reader = self.photo(), Reader(FRONT)
        self.assertIn(b"SecretPhone", path.read_bytes())
        self.look(path, {}, reader)
        self.assertNotIn(b"SecretPhone", reader.seen[0])
        self.assertNotIn(b"Exif", reader.seen[0])
        copy = self.dir / "copy.jpg"
        copy.write_bytes(reader.seen[0])
        with Image.open(copy) as im:
            self.assertEqual((im.size, len(im.getexif())), ((40, 60), 0))

    def test_a_read_photo_is_not_read_again_but_a_failed_one_is(self):
        path, reads = self.photo(), {}
        self.assertIn("asks again", self.look(path, reads, Reader({}, "timeout"))["why"])
        self.assertEqual(reads, {})
        good = Reader(FRONT)
        first = self.look(path, reads, good)
        self.assertEqual(self.look(path, json.loads(json.dumps(reads)), good), first)
        self.assertEqual(len(good.seen), 1)

    def test_bad_identity_on_first_read_or_resume_never_blocks_the_other_picture(self):
        a, b = self.photo("bad.jpg"), self.dir / "good.png"
        Image.new("RGB", (60, 40), "green").save(b)
        a_sha, b_sha = (hashlib.sha256(p.read_bytes()).hexdigest() for p in (a, b))
        photos = [(p, p.name) for p in (a, b)]
        kept = self.dir / "reads"
        kept.mkdir()
        (kept / f"{b_sha}.json").write_text(json.dumps({"codes": [UNKNOWN], "label": {"name": "Pears", "brand": "Grove", "size": "16 oz"}}))
        for field, value in (("name", "12 oz"), ("name", "12 ounces"), ("brand", "8 fluid ounces"),
                             ("name", "GMO‑free Honey"), ("brand", "No pesticides"), ("brand", "unknown")):
            raw = {**FRONT, field: value, "category": "pantry"}
            for cached in (False, True):
                with self.subTest(field=field, value=value, cached=cached):
                    path = kept / f"{a_sha}.json"
                    saved = json.dumps({"label": raw, "codes": [JAM]}, indent=2).encode()
                    if cached:
                        path.write_bytes(saved)
                    reads = intake.kept_reads(self.dir)
                    scanner = mock.Mock(return_value=[JAM])
                    response = {"done": True, "message": {"content": json.dumps(raw)}}
                    transport = mock.Mock(return_value=(200, json.dumps(response).encode()))
                    reader = intake.OneProductReader("http://127.0.0.1:1", "fixture", transport=transport)
                    persist = mock.Mock()
                    looks = intake.look_all(photos, reads, reader, ("pantry",), persist, mock.Mock(), scanner=scanner)
                    self.assertEqual((transport.call_count, scanner.call_count, persist.call_count), (0, 0, 0) if cached else (1, 1, 1))
                    if cached:
                        self.assertEqual(path.read_bytes(), saved)
                        self.assertEqual(reads[a_sha]["label"], raw)
                        path.unlink()  # only the synthetic receipt; the next case starts with a fresh read
                    self.assertNotIn(field, looks[0]["label"])
                    self.assertEqual(looks[0]["label"]["size"], FRONT["size"])
                    self.assertEqual(looks[0]["label"]["category"], "pantry")
                    self.assertFalse(any("waits" in look for look in looks))
                    site = [{"id": "unbranded", "name": FRONT["name"]}]
                    report = intake.run(looks, TILL, site, {})
                    bad, good = report["products"]
                    self.assertEqual((bad["verdict"], bad["draft"], bad["on_site"]), ("ask", None, None))
                    self.assertEqual((good["name"], good["photos"], good["verdict"]), ("Pears", [b.name], "not on the till"))
                    self.assertNotIn("Draft: None", intake.page(report, looks, datetime(2026, 12, 26)))

    def test_a_removed_saved_name_cannot_turn_a_shared_barcode_conflict_into_a_match(self):
        bad, good = self.photo("bad.jpg"), self.dir / "good.png"
        Image.new("RGB", (60, 40), "blue").save(good)
        printed = [f"Label line {i}" for i in range(24)] + ["Certified " + "x" * 420]
        older = {**FRONT, "name": "GMO‑free Fig Jam", "features": ["No pesticides"], "printed_claims": ["No pesticides", *printed]}
        reads = {hashlib.sha256(p.read_bytes()).hexdigest(): {"codes": [JAM], "label": label}
                 for p, label in ((bad, older), (good, FRONT))}
        looks = [self.look(p, reads, None) for p in (bad, good)]
        self.assertEqual(looks[0]["label"]["printed_claims"], ["GMO‑free Fig Jam", "No pesticides", *printed])
        self.assertNotIn("features", looks[0]["label"])
        row, = intake.run(looks, TILL, [], {})["products"]
        self.assertEqual(row["photos"], [bad.name, good.name])
        self.assertEqual((row["verdict"], row["draft"]), ("ask", None))

    def test_a_file_that_is_still_being_copied_waits(self):
        path, reader = self.photo(), Reader(FRONT)
        with mock.patch.object(intake, "SETTLED", 60):
            self.assertEqual(self.look(path, {}, reader)["waits"], "copy")
            os.utime(path, (1_600_000_000, 1_600_000_000))      # scp -p, rsync, Finder: a file from today with the photo's own old date
            self.assertEqual(self.look(path, {}, reader)["waits"], "copy")
        self.assertEqual(reader.seen, [])
        self.assertNotIn("waits", self.look(path, {}, reader))

    def test_a_reader_that_is_down_is_asked_five_times_not_five_hundred(self):
        photos = []
        for i in range(12):
            Image.new("RGB", (60, 40), (20 * i, 0, 0)).save(self.dir / f"{i}.png")
            photos.append((self.dir / f"{i}.png", f"{i}.png"))
        reads, saved, told, down = {}, [], [], Reader({}, "timeout")
        go = lambda reader: intake.look_all(photos, reads, reader, ("general",), saved.append, lambda *n: told.append(n), lambda im: [])  # noqa: E731
        self.assertEqual({x["waits"] for x in go(down)}, {"reader"})
        self.assertEqual((len(down.seen), told[-1], saved), (intake.GIVE_UP, (12, 12), []))
        good = Reader(FRONT)   # the next run goes on; the one after that has nothing left to ask
        self.assertFalse([x for x in go(good) if "waits" in x])
        self.assertEqual((len(good.seen), len(saved), told[-1]), (12, 12, (12, 0)))
        go(good)
        self.assertEqual((len(good.seen), len(saved)), (12, 12))

    def test_a_burst_of_one_product_is_one_product_and_other_flavours_are_not(self):
        scene = lambda: Image.effect_noise((7, 7), 120).resize((400, 400), Image.Resampling.BICUBIC).convert("RGB")   # soft light and dark areas  # noqa: E731
        im = scene()
        shifted = Image.new("RGB", im.size)
        shifted.paste(im, (1, 1))
        one, two = intake.face(im), intake.face(shifted)
        self.assertEqual(intake.face(im), one)
        mixed = {**FRONT, "name": "Preserves, boysenberry"}   # the reader gave the words in another order

        def rows(b_label, b_face=two, codes=([], [])):
            looks = [{"photo": n, "sha": n, "codes": c, "label": v, "face": f} for n, c, v, f in (("1.jpg", codes[0], FRONT, one), ("2.jpg", codes[1], b_label, b_face))]
            return [r["photos"] for r in intake.run(looks, TILL, [], {})["products"]]
        together, apart = [["1.jpg", "2.jpg"]], [["1.jpg"], ["2.jpg"]]
        self.assertEqual(rows(mixed), together)
        self.assertEqual(rows({**mixed, "size": None}), together)
        self.assertEqual(rows(mixed, intake.face(scene())), apart)   # another picture
        self.assertEqual(rows({**FRONT, "name": "Blueberry preserves"}), apart)                 # same shelf spot, other flavour
        self.assertEqual(rows({**mixed, "size": "5 oz"}), apart)
        self.assertEqual(rows({}), apart)                                                        # nothing read: asked, not guessed
        self.assertEqual(rows(mixed, codes=([JAM], [UNKNOWN])), apart)

    def test_a_run_of_shots_never_bridges_two_sizes_or_two_barcodes(self):
        same = f"{0:064x}"

        def rows(*shots):
            looks = [{"photo": f"{i}.jpg", "sha": str(i), "codes": codes, "label": {**FRONT, "name": name, "size": size}, "face": f}
                     for i, (size, codes, name, f) in enumerate(shots)]
            return [[p[0] for p in r["photos"]] for r in intake.run(looks, TILL, [], {})["products"]]
        a, b, far = "Boysenberry preserves", "Preserves, boysenberry", "f" * 64
        self.assertEqual(rows(("8 oz", [], a, same), (None, [], b, same), (None, [], a, same)), [["0", "1", "2"]])
        self.assertEqual(rows(("8 oz", [], a, same), (None, [], b, same), ("16 oz", [], a, same)), [["0"], ["1"], ["2"]])           # 1 could be either
        self.assertEqual(rows((None, [JAM], a, same), (None, [], b, same), (None, [UNKNOWN], a, same)), [["0"], ["1"], ["2"]])
        self.assertEqual(rows((None, [], a, same), ("8 oz", [], "Fig jam", far), (None, [], b, same)), [["0"], ["1"], ["2"]])         # not one after the other
        # 0 and 3 are one product by barcode; 3 brings its size along, so the 16 oz shot next to 0 stays out
        self.assertEqual(rows((None, [JAM], a, same), ("16 oz", [], b, same), ("9 oz", [], "Fig jam", far), ("8 oz", [JAM], a, far)), [["0", "3"], ["1"], ["2"]])
        # 0 and 3 are one row by their words but show two barcodes, which is a question; the shot next to 0 stays out of it
        self.assertEqual(rows(("8 oz", [JAM], a, same), (None, [], b, same), ("9 oz", [], "Fig jam", far), ("8 oz", [UNKNOWN], a, far)), [["0", "3"], ["1"], ["2"]])

    def test_a_photo_that_is_not_usable_ends_a_run_of_shots(self):
        shot = lambda n, name: {"photo": n, "sha": n, "codes": [], "label": {**FRONT, "name": name, "size": None}, "face": "0" * 64}  # noqa: E731
        a, c = shot("1.jpg", "Boysenberry preserves"), shot("3.jpg", "Preserves, boysenberry")
        shelf = {**shot("2.jpg", "Shelf"), "label": {"several": True}}
        between = {"nothing": [], "waits": [{"photo": "2.jpg", "why": "still being copied", "waits": "copy"}],
                   "does not open": [{"photo": "2.jpg", "why": "the file does not open"}], "a shelf": [shelf], "a copy": [{**a, "photo": "2.jpg"}]}
        got = {k: [r["photos"] for r in intake.run([a, *b, c], TILL, [], {})["products"]] for k, b in between.items()}
        self.assertEqual(got.pop("nothing"), [["1.jpg", "3.jpg"]])
        self.assertEqual(got, dict.fromkeys(got, [["1.jpg"], ["3.jpg"]]))

    def test_readings_of_the_earlier_version_are_taken_over_once(self):
        work = self.dir / "work"
        work.mkdir()
        (work / "reads.json").write_text(json.dumps({"aa": {"label": {"name": "old"}}, "bb": {"label": {"name": "old"}}}))
        (work / "reads").mkdir()
        (work / "reads" / "bb.json").write_text(json.dumps({"label": {"name": "newer"}}))
        for _ in range(2):
            got = intake.kept_reads(work)
            self.assertEqual({k: v["label"]["name"] for k, v in got.items()}, {"aa": "old", "bb": "newer"})      # a newer reading is not replaced
        self.assertEqual((work / "reads" / "aa.json").stat().st_mode & 0o777, 0o600)
        self.assertTrue((work / "reads.json").exists())
        self.assertEqual(intake.kept_reads(self.dir), {})
        path, reader = self.photo(), Reader(FRONT)                                                                # and the reader is not asked for them
        sha = intake.hashlib.sha256(path.read_bytes()).hexdigest()
        self.look(path, {sha: {"codes": [], "label": FRONT}}, reader)
        self.assertEqual(reader.seen, [])

    def test_iphone_photos_open_when_the_addon_is_there(self):
        addon = mock.Mock()
        with mock.patch.dict("sys.modules", {"pillow_heif": addon}):
            self.assertTrue(intake.open_heic())
        addon.register_heif_opener.assert_called_once_with()
        with mock.patch.dict("sys.modules", {"pillow_heif": None}):   # not installed
            self.assertFalse(intake.open_heic())

    def test_files_that_do_not_open_are_reported(self):
        bad = self.dir / "a.heic"
        bad.write_bytes(b"x")
        out = intake.run([self.look(bad, {}, Reader({}))], TILL, [], {})
        self.assertIn("JPEG", out["unusable"][0]["why"])

    def test_one_disappearing_photo_or_broken_saved_reading_does_not_lose_the_rest(self):
        bad, good = self.photo("bad.jpg"), self.photo("good.jpg")
        Image.new("RGB", (60, 40), "green").save(good)
        kept = self.dir / "reads"
        kept.mkdir()
        saved = kept / (intake.hashlib.sha256(bad.read_bytes()).hexdigest() + ".json")
        saved.write_text('{"partial":')
        photos = [(p, p.name) for p in (bad, self.dir / "gone.jpg", good)]
        reader = Reader(FRONT)
        reads = intake.kept_reads(self.dir)
        looks = intake.look_all(photos, reads, reader, (), lambda _: None, lambda *_: None, scanner=lambda im: [JAM])
        self.assertIn("saved reading", looks[0]["why"])
        self.assertIn("file", looks[1]["why"])
        self.assertEqual(looks[2]["sha"], intake.hashlib.sha256(good.read_bytes()).hexdigest())
        self.assertEqual(len(reader.seen), 1)
        self.assertEqual(saved.read_text(), '{"partial":')

    def test_malformed_saved_claims_never_abort_the_private_page(self):
        a, b = self.photo("a.jpg"), self.photo("b.jpg")
        Image.new("RGB", (60, 40), "blue").save(b)
        reader = Reader(FRONT)
        for claims in ([None], "one", {"one": True}):
            with self.subTest(claims=claims):
                reads = {intake.hashlib.sha256(a.read_bytes()).hexdigest(): {"codes": [JAM], "label": {**FRONT, "printed_claims": claims}}}
                looks = [self.look(p, reads, reader) for p in (a, b)]
                report = intake.run(looks, TILL, [], {})
                page = intake.page(report, looks, datetime.now())
                self.assertIn("saved reading", page)
                self.assertEqual([p["photos"] for p in report["products"]], [["b.jpg"]])
                self.assertEqual(report["products"][0]["verdict"], "linked")
        self.assertEqual(len(reader.seen), 3)

    def test_bad_legacy_store_preserves_per_photo_reads_and_holds_unknowns_without_reasking(self):
        known, other = self.photo("known.jpg"), self.photo("other.jpg")
        Image.new("RGB", (60, 40), "blue").save(other)
        key = intake.hashlib.sha256(known.read_bytes()).hexdigest()
        (self.dir / "reads").mkdir()
        saved = self.dir / "reads" / f"{key}.json"
        record = json.dumps({"codes": [JAM], "label": FRONT})
        saved.write_text(record)
        reader = Reader(FRONT)
        legacy = self.dir / "reads.json"
        for damaged in ('{"unfinished":', '[]'):
            with self.subTest(damaged=damaged):
                legacy.write_text(damaged)
                reads = intake.kept_reads(self.dir)
                self.assertIn("earlier", self.look(other, reads, reader)["why"])
                self.assertEqual(self.look(known, reads, reader)["label"], FRONT)
                self.assertEqual(legacy.read_text(), damaged)
                self.assertEqual(saved.read_text(), record)
                self.assertEqual(reader.seen, [])
        legacy.write_text("{}")
        self.assertEqual(self.look(other, intake.kept_reads(self.dir), reader)["label"], FRONT)
        self.assertEqual(len(reader.seen), 1)

    def test_mixed_drop_reports_every_visible_file_and_stops_an_old_report_after_failure(self):
        import hass
        from hass import clover

        inbox, work, page = self.dir / "drop", self.dir / "work", self.dir / "intake.html"
        inbox.mkdir()
        (work / "reads").mkdir(parents=True)
        (inbox / "1.jpg").write_bytes(b"one")
        (inbox / "bad.jpg").write_bytes(b"")
        (inbox / "more").mkdir()
        (inbox / ".skip").mkdir()
        for name in ("more/extra<1>.DNG", "clip.mov", "info", ".skip/1.jpg", "._sidecar", "IMG_%E9.mov", "café.mov"):
            (inbox / name).write_bytes(b"private")
        # A non-UTF-8 movie, a photo and a folder holding a photo must not block the valid neighbour.
        (inbox / os.fsdecode(b"IMG_\xe9.mov")).write_bytes(b"private")
        (inbox / os.fsdecode(b"IMG_\xe9.jpg")).write_bytes(b"private")
        folder = inbox / os.fsdecode(b"day\xff")
        folder.mkdir()
        (folder / "2.jpg").write_bytes(b"private")
        (inbox / "link.jpg").symlink_to(inbox / "1.jpg")
        key = hashlib.sha256(b"one").hexdigest()
        saved = work / "reads" / (key + ".json")
        saved.write_text(json.dumps({"codes": [JAM], "label": FRONT}))
        before = saved.stat().st_mtime_ns
        reader = Reader(FRONT)
        cache = Item(identity_of=lambda client: None, read=mock.Mock(return_value=(Item(items=TILL), None)))
        host = Item(load_host=lambda path: {"interpreter": {}}, labels_of=lambda cfg, cls: reader)
        argv = ["--host", "fixture", "--inbox", str(inbox), "--work", str(work), "--page", str(page)]
        read = intake.look
        opened = []

        def photo(file, *args):
            opened.append(file.name)
            return read(file, *args)

        with mock.patch.multiple(hass, create=True, editor=Item(_load=lambda path: (None, None, {})), host=host), \
                mock.patch.multiple(clover, create=True, cli=Item(_setup=lambda path: (None, None)), cache=cache,
                                    reports=Item(read_inputs=lambda *args: ({"products": []}, {}))), \
                mock.patch.object(intake, "look", photo), mock.patch("builtins.print"):
            self.assertEqual(intake.main(argv), 0)
            report = (work / "report.json").read_bytes()
            out = json.loads(report)
            self.assertEqual(opened, ["1.jpg", "bad.jpg"])
            self.assertEqual(out["products"][0]["photos"], ["1.jpg"])
            invalid = ["./IMG_%E9.mov", "./IMG_%E9.jpg", "./day%FF/2.jpg"]
            self.assertCountEqual([u["photo"] for u in out["unusable"]], ["bad.jpg", "more/extra<1>.DNG", "clip.mov", "info", "IMG_%E9.mov", "café.mov", *invalid])
            self.assertCountEqual([u["photo"] for u in out["unusable"] if "UTF-8" in u["why"]], invalid)
            self.assertIn("café.mov", page.read_text())
            self.assertIn("./day%FF/2.jpg", page.read_text())
            self.assertTrue(all(u["why"] for u in out["unusable"]))
            self.assertIn("extra&lt;1&gt;.DNG", page.read_text())
            self.assertNotIn("private", page.read_text())
            progress = work / "progress.json"
            info = json.loads(progress.read_text())
            self.assertEqual((info["photos"], info["done"], info["state"]), (2, 2, "finished"))
            self.assertEqual(info["report_sha256"], hashlib.sha256(report).hexdigest())
            cache.read.return_value = (None, None)
            with self.assertRaisesRegex(SystemExit, "no till cache"):
                intake.main(argv)
            self.assertNotIn("<article>", page.read_text())
            self.assertIn("incomplete", page.read_text())
            self.assertNotIn("report_sha256", json.loads(progress.read_text()))
            self.assertEqual((work / "report.json").read_bytes(), report)
            cache.read.return_value = (Item(items=TILL), None)
            with self.assertRaisesRegex(SystemExit, "photo folder is missing"):
                intake.main([str(inbox / "absent") if arg == str(inbox) else arg for arg in argv])
            self.assertNotIn("report_sha256", json.loads(progress.read_text()))
            self.assertEqual(intake.main(argv), 0)
            self.assertEqual((work / "report.json").read_bytes(), report)
            self.assertEqual(saved.stat().st_mtime_ns, before)
            self.assertEqual(reader.seen, [])

    def test_one_run_at_a_time_for_a_work_folder_and_for_a_page(self):
        page = self.dir / "intake.html"
        for name in ("a", "b"):
            (self.dir / name).mkdir()
        with intake.only_run(self.dir / "a", page):
            for work, out in ((self.dir / "a", self.dir / "other.html"), (self.dir / "b", page)):
                with mock.patch("sys.stderr", new_callable=io.StringIO) as errors, self.assertRaises(SystemExit) as stopped, intake.only_run(work, out):
                    self.fail("a second run got in")
                self.assertIn("another intake run", errors.getvalue())
                self.assertEqual(stopped.exception.code, 75)
        with intake.only_run(self.dir / "a", page):   # free again
            pass

    def test_what_it_writes_is_private_in_any_folder(self):
        self.dir.chmod(0o755)
        for _ in range(2):   # new, and over an older readable file
            intake.write(self.dir / "intake.html", "x")
            self.assertEqual((self.dir / "intake.html").stat().st_mode & 0o777, 0o600)
            (self.dir / "intake.html").chmod(0o644)

    def test_folder_order_and_what_is_left_alone(self):
        for name in ("IMG_10.jpg", "IMG_2.JPG", "note.txt", "._IMG_2.jpg"):
            (self.dir / name).write_bytes(b"x")
        (self.dir / "link.jpg").symlink_to("/etc/hostname")
        self.assertEqual([n for _, n in intake.photos_in(self.dir)], ["IMG_2.JPG", "IMG_10.jpg"])

    def test_the_extra_question_reaches_the_reader_and_only_a_plain_true_counts(self):
        sent = []

        def transport(url, body, headers, timeout):
            sent.append(json.loads(body)["messages"][0]["content"])
            return 200, json.dumps({"done": True, "message": {"content": json.dumps({"name": "Jam", "several": answer})}}).encode()
        for answer, want in ((True, {"name": "Jam", "several": True}), ("true", {"name": "Jam"}), (False, {"name": "Jam"})):
            reader = intake.OneProductReader("http://127.0.0.1:1", "m", transport=transport)
            self.assertEqual(reader.read(b"\xff\xd8\xff", ("general",)), want)
        self.assertIn("return several", sent[0])
        self.assertNotIn("return several", label_reader.PROMPT)                            # Mike's own photos are read as before

    def test_openai_image_request_asks_for_raw_json_without_relaxing_reply_checks(self):
        bare = '{"name":"Pear Chips","brand":"Pinetree","size":"14 oz","category":"pantry"}'
        parsed = json.loads(bare)
        cases = ((bare, "stop", parsed, None),
                 (f"```json\n{bare}\n```", "stop", {}, "shape"),
                 ('{"name":"Pear Chips","name":"Plum Chips"}', "stop", {}, "shape"),
                 (bare, "length", {}, "shape"),
                 ('{"several":true}', "stop", {"several": True}, None))
        prefix = "Respond with one raw JSON object. Start with { and end with }. Omit all Markdown, code fences and backticks. "
        for content, finish, want, error in cases:
            with self.subTest(content=content, finish=finish):
                reply = {"choices": [{"finish_reason": finish, "message": {"content": content}}]}
                transport = mock.Mock(return_value=(200, json.dumps(reply).encode()))
                reader = intake.OneProductReader("http://127.0.0.1:1", "fixture", api="openai", transport=transport)
                self.assertEqual((reader.read(b"\xff\xd8\xff", ("pantry",)), reader.last_error), (want, error))
                self.assertEqual(transport.call_count, 1)
                sent = json.loads(transport.call_args.args[1])
                system, photo = sent["messages"]
                self.assertEqual(sent["response_format"], {"type": "json_object"})
                self.assertTrue(system["content"].startswith(prefix + "Also return several:"))
                self.assertTrue(system["content"].endswith(label_reader.PROMPT + '["pantry"]'))
                self.assertIn({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,/9j/"}}, photo["content"])


if __name__ == "__main__":
    unittest.main()
