"""Typed tools and a transactionally verified practice register."""

from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3
from time import time

from guards import CENT_LIMIT, PRIVACY, evidence, mention, money_role, register_change, selling_amount, uncovered, without_quotes


UNKNOWN = "I do not know from this copy."
SALES = "Sales are missing from this copy. I do not know the sales totals."
FIELDS = {"all", "price", "cost", "stock", "website"}
UNNAMED = {"", "item", "the item", "product", "the product", "this", "that", "it", "stock", "price", "cost"}
SOURCES = {"Register cache", "Local website catalog", "Archived catalog candidates"}
ASK = {"item": "Which item do you mean? Give its name or SKU.",
       "product": "What product is shown in the photo?",
       "price": "What should one item sell for?",
       "photo": "Which product photo should go on the listing?",
       "reference": "Which practice number or listing title do you mean?",
       "revision": "What should I change on the practice preview?"}
UNAVAILABLE = {
    "live": "This practice copy cannot change the shop, make payments or send messages. No change was made.",
    "removal": "I can undo a saved practice listing. I cannot remove shop records. No change was made.",
    "unsupported": "I can’t complete that request with this practice copy. No change was made.",
}
OPTIONS = {"field": FIELDS, "source": {"register", "website", "drafts"}, "view": {"low", "hidden", "test"},
           "intent": {"status", "approve", "undo", "remove"}, "missing": ASK, "reason": UNAVAILABLE}
