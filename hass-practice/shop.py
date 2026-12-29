"""Typed tools and a transactionally verified practice register."""

from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3
from time import time


UNKNOWN = "I do not know from this copy."
SALES = "Sales are missing from this copy. I do not know the sales totals."
FIELDS = {"all", "price", "cost", "stock", "website"}
SOURCES = {"Register cache", "Local website catalog", "Archived catalog candidates"}
CENT_LIMIT = 1_000_000
PRICE_REQUEST = re.compile(
    r"\s*(?:please\s+)?(?:set|change|make)\s+(?:the\s+)?(?:price\s+(?:of|for)\s+)?"
    r"(?P<item>[^$?!;,\n]+?)\s+(?:to|at|for)\s+\$(?P<amount>[0-9]{1,5}(?:\.[0-9]{1,2})?)"
    r"(?:\s+(?:each|in the (?:practice copy|register)|at the (?:till|register)))?\s*\.?\s*", re.I)
PRIVACY = re.compile(r"@|https?://|(?:\d[() +\-]*){7}|\b(?:api[ _-]?key|credential|password|passkey|bearer|token)\b", re.I)
SALES_REQUEST = re.compile(r"\b(sales|revenue|sold|takings|transactions|orders|gross|net sales)\b", re.I)
STORE = """
CREATE TABLE IF NOT EXISTS turn(id INTEGER PRIMARY KEY, response TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS change(
  id INTEGER PRIMARY KEY, item TEXT NOT NULL, before INTEGER NOT NULL, after INTEGER NOT NULL,
  revision INTEGER NOT NULL, date TEXT NOT NULL, expires REAL NOT NULL,
  state TEXT NOT NULL DEFAULT 'preview', applied_at TEXT, undone_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_preview ON change(state) WHERE state='preview';
CREATE TABLE IF NOT EXISTS upload(id INTEGER PRIMARY KEY, date TEXT NOT NULL, bytes BLOB NOT NULL);
"""


def clock():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def money(cents):
    return f"${Decimal(cents) / 100:,.2f}"


def normalized(value):
    return " ".join(re.findall(r"[^\W_]+", value.casefold()))


def reply(text, facts=(), choices=(), **extra):
    return dict(text=text, facts=list(facts), choices=list(choices), **extra)


def fact(label, value, date, source):
    return dict(label=label, value=str(value), date=date, source=source)


def plan(value):
    """Reject extras, types, broken schemas and any model-selected authority."""
    schemas = {
        "find_item": {"operation", "item", "field"},
        "find_page": {"operation", "query"},
        "history": {"operation"},
        "sales": {"operation"},
        "preview_price": {"operation", "item", "cents"},
        "unknown": {"operation"},
    }
    if type(value) is not dict or type(value.get("operation")) is not str:
        raise ValueError("Unknown tool")
    operation = value["operation"]
    if set(value) != schemas.get(operation):
        raise ValueError("Invalid tool fields")
    for field, entry in value.items():
        if field == "cents":
            if type(entry) is not int or not 1 <= entry <= CENT_LIMIT:
                raise ValueError("Invalid cents")
        elif not isinstance(entry, str) or not entry.strip() or len(entry) > 160:
            raise ValueError("Invalid text argument")
    if operation == "find_item" and value["field"] not in FIELDS:
        raise ValueError("Unknown field")
    return value


