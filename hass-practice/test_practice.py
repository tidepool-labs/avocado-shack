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


def price(item="Small Jam 8 oz", cents=600):
    return {"operation": "preview_price", "item": item, "cents": cents}


class PracticeTests(unittest.TestCase):
    def setUp(self):
        workspace = self.root / self._testMethodName
        self.directory = workspace.absolute()
        fixture(self.directory)
        self.shop = Shop(self.directory)
        self.addCleanup(self.shop.close)

    def test_wrong_jar_amount_and_negated_intent_are_refused(self):
        for message, proposal in (
            ("Change Small Jam 8 oz to $6", price("Large Jam 16 oz")),
            ("Change Small Jam 8 oz to $6", price(cents=60)),
            ("Don't set Small Jam 8 oz to $6", price()),
            ("Change Small Jam 8 oz to $6", {**price(), "approved": True}),
            ("Change Jam to $6", price("Jam")),
            ("Change Small Jam 8 oz and Large Jam 16 oz to 6", price()),
            ("What is the price of Small Jam 8 oz at 6?", price()),
            ("Increase Small Jam 8 oz by $6", price()),
            ("Change the online price of Small Jam 8 oz to $6", price()),
            ("Set Small Jam 8 oz to $6 per gallon", price()),
            ("Set Small Jam 8 oz to $6 or $7", price()),
            ("Set Small Jam 8 oz to 6.123", price()),
            ("Set Small Jam 8 oz to -7, receipt says $6", price()),
            ("Set Small Jam 8 oz to 6, correction seven dollars", price()),
            ("Next week, set Small Jam 8 oz to 6", price()),
            ("Set Small Jam 8 oz, the current price is $6", price()),
            ("Set Small Jam 8 oz, old price $6", price()),
            ("Set Small Jam 8 oz, the price today: $6", price()),
            ("Set Small Jam 8 oz, the price on the label: $6", price()),
            ("Set Small Jam 8 oz, it is already at $6", price()),
            ("Set Small Jam 8 oz to 6€", price()),
            ("Set Small Jam 8 oz to 6%", price()),
            ("Set Small Jam 8 oz to $6 -$2", price()),
            ("Set Small Jam 8 oz to $6 +$2", price()),
            ("Set Small Jam 8 oz to $6 × 2", price()),
        ):
            with self.subTest(message=message, proposal=proposal):
                self.assertNotIn("preview", self.shop.turn(message, proposal))
        self.assertEqual(self.shop.db.execute("SELECT price FROM item ORDER BY key").fetchall()[0][0], 550)
        self.assertEqual(self.shop.db.execute("SELECT count(*) FROM change").fetchone()[0], 0)
        self.assertNotIn("undo", self.shop.act("yes", 1))
        self.assertEqual(self.shop.db.execute("SELECT price FROM item WHERE key='register:1'").fetchone()[0], 550)

    def test_apply_restart_retry_and_undo(self):
        request = "Set Small Jam 8 oz, new price is 6"
        preview = self.shop.turn(request, price())
        self.assertEqual(preview["facts"][0]["date"], "2026-12-28")
        self.assertEqual(self.shop.db.execute("SELECT price FROM item WHERE key='register:1'").fetchone()[0], 550)
        verified = self.shop.act("yes", preview["preview"])
        with closing(Shop(self.directory)) as recovered:
            self.assertEqual(recovered.act("yes", preview["preview"]), verified)
            self.assertEqual(recovered.act("undo", verified["undo"])["facts"][0]["value"], "$5.50")
            self.assertEqual(recovered.act("undo", verified["undo"])["facts"][0]["value"], "$5.50")
        self.assertEqual([tuple(row) for row in self.shop.db.execute("SELECT price,revision FROM item ORDER BY key")],
                         [(550, 2), (800, 0)])

    def test_stale_preview_and_undo_are_refused(self):
        old = self.shop.turn("Set Small Jam 8 oz to $6 per jar", price())
        new = self.shop.turn("Set Small Jam 8 oz to $7", price(cents=700))
        self.assertNotIn("undo", self.shop.act("yes", old["preview"]))
        self.shop.act("yes", new["preview"])
        latest = self.shop.turn("Set Small Jam 8 oz to $7.50", price(cents=750))
        self.shop.act("yes", latest["preview"])
        self.assertNotIn("undo", self.shop.act("undo", new["preview"]))
        self.assertEqual(self.shop.db.execute("SELECT price FROM item WHERE key='register:1'").fetchone()[0], 750)

    def test_sales_override_and_undated_stock(self):
        result = self.shop.turn("What were yesterday's sales?", price())
        self.assertEqual(result["text"], SALES)
        with self.shop.db:
            self.shop.db.execute("UPDATE item SET stock_at=NULL")
        result = self.shop.turn("What is the stock?", dict(operation="find_item", item="Small Jam", field="stock"))
        self.assertEqual(result["facts"], [])
        self.assertIn("Which item", result["text"])
        result = self.shop.turn("Any Small Jam 8 oz left?", dict(operation="find_item", item="Small Jam", field="stock"))
        self.assertEqual(result["facts"], [])

    def test_bare_price_by_sku_selects_hidden_test_item(self):
        proposal = price("QA-16", 725)
        card = self.shop.turn("Could you bump SKU QA-16 to 7.25?", proposal)
        self.assertIn("hidden, test item, unavailable", card["text"])
        self.assertEqual(card["facts"][-1]["value"], "$7.25")
        self.shop.act("yes", card["preview"])
        readback = self.shop.turn("What are we charging for QA-16?", {
            "operation": "find_item", "item": "QA-16", "field": "price"
        })
        self.assertEqual(readback["facts"][-1]["value"], "$7.25 per jar")
        self.shop.act("undo", card["preview"])
        self.assertEqual(self.shop.db.execute("SELECT price FROM item WHERE key='register:2'").fetchone()[0], 800)

    def test_photo_listing_waits_for_yes_and_undo_removes_it(self):
        photo = self.shop.turn("", {}, b"synthetic product pixels")
        self.assertEqual(photo["text"].count("?"), 1)
        self.assertNotIn("preview", photo)
        caption = "Huckleberry jam, bought 36 at $1.25, sell at $3.75"
        proposal = dict(operation="preview_listing", name="Huckleberry jam", quantity=36, cost_cents=125,
                        price_cents=375)
        for bad in (dict(proposal, cost_cents=375), dict(proposal, price_cents=125),
                    dict(proposal, quantity=63), dict(proposal, name="Blueberry jam")):
            self.assertNotIn("preview", self.shop.turn(caption, bad, photo["attachment"]))
        card = self.shop.turn(caption, proposal, photo["attachment"])
        self.assertEqual(card["photo"], photo["photo"])
        self.assertEqual(card["preview_kind"], "listing")
        self.assertEqual([fact["value"] for fact in card["facts"]], ["Huckleberry jam", "$3.75", "36", "$1.25"])
        self.assertEqual(self.shop.catalog("drafts")["facts"], [])
        receipt = self.shop.act("yes", card["preview"])
        self.assertEqual(self.shop.act("yes", card["preview"]), receipt)
        with closing(Shop(self.directory)) as reopened:
            drafts = reopened.turn("Show saved drafts", {"operation": "catalog", "source": "drafts"})
            self.assertEqual(drafts["facts"][0]["label"], "Huckleberry jam · #1")
            self.assertEqual(drafts["undos"], [{"id": receipt["undo"], "label": "Undo listing #1: Huckleberry jam"}])
            undone = reopened.act("undo", drafts["undos"][0]["id"])
        self.assertEqual(self.shop.act("undo", receipt["undo"]), undone)
        self.assertEqual(self.shop.catalog("drafts")["facts"], [])

    def test_listing_requires_money_evidence_and_invalidates_other_preview(self):
        prior = self.shop.turn("Set Small Jam 8 oz to 7", price(cents=700))
        proposal = dict(operation="preview_listing", name="", quantity=12, cost_cents=100, price_cents=200)
        listing = self.shop.turn("Bought 12 at 1 each, sell at 2", proposal, b"fixture pixels")
        self.assertEqual(listing["facts"][0]["value"], "Untitled product")
        self.assertIsNone(self.shop.act("yes", prior["preview"]).get("undo"))
        only_bought = self.shop.turn("Bought 12 at $1", proposal, b"fixture pixels")
        self.assertNotIn("preview", only_bought)
        ambiguous = self.shop.turn("Bought 12 at $1, sell at 2 or more", proposal, b"fixture pixels")
        self.assertNotIn("preview", ambiguous)
        corrected = self.shop.turn("Bought 12 at $1, sell at 2, correction $3", proposal, b"fixture pixels")
        self.assertNotIn("preview", corrected)
        for caption in (
            "Bought 12 at $1, sell at 2, correction three dollars",
            "Bought 12 at $1, sell at 2 per pound",
            "Bought 12 at $1, sell at 2 next week",
            "Bought 12 at $1 per pound, sell at 2",
            "Bought 12 at $1 each total, sell at 2",
            "Bought 12 at $1, cost corrected to ten dollars, sell at 2",
            "Bought 12 at $1, purchase price is 2",
            "Bought 12 at $1, selling price was 2",
            "Bought 12 for a dollar, sell at 2",
            "Bought 12 at $1, sell at 2 then sell at cost",
            "Bought 12 at $1, sell at 2 then sell at wholesale",
            "Bought 12 at $1, sell at 2 at wholesale",
        ):
            with self.subTest(caption=caption):
                self.assertNotIn("preview", self.shop.turn(caption, proposal, b"fixture pixels"))
        self.assertIsNone(self.shop.act("yes", listing["preview"]).get("undo"))

    def test_paid_amount_and_quantity_are_distinct_without_currency_sign(self):
        caption = "Fig jam, paid 3 for 20, sell at 5 for each item"
        proposal = dict(operation="preview_listing", name="Fig jam", quantity=20, cost_cents=300, price_cents=500)
        swapped = dict(proposal, quantity=3, cost_cents=2000)
        self.assertNotIn("preview", self.shop.turn(caption, swapped, b"fixture pixels"))
        preview = self.shop.turn(caption, proposal, b"fixture pixels")
        self.assertEqual([entry["value"] for entry in preview["facts"]], ["Fig jam", "$5.00", "20", "$3.00"])

    def test_photo_never_creates_unshown_price_preview(self):
        result = self.shop.turn("Set Small Jam 8 oz to 6", price(), b"fixture pixels")
        self.assertIn("sell for?", result["text"])
        self.assertEqual(self.shop.db.execute("SELECT count(*) FROM change").fetchone()[0], 0)
        self.assertNotIn("undo", self.shop.act("yes", 1))

    def test_can_find_and_undo_old_duplicate_title_after_refresh(self):
        plan = dict(operation="preview_listing", name="Fig jam", quantity=None, cost_cents=None, price_cents=300)
        for index in range(1, 10):
            preview = self.shop.turn("Fig jam, sell at $3", plan, b"fixture pixels")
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