TOOLS = {name: set(fields.split()) for name, fields in {
    "find_item": "item field", "find_page": "query", "catalog": "source", "inventory": "view", "history": "",
    "sales": "", "preview_price": "item price", "preview_listing": "name quantity cost price",
    "receipt": "intent reference", "ask": "missing", "unavailable": "reason",
}.items()}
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
CREATE TABLE IF NOT EXISTS photo_note(
  photo INTEGER PRIMARY KEY REFERENCES upload(id), title TEXT, quantity INTEGER, cost INTEGER, price INTEGER
);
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
    """Reject extra fields and keep write authority out of model actions."""
    if type(value) is not dict or type(value.get("operation")) is not str:
        raise ValueError("Unknown tool")
    operation = value["operation"]
    if operation not in TOOLS or value.keys() - {"operation"} != TOOLS[operation]:
        raise ValueError("Invalid tool fields")
    for field, entry in value.items():
        if field in {"price", "cost", "quantity"}:
            if entry is None and operation == "preview_listing":
                continue
            if (not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[0], str)
                    or not 1 <= len(entry[0]) <= 100 or type(entry[1]) is not int or not 1 <= entry[1] <= CENT_LIMIT):
                raise ValueError("Invalid number evidence")
        elif (not isinstance(entry, str) or len(entry) > 160 or PRIVACY.search(entry)
              or field in OPTIONS and entry not in OPTIONS[field]):
            raise ValueError("Invalid argument")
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
        name = re.sub(r"^sku\s+", "", name, flags=re.I)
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

    def preview(self, text, proposed, pending):
        target = re.sub(r"^sku\s+", "", proposed["item"].strip(), flags=re.I)
        matches = self.matching_register(text)
        if pending and not matches:
            matches = [(row, None) for row in self.items() if row["key"] == pending["item"]]
        if len({row["key"] for row, _ in matches}) != 1:
            return reply("Which register item should change? Give one exact item name or SKU.")
        row, span = matches[0]
        if ((span or target) and not any(target.casefold() == alias.casefold()
                                         for alias in (row["name"], row["sku"]) if alias)):
            return reply("Which register item should change? Give its exact name or SKU.")
        price = evidence(text, proposed["price"], kind="money", unit=row["unit"])
        if (not price or re.search(r"\bby\s*$", text[:price.start()], re.I)
                or any(match and price.start() < match.end() and match.start() < price.end()
                             for _, match in matches)
                or not register_change(without_quotes(text, [price, *(match for _, match in matches)]), pending)):
            return reply("What single new price should I use for this register item?")
        if (row["unit"] and row["unit"].casefold() in {"lb", "lbs", "pound", "kg", "oz", "g", "gram"}
                and re.search(r"\b(?:each|apiece)\b", text[price.end():], re.I)):
            return reply(f"The register prices this by {row['unit']}. What price should I use per {row['unit']}?")
        cents = proposed["price"][1]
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
            fact("To", money(cents), created, f"Practice price #{cursor.lastrowid}"),
        ], preview=cursor.lastrowid)

    def pending(self, table):
        return self.db.execute(f"SELECT * FROM {table} WHERE state='preview' AND expires>?", (time(),)).fetchone()

    def context(self):
        if row := self.pending("change"):
            item = self.db.execute("SELECT name FROM item WHERE key=?", (row["item"],)).fetchone()
            return {"pending_register_price": item["name"], "practice_number": f"price:{row['id']}"}
        if row := self.pending("listing"):
            return {"pending_listing": row["title"], "practice_number": f"listing:{row['id']}"}
        return {}

    def turn(self, message, proposed, photo=None, label=""):
        with self.transaction():
            attached = isinstance(photo, bytes)
            pending_price, pending_listing = self.pending("change"), self.pending("listing")
            if attached:
                photo = self.db.execute("INSERT INTO upload(date,bytes) VALUES (?,?)", (clock(), photo)).lastrowid
            try:
                args = plan(proposed)
            except ValueError:
                args = {"operation": "offline"}
            if args["operation"] != "receipt" or attached:
                self.supersede()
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
                    result = self.preview(message, args, None if attached else pending_price)
                case "preview_listing":
                    result = self.preview_listing(message, args, photo, label)
                case "receipt":
                    result = self.check_receipt(message, args, pending_price, pending_listing)
                case "ask":
                    result = self.listing_question(photo, ASK[args["missing"]])
                case "unavailable":
                    result = reply(UNAVAILABLE[args["reason"]])
                case _:
                    result = self.listing_question(photo, "I couldn’t read that request just now. Please try it again.")
            self.record(result)
        return result

    def supersede(self):
        now = time()
        for table in ("change", "listing"):
            self.db.execute(f"UPDATE {table} SET state=CASE WHEN expires<=? THEN 'expired' ELSE 'superseded' END "
                            "WHERE state='preview'", (now,))

    def record(self, response):
        self.db.execute("INSERT INTO turn(response) VALUES (?)", (json.dumps(response),))

    def act(self, action, ref):
        listing = isinstance(ref, str)
        table = "listing" if listing else "change"
        number = int(ref.removeprefix("listing:")) if listing else ref
        render = self.listing_card if listing else self.receipt
        with self.transaction():
            row = self.db.execute(f"SELECT * FROM {table} WHERE id=?", (number,)).fetchone()
            if not row:
                return reply("I could not find that practice preview.")
            if (action, row["state"]) in {("yes", "applied"), ("undo", "undone")}:
                return render(row)
            if action == "yes" and row["state"] == "preview" and row["expires"] > time():
                state, field = "applied", "applied_at"
            elif action == "undo" and row["state"] == "applied":
                state, field = "undone", "undone_at"
            else:
                return reply("That preview or undo is no longer available.")
            date = clock()
            if not listing and not self.write_price(row, date, undo=action == "undo"):
                return reply("The practice price changed in the meantime. No change was made.")
            self.db.execute(f"UPDATE {table} SET state=?, {field}=? WHERE id=?", (state, date, number))
            checked = self.db.execute(f"SELECT * FROM {table} WHERE id=?", (number,)).fetchone()
            if (checked["state"], checked[field]) != (state, date):
                raise sqlite3.IntegrityError("Practice receipt readback failed.")
            result = render(checked)
            self.record(result)
        return result

    def write_price(self, row, date, *, undo):
        before, after, revision = row["before"], row["after"], row["revision"]
        if undo:
            before, after, revision = after, before, revision + 1
        item = row["item"]
        cursor = self.db.execute(
            "UPDATE item SET price=?, as_of=?, revision=revision+1 "
            "WHERE key=? AND source='Register cache' AND price=? AND revision=?",
            (after, date, item, before, revision),
        )
        if cursor.rowcount != 1:
            return False
        checked = self.db.execute("SELECT price,revision FROM item WHERE key=?", (item,)).fetchone()
        if tuple(checked) != (after, revision + 1):
            raise sqlite3.IntegrityError("Practice price readback failed.")
        return True

    def receipt(self, receipt):
        row = self.db.execute("SELECT name,price,revision FROM item WHERE key=?", (receipt["item"],)).fetchone()
        restored = receipt["state"] == "undone"
        shown = receipt["before"] if restored else receipt["after"]
        revision = receipt["revision"] + (2 if restored else 1)
        current = row["price"] == shown and row["revision"] == revision
        message = "Checked the restored price." if restored else "Checked the changed practice price."
        return reply(message if current else "This receipt records an earlier practice change.", [
            fact(row["name"], money(shown), receipt["undone_at"] if restored else receipt["applied_at"],
                 f"Practice price:{receipt['id']}"),
        ], undo=receipt["id"] if current and not restored else None)

    def listing_question(self, photo, text):
        return reply(text, **({"photo": f"upload/{photo}", "attachment": photo} if photo else {}))

    def preview_listing(self, text, args, photo, label):
        if not photo:
            return reply(ASK["photo"])
        note = self.db.execute("SELECT * FROM photo_note WHERE photo=?", (photo,)).fetchone()
        proposed = args["name"].strip()
        title_in_text = mention(text, proposed)
        title = proposed if title_in_text or mention(label, proposed) else None
        if not proposed and note:
            title = note["title"]
        if title and normalized(title) in UNNAMED | {"untitled", "untitled product", "product photo"}:
            title = None
        amounts = [args["quantity"], args["cost"], args["price"]]
        spans = [evidence(text, entry, kind=kind) for entry, kind in zip(amounts, ("count", "money", "money"))]
        for i, (entry, span) in enumerate(zip(amounts, spans)):
            if entry and (not span or any(other and span.start() < other.end() and other.start() < span.end()
                                          for other in (title_in_text, *spans[:i]))):
                question = ("How many pieces did you buy?", "What purchase amount should I record?",
                            ASK["price"])[i]
                return self.listing_question(photo, question)
        remainder = without_quotes(text, [title_in_text, *spans])
        if spans[1] and money_role(text, spans[1]) == "selling":
            return self.listing_question(photo, "What purchase amount should I record?")
        if spans[2] and not selling_amount(text, spans[2], remainder, note):
            return self.listing_question(photo, ASK["price"])
        if uncovered(remainder):
            return self.listing_question(photo, "Which figures should I use for this listing?")
        quantity, cost, price = [entry[1] if entry else note[field] if note else None
                                 for field, entry in zip(("quantity", "cost", "price"), amounts)]
        self.db.execute("INSERT OR REPLACE INTO photo_note VALUES (?,?,?,?,?)", (photo, title, quantity, cost, price))
        if not title:
            return self.listing_question(photo, ASK["product"])
        if price is None:
            return self.listing_question(photo, ASK["price"])
        date = clock()
        cursor = self.db.execute(
            "INSERT INTO listing(photo,title,quantity,cost,price,date,expires) VALUES (?,?,?,?,?,?,?)",
            (photo, title, quantity, cost, price, date, time() + 600),
        )
        listing = self.db.execute("SELECT * FROM listing WHERE id=?", (cursor.lastrowid,)).fetchone()
        return self.listing_card(listing)

    def check_receipt(self, text, args, pending_price, pending_listing):
        intent, reference = args["intent"], args["reference"].strip()
        if reference and not mention(text, reference):
            return reply(ASK["reference"])
        ref = re.fullmatch(r"(?:(listing|price):|#)?([1-9]\d{0,17})", reference, re.I | re.ASCII)
        matches = []
        if ref:
            kind, number = ref.groups()
            for table, alias in (("change", "price"), ("listing", "listing")):
                if kind and alias != kind.casefold():
                    continue
                row = self.db.execute(f"SELECT * FROM {table} WHERE id=?", (int(number),)).fetchone()
                if row:
                    matches.append((table, row))
        elif intent == "remove" and reference:
            matches = [("listing", row) for row in self.db.execute(
                "SELECT * FROM listing WHERE title=? COLLATE NOCASE AND state IN ('applied','preview')", (reference,))]
        elif not reference and intent == "approve":
            matches = [(table, row) for table, row in (("change", pending_price), ("listing", pending_listing)) if row]
        if len(matches) > 1 or not reference and not matches:
            return reply(ASK["reference"])
        if not matches:
            message = "I can only remove a named practice listing that I can find." if intent == "remove" else (
                "I can’t verify that code in this copy.")
            return reply(f"{message} No change was made.")
        table, row = matches[0]
        if intent == "remove" and table != "listing":
            return reply(UNAVAILABLE["removal"])
        ref = f"{'listing' if table == 'listing' else 'price'}:{row['id']}"
        if row["state"] in {"applied", "undone"}:
            card = self.listing_card(row) if table == "listing" else self.receipt(row)
            if intent in {"undo", "remove"} and row["state"] == "applied":
                card["text"] = ("Tap Undo to reverse this practice change." if card.get("undo") else
                                "A newer practice change prevents undo. No change was made.")
            return card
        if row["state"] == "preview" and row["expires"] > time():
            if intent in {"undo", "remove"}:
                self.supersede()
                return reply(f"Discarded the unsaved {ref} preview. No saved change was made.")
            if table == "listing":
                return self.listing_card(row)
            item = self.db.execute("SELECT name,unit FROM item WHERE key=?", (row["item"],)).fetchone()
            measure = f" per {item['unit']}" if item["unit"] else ""
            return reply(f"Tap Yes to change {item['name']}{measure} in the practice register.", [
                fact("From", money(row["before"]), row["date"], f"Practice preview {ref}"),
                fact("To", money(row["after"]), row["date"], f"Practice preview {ref}"),
            ], preview=row["id"])
        state = "expired" if row["state"] == "preview" else row["state"]
        return reply(f"The practice preview was {state}. No change was made.",
                     [fact("Practice number", ref, row["date"], "Practice preview")])

    def listing_card(self, row):
        ref = f"listing:{row['id']}"
        text, when = {
            "preview": ("Save this practice listing?", row["date"]),
            "applied": ("Checked the saved practice listing.", row["applied_at"]),
            "undone": ("Checked that the practice listing was removed.", row["undone_at"]),
        }[row["state"]]
        facts = [fact("Product", row["title"], when, f"Practice {ref}"),
                 fact("Selling price", money(row["price"]), when, f"Practice {ref}")]
        if row["quantity"] is not None:
            facts.append(fact("Quantity bought", row["quantity"], row["date"], "Owner caption · private"))
        if row["cost"] is not None:
            facts.append(fact("Purchase amount as entered", money(row["cost"]), row["date"], "Owner caption · private"))
        return reply(text, facts, photo=f"upload/{row['photo']}", preview_kind="listing",
                     attachment=row["photo"] if row["state"] == "preview" else None,
                     preview=ref if row["state"] == "preview" else None,
                     undo=ref if row["state"] == "applied" else None)