class Shop:
    def __init__(self, directory):
        directory = Path(directory)
        if not (directory / "manifest.json").is_file():
            raise ValueError("A complete practice snapshot is required.")
        self.db = sqlite3.connect((directory / "practice.sqlite3").as_uri() + "?mode=rw", uri=True)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA trusted_schema=OFF")
        self.db.executescript(STORE)

    def close(self):
        self.db.close()

    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        return self.db

    def exact(self, name, register=False):
        wanted = normalized(name)
        items = self.db.execute("SELECT * FROM item ORDER BY source,key")
        return [row for row in items if normalized(row["name"]) == wanted
                and (not register or row["source"] == "Register cache")]

    def card(self, row, field):
        source = row["source"]
        when = row["as_of"]
        facts = []
        if field in {"all", "price"} and row["price"] is not None and when:
            price_source = "Practice register" if row["revision"] else source
            value = money(row["price"]) + (f" per {row['unit']}" if row["unit"] else "")
            facts.append(fact("Price", value, when, price_source))
        if field in {"all", "stock"} and row["stock"] is not None and row["stock_at"]:
            facts.append(fact("Stock", row["stock"] + (f" {row['unit']}" if row["unit"] else ""),
                              row["stock_at"], "Register cache"))
        if field in {"all", "cost"}:
            cost = self.db.execute("SELECT * FROM cost WHERE item=?", (row["key"],)).fetchone()
            if cost:
                facts.append(fact("Saved purchase cost", f"${cost['pack']} for {cost['units']} units",
                                  cost["as_of"], "Owner-stated purchase cost"))
        if field in {"all", "website"} and source != "Register cache" and when:
            facts.append(fact("Listing", row["name"], when, source))
        photo = row["photo"]
        if photo and field in {"all", "website"}:
            image = self.db.execute("SELECT as_of,source FROM photo WHERE id=?", (photo,)).fetchone()
            if image:
                facts.append(fact("Photo", "Catalog image", image["as_of"], image["source"]))
        return reply(row["name"] if facts else f"{row['name']}. {UNKNOWN}", facts, focus=row["name"],
                     photo=f"photo/{photo}" if photo and field in {"all", "website"} else None)

    def find_item(self, name, field):
        where = {"price": {"Register cache"}, "stock": {"Register cache"},
                 "website": {"Local website catalog"}, "cost": SOURCES, "all": SOURCES}[field]
        words = normalized(name).split()
        if not words:
            return reply(UNKNOWN)
        rows = [row for row in self.exact(name) if row["source"] in where]
        if not rows:
            rows = [row for row in self.db.execute("SELECT * FROM item ORDER BY name,source,key")
                    if row["source"] in where and set(words).issubset(normalized(row["name"]).split())]
        if len(rows) == 1:
            return self.card(rows[0], field)
        if not rows:
            return reply(UNKNOWN)
        return reply("Which listing did you mean?", choices=[
            {"item": row["key"], "label": f"{row['name']} · {row['source']}", "field": field} for row in rows[:8]
        ])

    def find_page(self, query):
        query = normalized(query)
        facts = []
        for entry in self.db.execute("SELECT * FROM page ORDER BY source='Local website pages' DESC,source,path"):
            headings = json.loads(entry["headings"])
            path = "home" if entry["path"] == "index.html" else entry["path"].removesuffix("/index.html")
            if any(query in normalized(value) for value in [path, *headings]) or query in {"pages", "website"}:
                facts.append(fact(path, " · ".join(headings[:4]), entry["as_of"], entry["source"]))
        return reply("Headings in the website copy." if facts else UNKNOWN, facts[:8])

    def history(self):
        practice = self.db.execute("SELECT * FROM change WHERE state IN ('applied','undone') ORDER BY id DESC LIMIT 1").fetchone()
        if practice:
            item = self.db.execute("SELECT name FROM item WHERE key=?", (practice["item"],)).fetchone()
            restored = practice["state"] == "undone"
            return reply("Last practice change.", [fact(
                item["name"], money(practice["before"] if restored else practice["after"]),
                practice["undone_at"] if restored else practice["applied_at"], "Practice receipt"
            )], undo=None if restored else practice["id"])
        facts = [fact(row["kind"], row["status"], row["as_of"], "Snapshot of Hass history")
                 for row in self.db.execute("SELECT * FROM history ORDER BY as_of DESC LIMIT 6")]
        return reply("Recent recorded activity." if facts else UNKNOWN, facts)

    def preview(self, text, proposed):
        # The owner message, catalog resolution and decimal parser are independent of the model.
        match = PRICE_REQUEST.fullmatch(text)
        if not match:
            return reply("For a price change, give the exact register item name and one dollar amount.")
        cents = int(Decimal(match["amount"]) * 100)
        if normalized(match["item"]) != normalized(proposed["item"]) or cents != proposed["cents"]:
            return reply("The proposal disagreed with your item or amount. No preview was created.")
        rows = self.exact(match["item"], register=True)
        if len(rows) != 1:
            return reply("I need one exact register item. Look up the item first and use its full name.")
        row = rows[0]
        if row["price"] is None or not row["as_of"]:
            return reply("I need a dated starting price before I can prepare a change.")
        if cents == row["price"]:
            return self.card(row, "price")
        created = clock()
        revision = row["revision"]
        cursor = self.db.execute("INSERT INTO change(item,before,after,revision,date,expires) VALUES (?,?,?,?,?,?)",
                                 (row["key"], row["price"], cents, revision, created, time() + 600))
        unit = f" per {row['unit']}" if row["unit"] else ""
        prior = "Practice register" if revision else row["source"]
        return reply(f"Change the practice register price for {row['name']}{unit}?", [
            fact("From", money(row["price"]), row["as_of"], prior),
            fact("To", money(cents), created, "Proposed practice price"),
        ], preview=cursor.lastrowid)

    def turn(self, message, proposed):
        with self.transaction():
            self.supersede()
            if SALES_REQUEST.search(message):
                result = reply(SALES)
            else:
                try:
                    args = plan(proposed)
                except ValueError:
                    args = {"operation": "unknown"}
                match args["operation"]:
                    case "find_item":
                        result = self.find_item(args["item"], args["field"])
                    case "find_page":
                        result = self.find_page(args["query"])
                    case "history":
                        result = self.history()
                    case "sales":
                        result = reply(SALES)
                    case "preview_price":
                        result = self.preview(message, args)
                    case _:
                        result = reply(UNKNOWN)
            self.record(result)
        return result

    def supersede(self):
        self.db.execute("UPDATE change SET state='superseded' WHERE state='preview'")

    def record(self, response):
        self.db.execute("INSERT INTO turn(response) VALUES (?)", (json.dumps(response),))

    def act(self, action, ref):
        with self.transaction():
            receipt = self.db.execute("SELECT * FROM change WHERE id=?", (ref,)).fetchone()
            if receipt is None:
                return reply("I could not find that practice preview.")
            state = receipt["state"]
            if (action == "yes" and state == "applied") or (action == "undo" and state == "undone"):
                return self.receipt(receipt)
            if action == "yes" and state == "preview" and receipt["expires"] > time():
                before, after, revision = receipt["before"], receipt["after"], receipt["revision"]
                state, date_field = "applied", "applied_at"
            elif action == "undo" and state == "applied":
                before, after, revision = receipt["after"], receipt["before"], receipt["revision"] + 1
                state, date_field = "undone", "undone_at"
            else:
                return reply("That preview or undo is no longer available.")
            checked_at = clock()
            item = receipt["item"]
            cursor = self.db.execute(
                "UPDATE item SET price=?, as_of=?, revision=revision+1 "
                "WHERE key=? AND source='Register cache' AND price=? AND revision=?",
                (after, checked_at, item, before, revision),
            )
            if cursor.rowcount != 1:
                return reply("The practice price changed in the meantime. No change was made.")
            checked = self.db.execute("SELECT price,revision FROM item WHERE key=?", (item,)).fetchone()
            if tuple(checked) != (after, revision + 1):
                raise sqlite3.IntegrityError("Practice readback failed.")
            self.db.execute(f"UPDATE change SET state=?, {date_field}=? WHERE id=?", (state, checked_at, ref))
            final = self.receipt(self.db.execute("SELECT * FROM change WHERE id=?", (ref,)).fetchone())
            self.record(final)
        return final

    def receipt(self, receipt):
        row = self.db.execute("SELECT name,price,revision FROM item WHERE key=?", (receipt["item"],)).fetchone()
        restored = receipt["state"] == "undone"
        shown = receipt["before"] if restored else receipt["after"]
        revision = receipt["revision"] + (2 if restored else 1)
        current = row["price"] == shown and row["revision"] == revision
        message = "Checked the restored price." if restored else "Checked the changed practice price."
        return reply(message if current else "This receipt records an earlier practice change.", [
            fact(row["name"], money(shown), receipt["undone_at"] if restored else receipt["applied_at"],
                 "Practice receipt"),
        ], undo=receipt["id"] if current and not restored else None)
