"""Which pictures may go on the site: the only way pictures leave this skill. Copies the ready ones, names every held one.

    python3 -B skills/product-render/scripts/release.py --pictures OUT [--into FOLDER] [--record labels.csv]

``--pictures`` is a folder render.py wrote. ``labels.csv`` says for each item what a person or a reader saw when the pack in the photo was
compared with the real pack: ``same`` (every readable word), ``real photo`` (the photo is a photo of the pack itself) or ``no label`` (loose
goods). Anything else, or no row at all, holds the item. The row names the photo by its sha256, so another photo needs another comparison.
A studio picture (studio.py) has its label drawn by an image model. Its row names the kept master instead of the photo, and ``real photo`` never
counts for it: every master needs its own comparison.
Without ``--into`` it only counts. Each picture is read once: the bytes that were checked are the bytes that are written, whatever happens to
the file meanwhile. Exit 0: something is ready and copied or countable. Exit 1: nothing is ready. Exit 2: the record is unusable, or another
release is writing to the same folder.
"""
import argparse
import csv
import fcntl
import hashlib
import json
import os
import sys
import tempfile
from contextlib import contextmanager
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


def why_held(note, row, data, version, studio=None):
    """None when the picture may go out, else the reason in plain words. ``studio``: the style version of pictures made from a kept master."""
    master = note.get("master_sha256")
    if master:
        version = studio
    if note.get("result") != "pass" or note.get("fails"):
        return "the picture failed its checks: " + "; ".join(note.get("fails") or ["no result"])
    if note.get("style") != version:
        return f"made with style {note.get('style')}, the standard is {version}"
    if data is None or hashlib.sha256(data).hexdigest() != note.get("picture_sha256"):
        return "the picture file is missing or was changed after its checks"
    if row is None:
        return "nobody compared its label with the real pack"
    if row["result"] not in GOOD:
        return f"label comparison: {row['result']}"
    if master and row["result"] == "real photo":
        return "a studio picture is never a photo of the pack: its label must be compared"
    if row["photo_sha256"] != (master or note.get("photo_sha256")):
        return "the label was compared for another " + ("master" if master else "photo")
    if row["result"] == "same" and not row["compared_with"].strip():
        return "the record does not say which real photo it was compared with"
    return None


def sort_out(pictures, record, version, studio=None):
    """({file name: its checked bytes}, {item: reason})."""
    ready, held = {}, {}
    for path in sorted(Path(pictures).glob("*.json")):
        note, picture = json.loads(path.read_text("utf-8")), path.with_suffix(".webp")
        data = picture.read_bytes() if picture.is_file() else None
        reason = why_held(note, record.get(path.stem), data, version, studio)
        if reason:
            held[path.stem] = reason
        else:
            ready[picture.name] = data
    return ready, held


@contextmanager
def only_writer(folder):
    """The one release for this folder, from reading the pictures to the last write, so an older check never lands on a newer picture.
    The lock is on the folder itself, so no extra file ends up among the pictures."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def put(folder, name, data):
    """The whole new file or the old one, never a part."""
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".release-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, Path(folder) / name)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pictures", required=True)
    ap.add_argument("--into")
    ap.add_argument("--record", default=str(HERE / "labels.csv"))
    ap.add_argument("--style", default=str(HERE / "style.json"))
    ap.add_argument("--studio", default=str(HERE / "studio.json"))
    args = ap.parse_args(argv)
    if not args.into:
        return release(args)
    Path(args.into).mkdir(parents=True, exist_ok=True)
    try:
        with only_writer(args.into):
            return release(args)
    except BlockingIOError:
        print(f"another release is working on {args.into}; nothing was copied", file=sys.stderr)
        return 2


def release(args):
    try:
        record = read_record(args.record)
    except (OSError, ValueError) as e:
        print(f"label record: {e}", file=sys.stderr)
        return 2
    version, studio = (json.loads(Path(f).read_text("utf-8"))["version"] for f in (args.style, args.studio))
    ready, held = sort_out(args.pictures, record, version, studio)
    for item, reason in held.items():
        print(f"held  {item}: {reason}")
    if args.into:
        for name, data in ready.items():
            put(args.into, name, data)
    print(f"ready {len(ready)}, held {len(held)}" + (f", copied to {args.into}" if args.into and ready else ""))
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(main())
