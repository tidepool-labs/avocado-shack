"""Typed tools and a transactionally verified practice register."""

from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3
from time import time

from guards import CENT_LIMIT, listing_values, mention, price_change_amount


UNKNOWN = "I do not know from this copy."
SALES = "Sales are missing from this copy. I do not know the sales totals."
FIELDS = {"all", "price", "cost", "stock", "website"}
UNNAMED = {"", "item", "the item", "product", "the product", "this", "that", "it", "stock", "price", "cost"}
SOURCES = {"Register cache", "Local website catalog", "Archived catalog candidates"}
PRIVACY = re.compile(r"@|https?://|(?:\d[() +\-]*){7}|\b(?:api[ _-]?key|credential|password|passkey|bearer|token)\b", re.I)
SALES_REQUEST = re.compile(r"\b(sales|revenue|sold|takings|transactions|orders|gross|net sales)\b", re.I)
REGISTER_DETAIL = """
CREATE TABLE IF NOT EXISTS register_detail(
  item TEXT PRIMARY KEY, sku TEXT, hidden INTEGER NOT NULL, available INTEGER NOT NULL, test INTEGER NOT NULL
);
"""
STORE = """
CREATE TABLE IF NOT EXISTS turn(id INTEGER PRIMARY KEY, response TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS change(
  id INTEGER PRIMARY KEY, item TEXT NOT NULL, before INTEGER NOT NULL, after INTEGER NOT NULL,
  revision INTEGER NOT NULL, date TEXT NOT NULL, expires REAL NOT NULL,
  state TEXT NOT NULL DEFAULT 'preview', applied_at TEXT, undone_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_preview ON change(state) WHERE state='preview';
CREATE TABLE IF NOT EXISTS upload(id INTEGER PRIMARY KEY, date TEXT NOT NULL, bytes BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS listing(
  id INTEGER PRIMARY KEY, photo INTEGER NOT NULL REFERENCES upload(id), title TEXT NOT NULL,
  quantity INTEGER, cost INTEGER, price INTEGER NOT NULL, date TEXT NOT NULL, expires REAL NOT NULL,
  state TEXT NOT NULL DEFAULT 'preview', applied_at TEXT, undone_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_listing_preview ON listing(state) WHERE state='preview';
""" + REGISTER_DETAIL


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
        "catalog": {"operation", "source"},
        "inventory": {"operation", "view"},
        "history": {"operation"},
        "sales": {"operation"},
        "preview_price": {"operation", "item", "cents"},
        "preview_listing": {"operation", "name", "quantity", "cost_cents", "price_cents"},
        "unknown": {"operation"},
    }
    if type(value) is not dict or type(value.get("operation")) is not str:
        raise ValueError("Unknown tool")
    operation = value["operation"]
    if set(value) != schemas.get(operation):
        raise ValueError("Invalid tool fields")
    for field, entry in value.items():
        if field in {"cents", "price_cents", "cost_cents", "quantity"}:
            if entry is None and operation == "preview_listing":
                continue
            if type(entry) is not int or not 1 <= entry <= CENT_LIMIT:
                raise ValueError("Invalid number")
        elif (not isinstance(entry, str) or len(entry) > 160
              or not entry.strip() and field not in {"name", "item"}):
            raise ValueError("Invalid text argument")
    if operation == "find_item" and value["field"] not in FIELDS:
        raise ValueError("Unknown field")
    if operation == "catalog" and value["source"] not in {"register", "website", "drafts"}:
        raise ValueError("Unknown catalog")
    if operation == "inventory" and value["view"] not in {"low", "hidden", "test"}:
        raise ValueError("Unknown inventory view")
    return value


