"""Which pictures may go on the site: the only way pictures leave this skill. Copies the ready ones, names every held one.

    python3 -B skills/product-render/scripts/release.py --pictures OUT [--into FOLDER] [--record labels.csv]

``--pictures`` is a folder render.py wrote. ``labels.csv`` says for each item what a person or a reader saw when the pack in the photo was
compared with the real pack: ``same`` (every readable word), ``real photo`` (the photo is a photo of the pack itself) or ``no label`` (loose
goods). Anything else, or no row at all, holds the item. The row names the photo by its sha256, so another photo needs another comparison.
Without ``--into`` it only counts. Exit 0: something is ready and copied or countable. Exit 1: nothing is ready. Exit 2: the record is unusable.
"""
import argparse
import csv
import hashlib
import json
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
GOOD = ("same", "real photo", "no label")
COLUMNS = ("item", "product", "result", "photo_sha256", "compared_with")


def read_record(path):
    """{item: row}. An item twice or an unknown column is an error: a record that can be read two ways protects nothing."""
    with open(path, newline="", encoding="utf-8") as fh:
        table = csv.DictReader(fh)
        if tuple(table.fieldnames or ()) != COLUMNS:
            raise ValueError(f"the columns must be {', '.join(COLUMNS)}")
        rows = {}
        for row in table:
            if row["item"] in rows:
                raise ValueError(f"{row['item']} is in the record twice")
            rows[row["item"]] = row
    return rows


def why_held(note, row, picture, version):
    """None when the picture may go out, else the reason in plain words."""
    if note.get("result") != "pass" or note.get("fails"):
        return "the picture failed its checks: " + "; ".join(note.get("fails") or ["no result"])
    if note.get("style") != version:
        return f"made with style {note.get('style')}, the standard is {version}"
    if not picture.is_file() or hashlib.sha256(picture.read_bytes()).hexdigest() != note.get("picture_sha256"):
        return "the picture file is missing or was changed after its checks"
    if row is None:
        return "nobody compared its label with the real pack"
    if row["result"] not in GOOD:
        return f"label comparison: {row['result']}"
    if row["photo_sha256"] != note.get("photo_sha256"):
        return "the label was compared for another photo"
    if row["result"] == "same" and not row["compared_with"].strip():
        return "the record does not say which real photo it was compared with"
    return None


def sort_out(pictures, record, version):
    """(ready picture paths, {item: reason})."""
    ready, held = [], {}
    for path in sorted(Path(pictures).glob("*.json")):
        note, picture = json.loads(path.read_text("utf-8")), path.with_suffix(".webp")
        reason = why_held(note, record.get(path.stem), picture, version)
        if reason:
            held[path.stem] = reason
        else:
            ready.append(picture)
    return ready, held


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pictures", required=True)
    ap.add_argument("--into")
    ap.add_argument("--record", default=str(HERE / "labels.csv"))
    ap.add_argument("--style", default=str(HERE / "style.json"))
    args = ap.parse_args(argv)
    try:
        record = read_record(args.record)
    except (OSError, ValueError) as e:
        print(f"label record: {e}", file=sys.stderr)
        return 2
    ready, held = sort_out(args.pictures, record, json.loads(Path(args.style).read_text("utf-8"))["version"])
    for item, reason in held.items():
        print(f"held  {item}: {reason}")
    if args.into and ready:
        Path(args.into).mkdir(parents=True, exist_ok=True)
        for picture in ready:
            shutil.copyfile(picture, Path(args.into) / picture.name)
    print(f"ready {len(ready)}, held {len(held)}" + (f", copied to {args.into}" if args.into and ready else ""))
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(main())
