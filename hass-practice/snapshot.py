"""Produce a dated, filtered source snapshot. The serving process never imports this."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import stat
import sqlite3
from picture import webp


SAFE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}")
PHOTO = re.compile(r"(?:assets/)?products/(?:photo-product-[0-9]+|[a-z0-9-]+)\.(?:webp|jpg|jpeg|png)")
CONTACT = re.compile(r"@|https?://|(?:\d[() .+\-]*){7}|\b(?:password|passkey|bearer|secret|token)\b", re.I)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None and len(value) != 10:
            return None
        return parsed.isoformat() if parsed.tzinfo else parsed.date().isoformat()
    except ValueError:
        return None


def label(value, limit=140):
    if isinstance(value, str):
        value = " ".join(value.split())
        if 0 < len(value) <= limit and value.isprintable() and not CONTACT.search(value):
            return value
    return None


def amount(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    raw = str(value)
    if not re.fullmatch(r"-?[0-9]{1,9}(?:\.[0-9]{1,6})?", raw):
        return None
    return format(Decimal(raw), "f")


def regular(path):
    return path == path.resolve() and path.is_file()


def source_time(path):
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")


def read_bytes(path, limit=16_000_000):
    if not regular(path):
        raise ValueError("Source must be a regular file within its declared root.")
    with path.open("rb") as handle:
        before = os.fstat(handle.fileno())
        data = handle.read(limit + 1)
        after = os.fstat(handle.fileno())
    current = path.stat()
    if (len(data) > limit or before.st_size != len(data) or
            (before.st_ino, before.st_mtime_ns) != (after.st_ino, after.st_mtime_ns) or
            (after.st_ino, after.st_mtime_ns) != (current.st_ino, current.st_mtime_ns)):
        raise ValueError("Source changed during reading or exceeds the size limit.")
    return data, datetime.fromtimestamp(before.st_mtime, timezone.utc).isoformat(timespec="seconds")


def backup(path, target):
    if not regular(path):
        raise ValueError("SQLite source must be a regular file.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as source:
        source.execute("PRAGMA query_only=ON")
        source.execute("PRAGMA trusted_schema=OFF")
        source.execute("BEGIN")
        source.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        source.backup(target)
    target.execute("PRAGMA query_only=ON")
    target.execute("PRAGMA trusted_schema=OFF")


def has_table(db, name):
    row = db.execute("SELECT type FROM sqlite_schema WHERE name=?", (name,)).fetchone()
    return row is not None and row[0] == "table"


def put_entry(manifest, kind, path, when, rows, omitted, result="included"):
    manifest["sources"].append(dict(kind=kind, source=str(path), as_of=when, rows=rows,
                                    omitted=omitted, result=result))


def clover(path, output, manifest):
    if not regular(path):
        put_entry(manifest, "Register items and stock history", path, None, 0, "Cache unavailable", "missing")
        return
    with closing(sqlite3.connect(":memory:")) as raw:
        backup(path, raw)
        observed = raw.execute("SELECT value FROM meta WHERE key='asOf'").fetchone()
        when = timestamp(observed[0]) if observed else None
        rows = raw.execute(
            "SELECT id, name, price_cents, price_type, unit_name, stock, stock_modified, hidden, available FROM items"
        ).fetchall()
        ids = {}
        for upstream_id, name, cents, price_type, unit, stock, stock_ms, hidden, available in rows:
            safe_name = label(name)
            if not safe_name or hidden or not available:
                continue
            key = f"register:{len(ids) + 1}"
            ids[upstream_id] = key
            stock_at = when
            if type(stock_ms) is int and 0 < stock_ms <= 4_102_444_800_000:
                stock_at = datetime.fromtimestamp(stock_ms / 1000, timezone.utc).isoformat(timespec="seconds")
            valid_price = type(cents) is int and 0 <= cents <= 10_000_000 and price_type in {"FIXED", "PER_UNIT"}
            output.execute("INSERT INTO item VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (key, safe_name, label(unit, 40), cents if valid_price else None, amount(stock), when,
                            stock_at, "Register cache", None, 0))
        history_sql = "SELECT taken, id, stock FROM snapshots ORDER BY taken"
        history = [(ids[key], stamp, count) for taken, key, stock in raw.execute(history_sql)
                   if key in ids and (stamp := timestamp(taken)) and (count := amount(stock)) is not None]
        output.executemany("INSERT INTO stock_history VALUES (?,?,?)", history)
    put_entry(manifest, "Register items", path, when, len(ids),
              "Merchant/environment, item IDs, SKUs, categories and hidden/unavailable rows. "
              f"{len(rows) - len(ids)} restricted or invalid rows.")
    put_entry(manifest, "Register stock history", path, when, len(history),
              "Restricted items and sync marker rows. Stock observations are not sales.")


def website(path, site_name, prefix, output, manifest):
    if not regular(path):
        put_entry(manifest, "Website catalog", path, None, 0, "Catalog missing", "missing")
        return {}
    raw, when = read_bytes(path)
    text = raw.decode()
    if path.suffix == ".js":
        match = re.match(r"\s*(?:const\s+catalog|window\.AVO_CATALOG)\s*=\s*", text)
        if not match:
            raise ValueError("Unrecognized catalog format.")
        entries, _ = json.JSONDecoder().raw_decode(text[match.end():])
    else:
        entries = json.loads(text)
    if not isinstance(entries, list):
        raise ValueError("Unrecognized catalog rows.")
    keys = {}
    photos = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        item_id, name = entry.get("id"), label(entry.get("name"))
        if not isinstance(item_id, str) or not SAFE_ID.fullmatch(item_id) or not name or item_id in keys:
            continue
        if prefix == "web" and entry.get("status") not in {
                None, "live", "active", "published", "listed", "in-stock", "confirmed", "ready"}:
            continue
        key = f"{prefix}:{len(keys) + 1}"
        keys[item_id] = key
        photo = entry.get("image") or entry.get("photo")
        if isinstance(photo, str):
            photo = photo.removeprefix("./").removeprefix("/")
        image = None
        if prefix == "web" and isinstance(photo, str) and PHOTO.fullmatch(photo):
            asset = path.parent / (photo if photo.startswith("assets/") else "assets/" + photo)
            if regular(asset):
                image = str(asset.relative_to(path.parent))
                photos.add((image, asset))
        # Archived catalog prices are not evidence of the register's current price.
        output.execute("INSERT INTO item VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (key, name, label(entry.get("unit"), 40), None, None, when, None, site_name, image, 0))
    count = 0
    for image, asset in sorted(photos):
        try:
            content, photo_date = read_bytes(asset)
            clean = webp(content)
        except (OSError, ValueError):
            output.execute("UPDATE item SET photo=NULL WHERE source=? AND photo=?", (site_name, image))
            continue
        asset_id = f"{prefix}-{count + 1}"
        output.execute("INSERT INTO photo VALUES (?,?,?,?)", (asset_id, site_name, photo_date, clean))
        output.execute("UPDATE item SET photo=? WHERE source=? AND photo=?", (asset_id, site_name, image))
        count += 1
    put_entry(manifest, site_name, path, when, len(keys),
              f"{len(entries)-len(keys)} unlisted, invalid or restricted rows. Free-text notes, identity fields, "
              "historical prices without confirmed applicability and stock promises omitted.")
    put_entry(manifest, "Reviewed listing photos", path.parent / "assets/products", when, count,
              "Only catalog-linked photos, resized and stripped of metadata. Other images need product/privacy review.")
    return keys


class Headings(HTMLParser):
    def __init__(self):
        super().__init__()
        self.heading = None
        self.parts = []
        self.headings = []

    def handle_starttag(self, tag, attrs):
        if tag in ("title", "h1", "h2"):
            self.heading, self.parts = tag, []

    def handle_data(self, data):
        if self.heading:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if self.heading == tag:
            if value := label(" ".join(self.parts)):
                self.headings.append(value)
            self.heading = None


def pages(root, paths, output, manifest, source):
    count = 0
    dates = []
    for relative in paths:
        path = root / relative
        if not regular(path):
            continue
        content, when = read_bytes(path)
        parser = Headings()
        parser.feed(content.decode(errors="replace"))
        checked = list(dict.fromkeys(parser.headings))
        if checked:
            output.execute("INSERT INTO page VALUES (?,?,?,?)", (relative, source, when, json.dumps(checked)))
            dates.append(when)
            count += 1
    put_entry(manifest, source, root, max(dates, default=None), count,
              "Title and headings from enumerated public pages. HTML, contact blocks, forms, scripts and "
              "subscriber data omitted. Headings are not evidence of opening hours or event dates.",
              "included" if count else "missing")


def conversation(path, site_ids, output, manifest):
    if not regular(path):
        put_entry(manifest, "Saved cost, draft and request history", path, None, 0, "Source unavailable", "missing")
        return
    with closing(sqlite3.connect(":memory:")) as raw:
        backup(path, raw)
        costs = []
        if has_table(raw, "memory"):
            rows = raw.execute("SELECT key, value, created_at FROM memory WHERE key GLOB 'cost.*' "
                               "AND superseded_at IS NULL AND forgotten_at IS NULL AND kind='fact' "
                               "AND source LIKE 'owner-stated:%'")
            for key, value, created in rows:
                match = re.fullmatch(r"([0-9]{1,7}(?:\.[0-9]{1,2})?) for ([1-9][0-9]{0,5})", value)
                if key[5:] in site_ids and match and (when := timestamp(created)):
                    unit_cost = Decimal(match[1]) / Decimal(match[2])
                    costs.append((site_ids[key[5:]], match[1], int(match[2]), format(unit_cost, ".6f"), when))
        output.executemany("INSERT OR IGNORE INTO cost VALUES (?,?,?,?,?)", costs)
        put_entry(manifest, "Saved purchase cost", path, max((row[-1] for row in costs), default=None), len(costs),
                  "Only active owner-stated costs joined to listed shop items. Owner identity, message references "
                  "and unrelated memory omitted.")
        for kind, query, statuses in (
            ("Draft history", "SELECT created_at,state FROM drafts",
             {"needs-details", "proposed", "rejected", "expired", "approved", "applied", "failed", "verified", "reverted"}),
            ("Request history", "SELECT received_at,disposition FROM messages", None),
        ):
            records = [(kind, stamp, state if statuses and state in statuses else "recorded")
                       for date, state in raw.execute(query) if (stamp := timestamp(date))]
            output.executemany("INSERT INTO history VALUES (?,?,?)", records)
            put_entry(manifest, kind, path, max((row[1] for row in records), default=None), len(records),
                      "Date and safe status only. Chat text and identities are excluded pending the blind reader's "
                      "masked test packet. Draft text and operation payloads require review.")


def receipts(path, output, manifest):
    records = []
    if regular(path):
        with closing(sqlite3.connect(":memory:")) as raw:
            backup(path, raw)
            statuses = {"offered", "pending", "applying", "applied", "verified", "failed", "rejected", "reverted",
                        "expired", "undone", "cancelled", "done"}
            records = [("Register change receipt", stamp, state if state in statuses else "recorded")
                       for date, state in raw.execute("SELECT day,status FROM changes") if (stamp := timestamp(date))]
        output.executemany("INSERT INTO history VALUES (?,?,?)", records)
    put_entry(manifest, "Register change receipts", path, max((row[1] for row in records), default=None), len(records),
              "Safe status and day only. Sender, chat, merchant identity, approval codes and raw receipts omitted.",
              "included" if regular(path) else "missing")


SCHEMA = """
CREATE TABLE item(key TEXT PRIMARY KEY,name TEXT,unit TEXT,price INTEGER,stock TEXT,as_of TEXT,
                  stock_at TEXT,source TEXT,photo TEXT,revision INTEGER DEFAULT 0);
