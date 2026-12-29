import argparse
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import unittest

from shop import SALES, Shop
from snapshot import SCHEMA, Reviewed, backup, clover, conversation, receipts, review_digest


def fixture(folder):
    folder.mkdir(mode=0o700)
    (folder / "manifest.json").write_text("{}")
    with closing(sqlite3.connect(folder / "practice.sqlite3")) as db, db:
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO item VALUES (?,?,?,?,?,?,?,?,?,?)", [
            ("register:1", "Small Jam 8 oz", "jar", 550, "12", "2026-12-28", "2026-12-28",
             "Register cache", None, 0),
            ("register:2", "Large Jam 16 oz", "jar", 800, "8", "2026-12-28", "2026-12-28",
             "Register cache", None, 0),
        ])
        db.executemany("INSERT INTO register_detail VALUES (?,?,?,?,?)", [
            ("register:1", "QA-08", 0, 1, 0), ("register:2", "QA-16", 1, 0, 1)
        ])
        db.execute("INSERT INTO page VALUES (?,?,?,?)",
                   ("index.html", "Local website pages", "2026-12-28", '["Practice site"]'))
    for path in folder.iterdir():
        path.chmod(0o600)


def price(item="Small Jam 8 oz", cents=600, quote="$6"):
    return dict(operation="preview_price", item=item, price=[quote, cents])


def listing(name="", quote=None, cents=None, quantity=None, cost=None):
    return dict(operation="preview_listing", name=name, price=[quote, cents] if quote else None,
                quantity=quantity, cost=cost)


def code(intent, reference):
    return dict(operation="receipt", intent=intent, reference=reference)


