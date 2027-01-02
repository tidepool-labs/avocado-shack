"""The private inventory board: every website item from photo to till, and what is wrong with it. One static page, rebuilt by a timer.

    python3 -B hass/inventory_board.py --host host.json --site LIVE_SITE_CHECKOUT --problems problems.json --out inventory.html
        [--intake WORK_FOLDER] [--pictures CHECKED.json]

Reads the local catalog, the private links and reasons, the till cache and the live site's checkout. No network, no token, no change
anywhere but the page. Never a price, a cost or a count. Each stage is worked out from those files, so nobody keeps a status by hand.

``problems.json`` (kept by hand): {"class": {"cause": text, "fix": link or number, "test": text}, ...} and "items": {product id: [class]}
for faults no file shows, such as a title the label does not support. A fault class without a fix is shown as "no fix filed".
``--pictures``: {"pictures": {file name: sha256}} of the pictures that passed the checks of skills/product-render and were looked at. Only
such a file counts as floating, and only with these very bytes. Without the record a picture with a bare rim is "not checked yet".
``--intake``: the work folder of hass/intake_batch.py. Its progress.json and report.json say how far the new photos are.
"""
import argparse
import fcntl
import hashlib
import html
import io
import json
import os
import sys
import tempfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PIL import Image

from hass.clover import cache, mapper, reports

PAGE = (247, 242, 231)   # the website's page colour, --gallery-paper
STAGES = ("Photo", "Listing", "Linked", "Live", "Till")
OK, WAIT, BAD = "ok", "wait", "bad"
CLASSES = {  # faults the files show by themselves
    "photo-missing": "The picture file is missing", "not-live": "On our list but not on the website", "live-old": "The website shows an older version",
    "till-gone": "Linked, but the till item is gone", "till-hidden": "Linked, but hidden on the till",
    "no-reason": "Not linked, and nobody said why", "barcode-twice": "The till has this barcode on two items",
    "link-conflict": "Multiple active listings claim the same till item",
    "link-incomplete": "Review the incomplete direct till link",
    "share-incomplete": "Choose a till item for the incomplete shared link",
    "absence-expired": "Review the saved absence: a matching name is now on the till",
}


def picture(path, checked=frozenset()):
    """'old' (its own background reaches the rim, at full size or as phones show it: a box), 'floating' (bare rim, and these very bytes are
    in ``checked``), 'unchecked' (bare rim only: a frame in the page colour round a photo box has that too, and a white carton looks like
    such a box, so the picture alone cannot prove it) or None (no readable file)."""
    try:
        data = Path(path).read_bytes()
        with Image.open(io.BytesIO(data)) as im:
            im = im.convert("RGBA")
    except (OSError, ValueError):
        return None
    im = Image.alpha_composite(Image.new("RGBA", im.size, (*PAGE, 255)), im).convert("RGB")
    for width in (im.width, 430, 390, 180):
        seen = im if width == im.width else im.resize((width, max(1, round(im.height * width / im.width))), Image.Resampling.BOX)
        (w, h), b = seen.size, max(1, round(.02 * width))
        for box in ((0, 0, w, b), (0, h - b, w, h), (0, 0, b, h), (w - b, 0, w, h)):
            if any(max(abs(low - want), abs(high - want)) > 2 for (low, high), want in zip(seen.crop(box).getextrema(), PAGE)):
                return "old"
    return "floating" if hashlib.sha256(data).hexdigest() in checked else "unchecked"


def same_file(ours, live):
    """True when the website has the very same picture file. A new picture may keep the old name."""
    try:
        return Path(ours).read_bytes() == Path(live).read_bytes()
    except OSError:
        return False


def live_catalog(site):
    """{product id: row} from the live checkout's catalog script, a JSON list behind ``const catalog=``."""
    text = (Path(site) / "catalog-products.js").read_text("utf-8")
    rows, _ = json.JSONDecoder().raw_decode(text, text.index("["))
    return {r["id"]: r for r in rows}


