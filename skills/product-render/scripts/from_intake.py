"""Floating pictures for the products a photo intake found: tries the product's own photos in order, takes the first that meets the standard.

    python3 -B skills/product-render/scripts/from_intake.py --report WORK/report.json --inbox PHOTOS --out DIR --page pictures.html

``report.json`` comes from hass/intake_batch.py. Only a product with a draft gets a picture: one that is on the website already, or is still a
question, waits. The front photo comes first, then the others. A product none of whose photos is good enough is listed with the reason for
each one, so somebody can take a better photo. Nothing is published, linked or changed: the output is a private folder and a private page.

A picture made earlier is kept as long as the photo, the style and the checks are the same, so a second run only does what is new. The folder
holds the drafts of this report and nothing older: the picture of a product that is gone, renamed or no draft any more is taken out first.
One run at a time for a folder and for a page.
Exit 0: every draft has a picture. Exit 1: some have none (the page says why). Exit 2: wrong use or a missing tool. Exit 75: another run is
at work, try again later.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import html
import io
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import matte  # noqa: E402
import render  # noqa: E402
from PIL import Image  # noqa: E402

CSS = ("body{font:16px/1.45 system-ui;margin:1rem auto;max-width:60rem;padding:0 1rem;background:%s;color:#222}article{margin:1.2rem 0;border-top:1px solid #d9d0bd;"
       "padding-top:.6rem}img{width:240px;height:240px;object-fit:contain;margin-right:1rem}h3{margin:.2rem 0}small{color:#555}")


def rules(style):
    """Changes whenever the look or a check changes, so no picture stays that today's checks would hold."""
    return render.sha(b"".join(Path(p).read_bytes() for p in (style, HERE / "render.py", HERE / "checks.py")))