class PracticeTests(unittest.TestCase):
    def setUp(self):
        self.directory = (self.root / self._testMethodName).absolute()
        fixture(self.directory)
        self.shop = Shop(self.directory)
        self.addCleanup(self.shop.close)

    def test_wrong_item_wrong_amount_multi_amount_and_unsafe_qualifiers(self):
        for message, proposal in (
            ("Change Small Jam 8 oz to six dollars", price("Large Jam 16 oz", quote="six dollars")),
            ("Change Small Jam 8 oz to six dollars", price(cents=60, quote="six dollars")),
            ("Change Small Jam 8 oz to $6", {**price(), "approved": True}),
            ("Change Jam to $6", price("Jam")),
            ("Change Small Jam 8 oz and Large Jam 16 oz to $6", price()),
            ("Don't set Small Jam 8 oz to $6", price()),
            ("Set Small Jam 8 oz to $6 or $7", price()),
            ("Set Small Jam 8 oz to 6.123", price(quote="6")),
            ("Set Small Jam 8 oz to 6€", price(quote="6")),
            ("Set Small Jam 8 oz to $6 × 2", price()),
            ("Set Small Jam 8 oz to $6 per gallon", price()),
            ("Set Small Jam 8 oz to minus six dollars", price(quote="six dollars")),
            ("Set Small Jam 8 oz to NINE dollars and 6 cents", price(quote="9")),
            ("What is Small Jam 8 oz worth at $6?", price()),
            ("Could you tell me the price of Small Jam 8 oz at $6?", price()),
            ("Could you check whether we should change Small Jam 8 oz to $6?", price()),
            ("Change Small Jam 8 oz to $6 next Friday", price()),
            ("Change Small Jam 8 oz to $6 Friday", price()),
            ("Change Small Jam 8 oz to $6 starting Monday", price()),
            ("Please change Small Jam 8 oz to $6 starting in January", price()),
            ("Please set Small Jam 8 oz to $6 after closing", price()),
            ("Set Small Jam 8 oz to $6 at closing", price()),
            ("Please set at closing Small Jam 8 oz to $6", price()),
            ("Set Small Jam 8 oz to $6 in a week", price()),
            ("Set Small Jam 8 oz in a week to $6", price()),
            ("Increase Small Jam 8 oz by $6", price()),
            ("Increase Small Jam 8 oz $6", price()),
            ("Increase Small Jam 8 oz $6 more", price()),
            ("Set Small Jam 8 oz, current price is $6", price()),
            ("Change the website price of Small Jam 8 oz to $6", price()),
        ):
            with self.subTest(message=message, proposal=proposal):
                self.assertNotIn("preview", self.shop.turn(message, proposal))
        self.assertEqual(self.shop.db.execute("SELECT count(*) FROM change").fetchone()[0], 0)

    def test_apply_restart_retry_and_undo(self):
        preview = self.shop.turn("Let's put Small Jam 8 oz at six dollars.", price(quote="six dollars"))
        self.assertEqual(preview["facts"][0]["date"], "2026-12-28")
        self.assertEqual(self.shop.db.execute("SELECT price FROM item WHERE key='register:1'").fetchone()[0], 550)
        checked = self.shop.act("yes", preview["preview"])
        with closing(Shop(self.directory)) as recovered:
            self.assertEqual(recovered.act("yes", preview["preview"]), checked)
            self.assertEqual(recovered.act("undo", checked["undo"])["facts"][0]["value"], "$5.50")
            self.assertEqual(recovered.act("undo", checked["undo"])["facts"][0]["value"], "$5.50")
        self.assertEqual([tuple(row) for row in self.shop.db.execute("SELECT price,revision FROM item ORDER BY key")],
                         [(550, 2), (800, 0)])

    def test_stale_codes_and_undo(self):
        prior = self.shop.turn("Set Small Jam 8 oz to $6 per jar", price())
        new = self.shop.turn("Actually seven dollars", price("", 700, "seven dollars"))
        old = self.shop.turn("Yes price:1", code("approve", "price:1"))
        self.assertIn("superseded", old["text"])
        self.assertNotIn("preview", old)
        self.assertNotIn("undo", self.shop.act("yes", prior["preview"]))
        self.shop.act("yes", new["preview"])
        latest = self.shop.turn("Set Small Jam 8 oz to $7.50", price(cents=750, quote="$7.50"))
        self.shop.act("yes", latest["preview"])
        card = self.shop.turn("Undo price:2", code("undo", "price:2"))
        self.assertIn("newer practice change", card["text"])
        self.assertNotIn("undo", self.shop.act("undo", new["preview"]))
        self.assertEqual(self.shop.db.execute("SELECT price FROM item WHERE key='register:1'").fetchone()[0], 750)

    def test_sales_and_undated_stock(self):
        self.assertEqual(self.shop.turn("What were yesterday's sales?", {"operation": "sales"})["text"], SALES)
        with self.shop.db:
            self.shop.db.execute("UPDATE item SET stock_at=NULL")
        result = self.shop.turn("What is the stock?", dict(operation="find_item", item="Small Jam", field="stock"))
        self.assertEqual(result["facts"], [])
        self.assertIn("Which item", result["text"])
        result = self.shop.turn("Any Small Jam 8 oz left?", dict(operation="find_item", item="Small Jam", field="stock"))
        self.assertEqual(result["facts"], [])

    def test_bare_price_by_sku_selects_hidden_test_item(self):
        card = self.shop.turn("Could you bump SKU QA-16 to 7.25?", price("QA-16", 725, "7.25"))
        self.assertIn("hidden, test item, unavailable", card["text"])
        self.assertEqual(card["facts"][-1]["value"], "$7.25")

    def test_photo_label_and_spoken_numbers_are_checked_then_yes_and_undo(self):
        photo = self.shop.turn("", listing("Huckleberry jam"), b"synthetic pixels", "Huckleberry JAM")
        self.assertEqual(photo["text"].count("?"), 1)
        self.assertNotIn("preview", photo)
        caption = "Bought thirty-six at a dollar and twenty-five cents, sell at three seventy-five"
        proposal = listing("Huckleberry jam", "three seventy-five", 375, ["thirty-six", 36],
                           ["a dollar and twenty-five cents", 125])
        for bad in (dict(proposal, cost=["a dollar and twenty-five cents", 375]),
                    dict(proposal, quantity=["thirty-six", 63]), dict(proposal, name="Blueberry jam")):
            self.assertNotIn("preview", self.shop.turn(caption, bad, photo["attachment"], "Huckleberry JAM"))
        card = self.shop.turn(caption, proposal, photo["attachment"], "Huckleberry JAM")
        self.assertEqual(card["photo"], photo["photo"])
        self.assertEqual([fact["value"] for fact in card["facts"]], ["Huckleberry jam", "$3.75", "36", "$1.25"])
        self.assertEqual(self.shop.catalog("drafts")["facts"], [])
        receipt = self.shop.act("yes", card["preview"])
        self.assertEqual(self.shop.act("yes", card["preview"]), receipt)
        removal = self.shop.turn("Take down Huckleberry jam from practice", code("remove", "Huckleberry jam"))
        self.assertEqual(removal["undo"], receipt["undo"])
        self.assertEqual(self.shop.catalog("drafts")["facts"][0]["label"], "Huckleberry jam · #1")
        undone = self.shop.act("undo", removal["undo"])
        self.assertEqual(self.shop.act("undo", removal["undo"]), undone)
        self.assertEqual(self.shop.catalog("drafts")["facts"], [])

    def test_correction_carries_verified_listing_fields_and_replaces_pending_card(self):
        first = self.shop.turn("Fig jam, bought 12 at $1", listing("Fig jam", quantity=["12", 12], cost=["$1", 100]),
                               b"synthetic pixels")
        self.assertEqual(first["text"], "What should one item sell for?")
        photo = first["attachment"]
        initial = self.shop.turn("Five dollars", listing("", "Five dollars", 500), photo)
        fixed = self.shop.turn("Actually six dollars", listing("", "six dollars", 600), photo)
        self.assertEqual([fact["value"] for fact in fixed["facts"]], ["Fig jam", "$6.00", "12", "$1.00"])
        self.assertNotIn("undo", self.shop.act("yes", initial["preview"]))
        self.assertIn("undo", self.shop.act("yes", fixed["preview"]))

    def test_no_placeholder_or_invented_money_when_photo_is_unclear(self):
        for name, label in (("", ""), ("Fig jam", "Plum marmalade")):
            card = self.shop.turn("Sell for five dollars", listing(name, "five dollars", 500), b"fixture", label)
            self.assertEqual(card["text"], "What product is shown in the photo?")
            self.assertNotIn("preview", card)
        finished = self.shop.turn("Fig jam", listing("Fig jam"), card["attachment"])
        self.assertEqual([fact["value"] for fact in finished["facts"]], ["Fig jam", "$5.00"])

    def test_purchase_cost_cannot_supply_the_listing_selling_price(self):
        for caption in ("Fig jam. Bought it for $2; tell me the selling price later.",
                        "Fig jam. I purchased it for $2.", "Fig jam. The supplier charged me $2.",
                        "Fig jam. The vendor’s invoice shows $2.",
                        "Fig jam, sell it, the invoice is $2",
                        "Fig jam, sell it and the bill is $2",
                        "Fig jam, sell it for $2 more",
                        "Fig jam, sell it for $2, wait that's the cost",
                        "Fig jam, sell it for $2, per case",
                        "Fig jam, sell it for $2, at closing",
                        "Fig jam, sell it for $2; per case, paid $1"):
            result = self.shop.turn(caption, listing("Fig jam", "$2", 200), b"pixels")
            self.assertEqual(result["text"], "What should one item sell for?")
            self.assertNotIn("preview", result)
        caption = "Fig jam. Paid two dollars, sell it for five dollars."
        wrong = listing("Fig jam", "two dollars", 200, cost=["five dollars", 500])
        self.assertNotIn("preview", self.shop.turn(caption, wrong, b"pixels"))
        right = listing("Fig jam", "five dollars", 500, cost=["two dollars", 200])
        saved = self.shop.turn(caption, right, b"pixels")
        self.assertEqual([fact["value"] for fact in saved["facts"]], ["Fig jam", "$5.00", "$2.00"])
        reversed_order = self.shop.turn("Fig jam, sell it for five dollars; paid two dollars.", right, b"pixels")
        self.assertEqual([fact["value"] for fact in reversed_order["facts"]], ["Fig jam", "$5.00", "$2.00"])
        misleading = "Fig jam, sell it for five dollars; paid two dollars wait that is the cost."
        self.assertNotIn("preview", self.shop.turn(misleading, right, b"pixels"))

    def test_receipt_lookup_does_not_approve_and_disambiguates_tables(self):
        price_card = self.shop.turn("Set Small Jam 8 oz to $6", price())
        fetched = self.shop.turn("Yes on price:1", code("approve", "price:1"))
        self.assertEqual(price_card["preview"], fetched["preview"])
        self.assertEqual(self.shop.db.execute("SELECT price FROM item WHERE key='register:1'").fetchone()[0], 550)
        draft = self.shop.turn("Fig jam, sell at $3", listing("Fig jam", "$3", 300), b"pixels")
        self.shop.act("yes", draft["preview"])
        self.assertEqual(self.shop.turn("What was #1?", code("status", "#1"))["text"],
                         "Which practice number or listing title do you mean?")
        self.assertNotIn("undo", self.shop.turn("Undo mention", code("undo", "listing:1")))

    def test_can_find_and_undo_old_duplicate_title_after_refresh(self):
        for index in range(1, 10):
            preview = self.shop.turn("Fig jam, sell at $3", listing("Fig jam", "$3", 300), b"fixture pixels")
            self.assertEqual(preview["preview"], f"listing:{index}")
            self.shop.act("yes", preview["preview"])
        with closing(Shop(self.directory)) as reopened:
            newest = reopened.drafts()
            self.assertEqual(len(newest["undos"]), 8)
            oldest = reopened.drafts(newest["older_drafts"])
            self.assertTrue(oldest["newest_drafts"])
            self.assertEqual(oldest["undos"], [{"id": "listing:1", "label": "Undo listing #1: Fig jam"}])
            reopened.act("undo", oldest["undos"][0]["id"])
            self.assertEqual(reopened.drafts(newest["older_drafts"])["undos"], [])
            self.assertEqual(len(reopened.drafts()["undos"]), 8)

    def test_snapshot_filters_values_and_copies_committed_wal(self):
        source = self.directory / "fixture-source.sqlite3"
        with closing(sqlite3.connect(source)) as live, closing(sqlite3.connect(":memory:")) as copied:
            live.execute("PRAGMA journal_mode=WAL")
            live.executescript("""
                CREATE TABLE memory(key,value,created_at,kind,source,superseded_at,forgotten_at);
                CREATE TABLE drafts(created_at,state,summary);
                CREATE TABLE messages(received_at,disposition,body);
                CREATE TABLE changes(day,status,chat,result);
                INSERT INTO memory VALUES ('cost.small','12.00 for 6','2026-12-28','fact','owner-stated:private',NULL,NULL);
                INSERT INTO memory VALUES ('cost.large','99 for 1','2026-12-28','fact','owner-stated:private',NULL,'2026-12-29');
                INSERT INTO drafts VALUES ('2026-12-28','verified','person@example.invalid');
                INSERT INTO messages VALUES ('2026-12-28','person@example.invalid','person@example.invalid');
                INSERT INTO changes VALUES ('2026-12-28','applied','person@example.invalid','person@example.invalid');
            """)
            live.execute("BEGIN")
            live.execute("INSERT INTO messages VALUES ('2026-12-29','private','still uncommitted')")
            backup(source, copied)
            self.assertEqual(copied.execute("SELECT count(*) FROM messages").fetchone()[0], 1)
            manifest = {"sources": []}
            with self.shop.db:
                conversation(source, {"small": "register:1", "large": "register:2"}, self.shop.db, manifest)
                receipts(source, self.shop.db, manifest)
            self.assertNotIn("example.invalid", "\n".join(self.shop.db.iterdump()))
            self.assertEqual(self.shop.db.execute("SELECT unit_cost FROM cost").fetchone()[0], "2.000000")
            self.assertEqual(self.shop.db.execute("SELECT count(*) FROM history").fetchone()[0], 3)
            self.assertEqual(json.loads(json.dumps(manifest))["sources"][0]["rows"], 1)

    def test_review_filters_unknown_names_and_changed_photo_pixels(self):
        source = self.directory / "cache-source.sqlite3"
        packet = self.directory / "review.json"
        packet.write_text(json.dumps({
            "reviewed_at": "2026-12-28", "allowed": [
                review_digest("register item", "Apricot jam"), review_digest("listing photo", b"reviewed pixels"),
                review_digest("register item", "Fresh pears"), review_digest("register item", "Fresh peaches"),
                review_digest("unit", "lb"), review_digest("register SKU", "PCH-1"),
            ]
        }))
        packet.chmod(0o600)
        review = Reviewed(packet)
        self.assertTrue(review.covers("listing photo", b"reviewed pixels"))
        self.assertFalse(review.covers("listing photo", b"different pixels"))
        self.assertFalse(Reviewed(None).covers("register item", "Apricot jam"))
        with closing(sqlite3.connect(source)) as live:
            live.executescript("""
                CREATE TABLE meta(key,value);
                INSERT INTO meta VALUES('asOf','2026-12-28');
                CREATE TABLE items(id,name,sku,price_cents,price_type,unit_name,stock,stock_modified,hidden,available);
                INSERT INTO items VALUES('a','Apricot jam','APR-2',600,'FIXED','jar','9',NULL,0,1);
                INSERT INTO items VALUES('b','Customer One','UNREVIEWED',800,'FIXED','jar','15',NULL,1,0);
                INSERT INTO items VALUES('c','Fresh pears','PEAR-1',400,'PER_UNIT','box','15',NULL,0,1);
                INSERT INTO items VALUES('d','Fresh peaches','PCH-1',400,'PER_UNIT','lb','12',NULL,1,0);
                CREATE TABLE snapshots(taken,id,stock);
                INSERT INTO snapshots VALUES('2026-12-28','a','9');
                INSERT INTO snapshots VALUES('2026-12-28','b','15');
                INSERT INTO snapshots VALUES('2026-12-28','c','15');
                INSERT INTO snapshots VALUES('2026-12-28','d','12');
            """)
        with closing(sqlite3.connect(":memory:")) as projected:
            projected.executescript(SCHEMA)
            clover(source, projected, {"sources": []}, review)
            self.assertEqual(projected.execute("SELECT name,unit,price,stock FROM item").fetchall(),
                             [("Apricot jam", None, 600, "9"), ("Fresh pears", None, None, None),
                              ("Fresh peaches", "lb", 400, "12")])
            self.assertEqual(projected.execute("SELECT count(*) FROM stock_history").fetchone()[0], 2)
            self.assertEqual(projected.execute("SELECT sku,hidden,available FROM register_detail").fetchall(),
                             [(None, 0, 1), (None, 0, 1), ("PCH-1", 1, 0)])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    command, other = parser.parse_known_args()
    PracticeTests.root = command.directory
    unittest.main(argv=["test_practice.py", *other])
