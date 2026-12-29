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
        ):
            with self.subTest(message=message, proposal=proposal):
                self.assertNotIn("preview", self.shop.turn(message, proposal))
        self.assertEqual(self.shop.db.execute("SELECT price FROM item ORDER BY key").fetchall()[0][0], 550)
        self.assertEqual(self.shop.db.execute("SELECT count(*) FROM change").fetchone()[0], 0)

    def test_apply_restart_retry_and_undo(self):
        request = "Set Small Jam 8 oz to $6"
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
        old = self.shop.turn("Set Small Jam 8 oz to $6", price())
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
                review_digest("unit", "lb"),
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
                CREATE TABLE items(id,name,price_cents,price_type,unit_name,stock,stock_modified,hidden,available);
                INSERT INTO items VALUES('a','Apricot jam',600,'FIXED','jar','9',NULL,0,1);
                INSERT INTO items VALUES('b','Customer One',800,'FIXED','jar','15',NULL,0,1);
                INSERT INTO items VALUES('c','Fresh pears',400,'PER_UNIT','box','15',NULL,0,1);
                INSERT INTO items VALUES('d','Fresh peaches',400,'PER_UNIT','lb','12',NULL,0,1);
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    command, other = parser.parse_known_args()
    PracticeTests.root = command.directory
    unittest.main(argv=["test_practice.py", *other])