class Shop:
    def __init__(self, directory):
        directory = Path(directory)
        if not (directory / "manifest.json").is_file():
            raise ValueError("A complete practice snapshot is required.")
        self.db = sqlite3.connect((directory / "practice.sqlite3").as_uri() + "?mode=rw", uri=True)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA trusted_schema=OFF")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(STORE)

    def close(self):
        self.db.close()

    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        return self.db

    def items(self):
        return self.db.execute(
            "SELECT item.*,sku,hidden,available,test FROM item "
            "LEFT JOIN register_detail ON register_detail.item=item.key ORDER BY name,source,key"
        ).fetchall()

    def matching_register(self, text):
        matches = []
        for row in self.items():
            if row["source"] != "Register cache":
                continue
            for alias in (row["name"], row["sku"]):
                if span := mention(text, alias):
                    matches.append((row, span))
        # A longer exact label may contain a shorter product's full name.
        return [(row, span) for row, span in matches if not any(
            other.start() <= span.start() and other.end() >= span.end()
            and len(other[0]) > len(span[0]) for _, other in matches)]

    @staticmethod
    def register_status(row):
        return ", ".join(label for label, marked in (
            ("hidden", row["hidden"]), ("test item", row["test"]), ("unavailable", row["available"] == 0)
        ) if marked)

    def card(self, row, field):
        source = row["source"]
        when = row["as_of"]
        facts = []
        if field == "all" and when and row["sku"]:
            facts.append(fact("SKU", row["sku"], when, source))
        if status := self.register_status(row):
            if when:
                facts.append(fact("Register status", status, when, source))
        metadata_count = len(facts)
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
        has_data = len(facts) > metadata_count or (field == "all" and facts)
        return reply(row["name"] if has_data else f"{row['name']}. {UNKNOWN}", facts,
                     photo=f"photo/{photo}" if photo and field in {"all", "website"} else None)

    def find_item(self, text, name, field):
        where = {"price": {"Register cache"}, "stock": {"Register cache"},
                 "website": {"Local website catalog"}, "cost": SOURCES, "all": SOURCES}[field]
        if normalized(name) in UNNAMED or not mention(text, name):
            return reply("Which item do you mean? Give its name or SKU.")
        words = normalized(name).split()
        if not words:
            return reply("Which item do you mean? Give its name or SKU.")
        candidates = [row for row in self.items() if row["source"] in where]
        rows = [row for row in candidates if normalized(row["name"]) == normalized(name)
                or (row["sku"] or "").casefold() == name.casefold()]
        if not rows:
            rows = [row for row in candidates if set(words).issubset(normalized(row["name"]).split())]
        if field == "all" and sum(row["source"] == "Register cache" for row in rows) == 1:
            rows = [row for row in rows if row["source"] == "Register cache"]
        if len(rows) == 1:
            return self.card(rows[0], field)
        if not rows:
            return reply(UNKNOWN)
        return reply("Which listing did you mean?", choices=[
            {"item": row["key"], "label": f"{row['name']} · {row['source']}", "field": field} for row in rows[:8]
        ])

    def find_page(self, query):
        query = normalized(query)
        if query in {"home page", "homepage"}:
            query = "home"
        if not query:
            return reply("Which website page should I look up?")
        facts = []
        for entry in self.db.execute("SELECT * FROM page ORDER BY source='Local website pages' DESC,source,path"):
            headings = json.loads(entry["headings"])
            path = "home" if entry["path"] == "index.html" else entry["path"].removesuffix("/index.html")
            if any(query in normalized(value) for value in [path, *headings]) or query in {"pages", "website"}:
                facts.append(fact(path, " · ".join(headings[:4]), entry["as_of"], entry["source"]))
        return reply("Headings in the website copy." if facts else UNKNOWN, facts[:8])

    def catalog(self, source):
        if source == "drafts":
            return self.drafts()
        source_name = "Register cache" if source == "register" else "Local website catalog"
        rows = [row for row in self.items() if row["source"] == source_name and row["as_of"]]
        facts = [fact(row["name"], self.register_status(row) or "Item", row["as_of"], source_name)
                 for row in rows[:12]]
        return reply("First items in the copy. Ask for a product by name or SKU." if facts else UNKNOWN, facts)

    def drafts(self, before=None):
        listings = self.db.execute(
            "SELECT * FROM listing WHERE state='applied' AND (? IS NULL OR id < ?) ORDER BY id DESC LIMIT 9",
            (before, before),
        ).fetchall()
        facts = [fact(f"{row['title']} · #{row['id']}", money(row["price"]), row["applied_at"], "Practice listing")
                 for row in listings[:8]]
        if before is None and len(facts) < 8:
            history = self.db.execute(
                "SELECT * FROM history WHERE kind='Draft history' ORDER BY as_of DESC LIMIT ?", (8 - len(facts),)
            ).fetchall()
            facts.extend(fact("Saved draft", row["status"], row["as_of"], "Snapshot of Hass history")
                         for row in history)
        undos = [{"id": f"listing:{row['id']}", "label": f"Undo listing #{row['id']}: {row['title']}"}
                 for row in listings[:8]]
        return reply("Drafts in this copy." if facts else "There are no saved drafts on this page.",
                     facts, undos=undos, older_drafts=listings[7]["id"] if len(listings) > 8 else None,
                     newest_drafts=before is not None)

    def inventory(self, view):
        rows = [row for row in self.items() if row["source"] == "Register cache"]
        if view == "low":
            dated = [row for row in rows if row["stock"] is not None and row["stock_at"]
                     and not row["hidden"] and not row["test"] and row["available"] != 0]
            low = sorted((row for row in dated if 0 <= Decimal(row["stock"]) <= 5),
                         key=lambda row: Decimal(row["stock"]))
            facts = [fact(row["name"], row["stock"] + (f" {row['unit']}" if row["unit"] else ""),
                          row["stock_at"], "Register cache") for row in low[:12]]
            title = "First items at five or fewer in the latest saved stock readings." if facts else (
                "No items at five or fewer in the saved stock readings." if dated else "There are no dated stock readings.")
            return reply(title, facts)
        facts = [fact(row["name"], " · ".join(filter(None, (row["sku"], self.register_status(row)))),
                      row["as_of"], "Register cache") for row in rows if row[view] and row["as_of"]]
        return reply(f"{'Hidden' if view == 'hidden' else 'Test'} items in the copy." if facts else
                     "The copy has no reviewed items with that status.", facts[:12])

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
        matches = self.matching_register(text)
        if len({row["key"] for row, _ in matches}) != 1:
            return reply("Which register item should change? Give one exact item name or SKU.")
        row, span = matches[0]
        if (not any(proposed["item"].casefold() == (alias or "").casefold()
                    for alias in (row["name"], row["sku"]))
                or price_change_amount(text, span, row["unit"]) != proposed["cents"]):
            return reply("Give the exact register name or SKU and one new dollar price, such as “set ITEM to 6.50”.")
        cents = proposed["cents"]
        if row["price"] is None or not row["as_of"]:
            return reply("I need a dated starting price before I can prepare a change.")
        if cents == row["price"]:
            return self.card(row, "price")
        created = clock()
        revision = row["revision"]
        cursor = self.db.execute("INSERT INTO change(item,before,after,revision,date,expires) VALUES (?,?,?,?,?,?)",
                                 (row["key"], row["price"], cents, revision, created, time() + 600))
        unit = f" per {row['unit']}" if row["unit"] else ""
        status = self.register_status(row)
        identity = " · ".join(part for part in (row["name"], row["sku"], status) if part)
        prior = "Practice register" if revision else row["source"]
        return reply(f"Change the practice register price for {identity}{unit}?", [
            fact("From", money(row["price"]), row["as_of"], prior),
            fact("To", money(cents), created, "Proposed practice price"),
        ], preview=cursor.lastrowid)

    def turn(self, message, proposed, photo=None):
        with self.transaction():
            self.supersede()
            attached = isinstance(photo, bytes)
            if attached:
                photo = self.db.execute("INSERT INTO upload(date,bytes) VALUES (?,?)", (clock(), photo)).lastrowid
            if not photo and SALES_REQUEST.search(message):
                result = reply(SALES)
            else:
                try:
                    args = plan(proposed)
                except ValueError:
                    args = {"operation": "unknown"}
                if attached and args["operation"] != "preview_listing":
                    args = {"operation": "photo_question"}
                match args["operation"]:
                    case "find_item":
                        result = self.find_item(message, args["item"], args["field"])
                    case "find_page":
                        result = self.find_page(args["query"])
                    case "history":
                        result = self.history()
                    case "catalog":
                        result = self.catalog(args["source"])
                    case "inventory":
                        result = self.inventory(args["view"])
                    case "sales":
                        result = reply(SALES)
                    case "preview_price":
                        result = self.preview(message, args)
                    case "preview_listing":
                        result = self.preview_listing(message, args, photo)
                    case "photo_question":
                        result = self.listing_question(photo)
                    case _:
                        result = reply("I couldn’t match that to a practice task. Try a product name, a website "
                                       "page, recent activity, or a product photo with its selling price.")
            self.record(result)
        return result

    def supersede(self):
        self.db.execute("UPDATE change SET state='superseded' WHERE state='preview'")
        self.db.execute("UPDATE listing SET state='superseded' WHERE state='preview'")

    def record(self, response):
        self.db.execute("INSERT INTO turn(response) VALUES (?)", (json.dumps(response),))

    def act(self, action, ref):
        if isinstance(ref, str):
            return self.act_listing(action, int(ref.removeprefix("listing:")))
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

    def listing_question(self, photo, text="What’s the product and what should it sell for?"):
        return reply(text, photo=f"upload/{photo}", attachment=photo)

    def preview_listing(self, text, args, photo):
        if not photo:
            return reply("Which product photo should go on the listing? Attach it with the selling price.")
        title = args["name"].strip()
        values = listing_values(text, title)
        if not values or values != (args["quantity"], args["cost_cents"], args["price_cents"]):
            return self.listing_question(photo, "What should one item sell for? Give one price and put the "
                                                "purchase amount and quantity separately.")
        date = clock()
        quantity, cost, price = values
        title = title or "Untitled product"
        cursor = self.db.execute(
            "INSERT INTO listing(photo,title,quantity,cost,price,date,expires) VALUES (?,?,?,?,?,?,?)",
            (photo, title, quantity, cost, price, date, time() + 600),
        )
        listing = self.db.execute("SELECT * FROM listing WHERE id=?", (cursor.lastrowid,)).fetchone()
        return self.listing_card(listing)

    def listing_card(self, row):
        ref = f"listing:{row['id']}"
        text, when = {
            "preview": ("Save this practice listing?", row["date"]),
            "applied": ("Checked the saved practice listing.", row["applied_at"]),
            "undone": ("Checked that the practice listing was removed.", row["undone_at"]),
        }[row["state"]]
        facts = [fact("Product", row["title"], when, "Practice listing"),
                 fact("Selling price", money(row["price"]), when, "Practice listing")]
        if row["quantity"] is not None:
            facts.append(fact("Quantity bought", row["quantity"], row["date"], "Owner caption · private"))
        if row["cost"] is not None:
            facts.append(fact("Purchase amount as entered", money(row["cost"]), row["date"], "Owner caption · private"))
        return reply(text, facts, photo=f"upload/{row['photo']}", preview_kind="listing",
                     preview=ref if row["state"] == "preview" else None,
                     undo=ref if row["state"] == "applied" else None)

    def act_listing(self, action, ref):
        with self.transaction():
            row = self.db.execute("SELECT * FROM listing WHERE id=?", (ref,)).fetchone()
            if row is None:
                return reply("I could not find that practice preview.")
            if (action, row["state"]) in {("yes", "applied"), ("undo", "undone")}:
                return self.listing_card(row)
            if action == "yes" and row["state"] == "preview" and row["expires"] > time():
                state, field = "applied", "applied_at"
            elif action == "undo" and row["state"] == "applied":
                state, field = "undone", "undone_at"
            else:
                return reply("That preview or undo is no longer available.")
            date = clock()
            self.db.execute(f"UPDATE listing SET state=?, {field}=? WHERE id=?", (state, date, ref))
            checked = self.db.execute("SELECT * FROM listing WHERE id=?", (ref,)).fetchone()
            if checked["state"] != state or checked[field] != date:
                raise sqlite3.IntegrityError("Practice listing readback failed.")
            result = self.listing_card(checked)
            self.record(result)
            return result