def write(path, data):
    """The whole file or nothing, readable by this user only."""
    fd, tmp = tempfile.mkstemp(dir=Path(path).parent, prefix=".pictures-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@contextmanager
def only_run(out, page):
    """One run at a time for this folder and for this page, from reading the report to the last write: an older run never lands on a newer one."""
    held = []
    try:
        for path, how in ((out, os.O_RDONLY | os.O_DIRECTORY), (Path(page).with_name(f".{Path(page).name}.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW)):
            held.append(os.open(path, how | os.O_CLOEXEC, 0o600))
            fcntl.flock(held[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        for fd in held:
            os.close(fd)


def read_note(path):
    """A damaged note is neither a reusable pass nor proof we own an unrelated file."""
    try:
        note = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return note if isinstance(note, dict) else {}


def clear_old(out, names):
    """Take out the pictures of an earlier report. Only pairs this script wrote (their note says which photo and rules); the note goes first,
    because the release reads the notes."""
    for note_at in out.glob("*.json"):
        if note_at.stem not in names and {"photo", "rules", "picture_sha256"} <= read_note(note_at).keys():
            note_at.unlink()
            note_at.with_suffix(".webp").unlink(missing_ok=True)


def name_of(product):
    """A file name that stays the same for one product: its words, and a few letters from its first photo."""
    maker, name, size = (str(product["draft"].get(k) or "").strip().lower() for k in ("maker", "name", "size"))
    words = re.sub(r"[^a-z0-9]+", "-", " ".join(w for w in ("" if name.startswith(maker) else maker, name, size) if w)).strip("-")[:60].strip("-")
    return f"{words or 'product'}-{hashlib.sha256(product['photos'][0].encode()).hexdigest()[:6]}"


def picture(product, inbox, out, st, model, cache):
    """{"name", "photo", "tried": {photo: why}}; "photo" is None when no photo of this product meets the standard."""
    name, tried = name_of(product), {}
    first = product["draft"]["photo"]
    for photo in [first, *(p for p in product["photos"] if p != first)]:
        try:
            path = (Path(inbox) / photo).resolve()
            if not path.is_relative_to(Path(inbox).resolve()) or not path.is_file():
                tried[photo] = "the photo is not there any more"
                continue
            data = path.read_bytes()
        except (OSError, RuntimeError):
            tried[photo] = "the photo is not there any more"
            continue
        hashes = product["draft"].get("photo_sha256")
        if not isinstance(hashes, dict) or hashes.get(photo) != render.sha(data):
            tried[photo] = "the photo changed or was never checked; read the photos again"
            continue
        note_at, webp_at = out / f"{name}.json", out / f"{name}.webp"
        if note_at.exists() and webp_at.exists():
            old = read_note(note_at)
            try:
                matches = old.get("picture_sha256") == render.sha(webp_at.read_bytes())
            except OSError:
                matches = False
            if (matches and old.get("result") == "pass" and old.get("fails") == [] and old.get("photo") == photo
                    and old.get("photo_sha256") == hashes[photo] and old.get("rules") == st["rules"]):
                return {"name": name, "photo": photo, "tried": tried, "busy": old.get("background") == "busy"}
        try:
            webp, note = render.render(data, st, model, cache)
        except (render.Held, OSError, ValueError, Image.DecompressionBombError) as e:
            tried[photo] = str(e)
            continue
        if note["fails"]:
            tried[photo] = "; ".join(note["fails"])
            continue
        write(webp_at, webp)
        write(note_at, (json.dumps({"photo": photo, "result": "pass", "rules": st["rules"], **note}, indent=1, sort_keys=True) + "\n").encode())
        return {"name": name, "photo": photo, "tried": tried, "busy": note.get("background") == "busy"}
    for old in (out / f"{name}.json", out / f"{name}.webp"):
        old.unlink(missing_ok=True)      # made from a photo that is gone or no longer good enough
    return {"name": name, "photo": None, "tried": tried}


def thumb(data, page):
    im = Image.open(io.BytesIO(data)).convert("RGBA")
    im = Image.alpha_composite(Image.new("RGBA", im.size, (*page, 255)), im).convert("RGB")
    im.thumbnail((480, 480))
    b = io.BytesIO()
    im.save(b, "JPEG", quality=88)
    return "data:image/jpeg;base64," + base64.b64encode(b.getvalue()).decode("ascii")


def page_text(done, out, st):
    esc, parts = html.escape, []
    good = sum(d["photo"] is not None for _, d in done)
    for product, d in done:
        draft = product["draft"]
        img = f'<img alt="" src="{thumb((out / (d["name"] + ".webp")).read_bytes(), st["page_rgb"])}">' if d["photo"] else ""
        facts = [x for x in (draft.get("maker"), draft.get("size"), product["verdict"]) if x]
        todo = ([] if draft.get("maker_known") else ["The maker is new: read about them before the listing goes on."]) + ([f"Check these claims on the label: {', '.join(draft['check'])}."] if draft.get("check") else [])
        if d.get("busy"):
            todo.append("Cut out of a busy photo: look whether a part of the pack is missing.")
        why = [f"{p}: {w}" for p, w in d["tried"].items()]
        parts.append(f"<article>{img}<h3>{esc(draft['name'])}</h3><p>{esc(' | '.join(facts))}</p>" + "".join(f"<p>{esc(t)}</p>" for t in todo)
                     + (f"<p>Picture from {esc(d['photo'])}.</p>" if d["photo"] else "<p><b>No picture yet: a better photo is needed.</b></p>")
                     + "".join(f"<p><small>{esc(w)}</small></p>" for w in why) + "</article>")
    return ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
            f"<title>Pictures for the new products</title><style>{CSS % st['page']}</style><h1>Pictures for the new products</h1>"
            f"<p>{len(done)} drafts, {good} with a picture. Nothing here is on the website.</p>{''.join(parts)}</html>\n")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("--report", "--inbox", "--out", "--page"):
        ap.add_argument(name, required=True)
    ap.add_argument("--style", default=str(render.STYLE))
    ap.add_argument("--model", default=os.environ.get("PRODUCT_RENDER_MODEL", str(matte.MODEL)))
    ap.add_argument("--cache", default=os.environ.get("PRODUCT_RENDER_CACHE", str(matte.CACHE)))
    args = ap.parse_args(argv)
    if not Path(args.model).is_file():
        print(f"outline model missing: {args.model} (see SKILL.md, set-up)", file=sys.stderr)
        return 2
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()      # iPhone photos
    except ImportError:
        pass
    render.cv2.setNumThreads(1)
    out = Path(args.out)
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with only_run(out, args.page):
            return make(args, out)
    except BlockingIOError:
        print(f"another run is using {out} or {args.page}; nothing was changed", file=sys.stderr)
        return 75


def make(args, out):
    st = render.load_style(args.style)
    st["rules"] = rules(args.style)
    drafts = [p for p in json.loads(Path(args.report).read_text("utf-8"))["products"]
              if p.get("draft") and p.get("verdict") in ("linked", "not on the till")]
    clear_old(out, {name_of(p) for p in drafts})
    done = []
    for product in drafts:
        done.append((product, picture(product, args.inbox, out, st, args.model, args.cache)))
        print(f"{'pass' if done[-1][1]['photo'] else 'none'} {done[-1][1]['name']}", flush=True)
        write(args.page, page_text(done, out, st).encode())
    if not drafts:
        write(args.page, page_text([], out, st).encode())
    return 1 if any(d["photo"] is None for _, d in done) else 0


if __name__ == "__main__":
    sys.exit(main())