def intake_totals(raw, at):
    """The current writer stamps progress after writing the complete report. Older reports have no stamp or other-file count."""
    legacy = "report_sha256" not in at and "other_files" not in at
    if not legacy and at.get("report_sha256") != hashlib.sha256(raw).hexdigest():
        raise ValueError("different report")
    report = json.loads(raw.decode("utf-8"))
    products, unused = report["products"], report["unusable"]
    if not isinstance(products, list) or not isinstance(unused, list):
        raise ValueError("invalid lists")
    said = Counter(p["verdict"] for p in products)
    if set(said) - {"linked", "ask", "not on the till"}:
        raise ValueError("unknown verdict")
    if not legacy:
        if any(not isinstance(p["photos"], list) or not p["photos"] for p in products):
            raise ValueError("missing photos")
        if any(not isinstance(row["why"], str) or not row["why"].strip() for row in products + unused):
            raise ValueError("missing reason")
        names = [n for p in products for n in p["photos"]] + [u["photo"] for u in unused]
        if (any(not isinstance(n, str) or not n for n in names) or len(set(names)) != len(names)
                or len(names) != at["photos"] + at["other_files"] or len(unused) < at["waiting"] + at["other_files"]):
            raise ValueError("incomplete photo accounting")
    label = "last report:" if legacy else "current report."
    text = (f"{len(products)} product{'s' if len(products) != 1 else ''} in the {label} {said['linked']} found on the till, "
            f"{said['ask']} question{'s' if said['ask'] != 1 else ''}, {said['not on the till']} not on the till yet")
    if legacy:
        return text + ". Older format, freshness not verified."
    other = at["other_files"]
    skipped = len(unused) - at["waiting"] - other
    return text + f". {skipped} photo{'s' if skipped != 1 else ''} not used, {other} other file{'s' if other != 1 else ''}."


def intake(work, now):
    """Show progress while reading. Never combine one run's counters with another run's products."""
    progress, report = Path(work) / "progress.json", Path(work) / "report.json"
    try:
        before = progress.read_bytes()
        at = json.loads(before.decode("utf-8"))
        photos, done, waiting, state = at["photos"], at["done"], at["waiting"], at["state"]
        seen = datetime.fromisoformat(at["at"])
        if (seen.tzinfo is None or state not in ("reading", "waiting", "finished")
                or any(type(n) is not int or n < 0 for n in (photos, done, waiting, at.get("other_files", 0)))
                or done + waiting > photos
                or state != "reading" and (done + waiting != photos or bool(waiting) != (state == "waiting"))):
            raise ValueError("invalid progress")
    except FileNotFoundError:
        return [(BAD, "The photo report has no progress record")] if report.exists() else []
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return [(BAD, "The progress file of the photo intake is not readable")]
    status = OK if state == "finished" else WAIT
    out = [(status, f"{done} of {photos} photos looked at" + (f", {waiting} waiting for the next run" if waiting else ""))]
    if state != "finished" and now - seen > timedelta(minutes=30):
        out.append((BAD, "It has not moved for more than half an hour"))
    if state == "reading":
        return out
    try:
        totals = intake_totals(report.read_bytes(), at)
        if progress.read_bytes() != before:
            return [(WAIT, "The photo intake changed while the board was reading it. Check the next update.")]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return [(BAD, "The current photo report is missing, damaged or out of date. Check the intake before using its results.")]
    return [*out, (status, totals)]


def _barcode_key(code):
    """Compare retail codes at GTIN-14 width on the board. Keep opaque codes literal."""
    text = code.strip() if isinstance(code, str) else ""
    # A padding zero preserves the check digit. A nonzero packaging indicator is significant.
    if len(text) == 14 and text.startswith("0") and text.isdecimal():
        text = text[1:]
    valid = mapper.barcode(text)
    return valid.zfill(14) if valid.strip("0") else code  # all-zero codes are placeholders


def _target(record):
    cid = record.get("cloverId") if isinstance(record, dict) else None
    return cid if isinstance(cid, str) and cid and cid == cid.strip() else None