CREATE TABLE stock_history(item TEXT,as_of TEXT,stock TEXT);
CREATE TABLE cost(item TEXT PRIMARY KEY,pack TEXT,units INTEGER,unit_cost TEXT,as_of TEXT);
CREATE TABLE page(path TEXT,source TEXT,as_of TEXT,headings TEXT);
CREATE TABLE history(kind TEXT,as_of TEXT,status TEXT);
CREATE TABLE photo(id TEXT PRIMARY KEY,source TEXT,as_of TEXT,bytes BLOB);
"""


def make_snapshot(destination, state, shared, intake):
    os.umask(0o077)
    if destination != destination.resolve() or not stat.S_ISDIR(destination.parent.stat().st_mode):
        raise ValueError("Snapshot destination must be a new directory under an existing, resolved parent.")
    destination.mkdir(mode=0o700)
    manifest = dict(version=1, snapshot_started=now(), sources=[], exclusions=[
        "Keys, logins, host settings, staff, subscribers, customers and card data are outside the copy.",
        "No raw conversations or identity data. The blind reader supplies only the masked test requests they select.",
        "Unreviewed intake photos, private drafts and receipt attachments remain at their source.",
        "No live calls. Sales are missing. Stock history and change receipts are not sales evidence.",
    ])
    with closing(sqlite3.connect(destination / "practice.sqlite3")) as output, output:
        output.executescript(SCHEMA)
        clover(state / "state/clover/cache.sqlite3", output, manifest)
        current = shared / "theavocadoman-site"
        site_ids = website(current / "catalog-products.js", "Local website catalog", "web", output, manifest)
        archive_ids = website(shared / "runtime/storefront-mockup/catalog.json", "Archived catalog candidates", "archive",
                              output, manifest)
        pages(current, ["index.html", "hike/index.html", "newsletter/index.html"], output, manifest, "Local website pages")
        pages(intake / "old-site-1228/avoshack.com", ["index.html", "hours/index.html", "about/index.html",
              "gallery/index.html", "inventory/index.html", "coming-soon/index.html"], output, manifest,
              "December website export")
        conversation(state / "state/conversation.sqlite3", {**archive_ids, **site_ids}, output, manifest)
        receipts(state / "state/clover/journal.sqlite3", output, manifest)
        put_entry(manifest, "Sales", "Local sales coverage", None, 0,
                  "No eligible sales coverage. No sales credential lookup.", "missing")
        for relative in ("inbox/shack-photos", "store/shop-photos", "store/edited-1228"):
            folder = intake / relative
            if folder.is_dir() and folder.resolve() == folder:
                count = sum(1 for entry in folder.iterdir() if entry.suffix.lower() in
                            {".jpg", ".jpeg", ".png", ".webp", ".heic"} and regular(entry))
                put_entry(manifest, "Unreviewed intake photos", folder, source_time(folder), 0,
                          f"{count} candidate files withheld until image-content review.", "withheld")
    manifest["snapshot_finished"] = now()
    pending = destination / "manifest.pending"
    pending.write_text(json.dumps(manifest, indent=2) + "\n")
    pending.rename(destination / "manifest.json")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--share", type=Path, required=True)
    parser.add_argument("--intake", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = make_snapshot(args.output.absolute(), args.state.absolute(), args.share.absolute(), args.intake.absolute())
    for entry in result["sources"]:
        print(entry["kind"], entry["rows"], entry["as_of"] or "undated", entry["result"])


if __name__ == "__main__":
    main()