def rows(content, links, notes, till, live, photo, known, same):
    """One row per active product: (id, name, [(state, words)] per stage, [fault classes])."""
    codes = Counter(_barcode_key(i.code) for i in till.values() if i.code)
    active = sorted((p for p in content["products"] if p.get("status") == "active"), key=lambda p: p["id"])
    direct = {p["id"]: _target(links[p["id"]]) for p in active if p["id"] in links}
    claims = Counter(cid for cid in direct.values() if cid is not None)
    till_names = {mapper.norm_name(i.name) for i in till.values()}
    out = []
    for p in active:
        pid, faults, stage = p["id"], list(known.get(p["id"], [])), []
        look = photo(p)
        stage.append({"floating": (OK, "floating"), "unchecked": (WAIT, "not checked yet"), "old": (WAIT, "old picture")}.get(look, (BAD, "missing")))
        if look is None:
            faults.append("photo-missing")
        stage.append((BAD, "needs a fix") if known.get(pid) else (OK, "listed"))
        note = notes.get(pid)
        why = note.get("why") if isinstance(note, dict) else None
        shared = pid not in direct and why == "shared"
        cid = _target(note) if shared else direct.get(pid)
        item = till.get(cid) if cid is not None else None
        absent = False
        if pid in direct and cid is None:
            stage.append((BAD, "check direct link"))
            faults.append("link-incomplete")
        elif pid in direct and claims[cid] > 1:
            stage.append((BAD, "ownership unresolved"))
            if "link-conflict" not in faults:
                faults.append("link-conflict")
        elif pid in direct:
            stage.append((OK, "linked"))
        elif shared:
            if cid is None:
                stage.append((BAD, "check shared link"))
                faults.append("share-incomplete")
            elif item is None or item.hidden:
                stage.append((BAD, "review shared till item"))  # the Till stage shows why
            else:
                stage.append((OK, reports.WHY["shared"]))
        elif why == "not-on-till":
            absent = mapper.norm_name(p["name"]) not in till_names
            stage.append((OK, reports.WHY["not-on-till"]) if absent else (BAD, "review saved absence"))
            if not absent:
                faults.append("absence-expired")
        elif why == "ask":
            stage.append((WAIT, reports.WHY["ask"]))
        else:
            stage.append((WAIT, "not linked yet"))
            faults.append("no-reason")
        on = live.get(pid)
        if on is None:
            stage.append((BAD, "not on the website"))
            faults.append("not-live")
        elif any(on.get(k) != p.get(k) for k in ("name", "image", "description")) or (look is not None and not same(p)):
            stage.append((WAIT, "older version"))
            faults.append("live-old")
        else:
            stage.append((OK, "on the website"))
        if cid is None:
            stage.append((WAIT, "not on the till" if absent else "unknown until linked"))
        elif item is None:
            stage.append((BAD, "till item is gone"))
            faults.append("till-gone")
        elif item.hidden:
            stage.append((BAD, "hidden on the till"))
            faults.append("till-hidden")
        else:
            stage.append((OK, "on the till, " + ("with barcode" if item.code else "no barcode")))
            if item.code and codes[_barcode_key(item.code)] > 1:
                faults.append("barcode-twice")
        out.append((pid, p["name"], stage, faults))
    return out


CSS = """body{margin:0 auto;max-width:900px;padding:16px;background:#f7f2e7;color:#143c2d;font:16px/1.45 system-ui,sans-serif}h1{font-size:24px;margin:0}
h2{font-size:19px;margin:26px 0 6px}p{margin:4px 0}table{border-collapse:collapse;width:100%}td,th{text-align:left;vertical-align:top;padding:7px 8px 7px 0;border-top:1px solid #d9d0bd}
.ok{color:#1d6b45}.wait{color:#7a5200}.bad{color:#a32020;font-weight:600}article{padding:10px 0;border-top:1px solid #d9d0bd}article h3{font-size:16px;margin:0}
article span{display:inline-block;margin-right:14px;font-size:14px}article span b{font-weight:600;color:#143c2d}"""


def page(table, problems, as_of, now, photos=()):
    """The page as text. Every name goes through html.escape."""
    esc, local = html.escape, lambda t: t.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%a %b %-d, %-I:%M %p")
    n = len(table)
    done = [sum(r[2][k][0] == OK for r in table) for k in range(len(STAGES))]
    faults = Counter(f for r in table for f in r[3])
    heads = "".join(f"<tr><th>{s}</th><td>{d} of {n}</td></tr>" for s, d in zip(STAGES, done))
    lines = []
    for f, count in faults.most_common():
        known = problems.get(f, {})
        fix = known.get("fix")
        who = ", ".join(r[0].rsplit("-", 1)[-1] for r in table if f in r[3])
        lines.append(f"<tr><td><b>{esc(CLASSES.get(f) or known.get('title') or f)}</b><br>{count}: {esc(who if count <= 20 else who[:100] + ' ...')}</td>"
                     f"<td>{esc(known.get('cause', 'Cause not known yet'))}</td>"
                     f"<td class=\"{'ok' if fix else 'bad'}\">{esc(fix or 'no fix filed')}" + (f"<br>Test: {esc(known['test'])}" if known.get("test") else "") + "</td></tr>")
    title = lambda f: CLASSES.get(f) or problems.get(f, {}).get("title") or f  # noqa: E731
    items = "".join(f"<article><h3>{esc(pid.rsplit('-', 1)[-1])} {esc(name)}</h3>" + "".join(
        f'<span class="{state}"><b>{s}</b> {esc(words)}</span>' for s, (state, words) in zip(STAGES, stage))
        + (f'<p class="wait">Wrong: {esc("; ".join(title(f) for f in wrong))}</p>' if wrong else "") + "</article>"
        for pid, name, stage, wrong in sorted(table, key=lambda r: (-sum(s == BAD for s, _ in r[2]), -len(r[3]), r[0])))
    return (f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
            f"<title>Avocado Shack inventory</title><style>{CSS}</style><h1>Avocado Shack inventory</h1>"
            f"<p>{n} website items. Page made {local(now)}. Till read {local(as_of)}.</p><table>{heads}</table>"
            + ("<h2>New photos</h2>" + "".join(f'<p class="{state}">{esc(words)}</p>' for state, words in photos) if photos else "")
            + "<h2>What is wrong</h2>" + (f"<table><tr><th>Fault</th><th>Cause</th><th>Fix</th></tr>{''.join(lines)}</table>" if lines else "<p>Nothing.</p>")
            + f"<h2>Every item</h2>{items}</html>\n")


def checked_pictures(path):
    """The sha256 of every checked picture. No record yet: nothing is checked. An unreadable record stops the run, it is never "nothing"."""
    if not path or not Path(path).exists():
        return frozenset()
    return frozenset(json.loads(Path(path).read_text("utf-8"))["pictures"].values())


def build(state, worktree, clover, site, problems, now, work=None, checked=frozenset()):
    snapshot, _ = cache.read(state, cache.identity_of(clover))
    if snapshot is None:
        raise SystemExit("no till cache")
    content, links = reports.read_inputs(state, worktree)
    front = Path(worktree) / "storefront-mockup"
    table = rows(content, links, reports.read_notes(state), {i.id: i for i in snapshot.items}, live_catalog(site),
                 lambda p: picture(front / p["image"], checked), problems.get("items", {}), lambda p: same_file(front / p["image"], Path(site) / p["image"]))
    return page(table, problems, snapshot.fetched_at, now, intake(work, now) if work else ()), table


def main(argv=None):
    from hass import editor
    from hass.clover import cli
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("--host", "--site", "--problems", "--out"):
        ap.add_argument(name, required=True)
    ap.add_argument("--intake")
    ap.add_argument("--pictures")
    args = ap.parse_args(argv)
    out = Path(args.out)
    with open(out.parent / f".{out.name}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)      # from the first reading to the write: a slow older run must not land on a newer page
        clover, state = cli._setup(args.host)
        problems = json.loads(Path(args.problems).read_text("utf-8"))
        text, table = build(state, editor._load(str(state))[2], clover, args.site, problems, datetime.now(timezone.utc), args.intake, checked_pictures(args.pictures))
        fd, tmp = tempfile.mkstemp(dir=out.parent, prefix=".board-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, out)
    print(json.dumps({"result": "ok", "items": len(table), "faults": sum(bool(r[3]) for r in table)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
