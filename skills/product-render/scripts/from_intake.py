"""Floating pictures for the products a photo intake found: tries the product's own photos in order, takes the first that meets the standard.

    python3 -B skills/product-render/scripts/from_intake.py --report WORK/report.json --inbox PHOTOS --out DIR --page pictures.html

``report.json`` comes from hass/intake_batch.py. Only a product with a draft gets a picture: one that is on the website already, or is still a
question, waits. Try only the label views the intake selected. A product none of whose photos is good enough is listed with the reason for
each one, so somebody can take a better photo. Nothing is published, linked or changed: the output is a private folder and a private page.

A picture made earlier is kept as long as the photo, the style and the checks are the same, so a second run only does what is new. The folder
holds the drafts of this report and nothing older: the picture of a product that is gone, renamed or no draft any more is taken out first.
One run at a time for a folder and for a page.
Exit 0: every draft has a picture. Exit 1: some have none (the page says why). Exit 2: unusable input or missing tool. Exit 75: another run is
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
import math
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


def picture_style(path):
    """Check the fields used by render and checks before changing any saved pictures."""
    st = render.load_style(path)
    if not (isinstance(st["version"], str) and st["version"].strip() and re.fullmatch(r"#[0-9a-fA-F]{6}", st["page"])):
        raise ValueError("invalid picture style")
    widths = st["phone_widths"]
    if not isinstance(widths, list) or not widths or not all(type(n) is int and n > 0 for n in [st["size"], st["min_photo_px"], st["clear"]["reach"], *widths]):
        raise ValueError("invalid picture sizes")
    required = (
        (st, "bare_frame webp_quality"),
        (st["frame"], "widest tallest look ground pull_to_ground max_enlarge"),
        (st["clear"], "line_sigma line_from line_range min_length both_ways stands_off fade"),
        (st["near"], "fade curve haze"),
        (st["light"], "cast plain_from"),
        (st["sharpen"], "amount sigma threshold"),
        (st["limits"], "frame_edge label_detail colour_mean colour_worst light_change cast dark_added lost_product outline_width"),
    )
    numbers = [section[k] for section, names in required for k in names.split()]
    for pair in (st["light"]["paper_gain"], st["limits"]["size_in_frame"]):
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("invalid picture range")
        numbers.extend(pair)
    if not all(type(n) in (int, float) and math.isfinite(n) for n in numbers):
        raise ValueError("invalid picture setting")
    if min(st["clear"]["line_sigma"], st["clear"]["line_range"], st["clear"]["fade"], st["near"]["fade"], st["sharpen"]["sigma"]) <= 0:
        raise ValueError("invalid picture filter")
    st["rules"] = rules(path)
    return st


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
def only_run(out, page, report=None):
    """Keep a managed report stable until the last picture and page write. Standalone exports have no intake lock."""
    held = []
    try:
        if report is not None and Path(report).name == "report.json":
            try:
                # Require the same access as the intake. It cannot have withdrawn an old digest if it
                # couldn't open this lock for writing.
                fd = os.open(Path(report).with_name("run.lock"), os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
            except FileNotFoundError:
                pass
            else:
                held.append(fd)
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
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
    """Use the chosen view so reversing a pair keeps the picture. Older exports used the first file."""
    maker, name, size = (str(product["draft"].get(k) or "").strip().lower() for k in ("maker", "name", "size"))
    words = re.sub(r"[^a-z0-9]+", "-", " ".join(w for w in ("" if name.startswith(maker) else maker, name, size) if w)).strip("-")[:60].strip("-")
    photo = product["draft"]["photo"] if "picture_photos" in product["draft"] else product["photos"][0]
    return f"{words or 'product'}-{hashlib.sha256(photo.encode()).hexdigest()[:6]}"


def picture(product, inbox, out, st, model, cache):
    """{"name", "photo", "tried": {photo: why}}; "photo" is None when no photo of this product meets the standard."""
    name, tried = name_of(product), {}
    draft = product["draft"]
    first = draft["photo"]
    views = draft.get("picture_photos")
    if views is None:  # standalone reports made before intake selected the alternatives
        views = [first, *(p for p in product["photos"] if p != first)]
    for photo in views:
        if render.screenshot_name(photo):
            tried[photo] = render.SCREENSHOT
            continue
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
            # A pass without a known background cannot tell the card whether to ask for inspection.
            background = old.get("background")
            if (background in ("busy", "plain") and matches and old.get("result") == "pass"
                    and old.get("fails") == [] and old.get("photo") == photo
                    and old.get("photo_sha256") == hashes[photo] and old.get("rules") == st["rules"]):
                return {"name": name, "photo": photo, "tried": tried, "busy": background == "busy"}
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
    for photo in product["photos"]:
        if photo not in views:
            tried[photo] = "for identification only. A clear photo of the front is needed"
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


def card(product, d, out, st):
    """Encode a picture once, even when the page is saved after every draft."""
    esc, draft = html.escape, product["draft"]
    img = f'<img alt="" src="{thumb((out / (d["name"] + ".webp")).read_bytes(), st["page_rgb"])}">' if d["photo"] else ""
    facts = [x for x in (draft.get("maker"), draft.get("size"), product["verdict"]) if x]
    todo = [] if draft.get("maker_known") else ["The maker is new: read about them before the listing goes on."]
    if draft.get("check"):
        todo.append(f"Check these claims on the label: {', '.join(draft['check'])}.")
    if draft.get("check_front"):
        todo.append("Check that the picture shows the front. Every complete label view includes a barcode.")
    if d.get("busy"):
        todo.append("Cut out of a busy photo: look whether a part of the pack is missing.")
    why = [f"{p}: {w}" for p, w in d["tried"].items()]
    return (f"<article>{img}<h3>{esc(draft['name'])}</h3><p>{esc(' | '.join(facts))}</p>" + "".join(f"<p>{esc(t)}</p>" for t in todo)
            + (f"<p>Picture from {esc(d['photo'])}.</p>" if d["photo"] else "<p><b>No picture yet: a better photo is needed.</b></p>")
            + "".join(f"<p><small>{esc(w)}</small></p>" for w in why) + "</article>")


def page_text(parts, status, st):
    return ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
            f"<title>Pictures for the new products</title><style>{CSS % st['page']}</style><h1>Pictures for the new products</h1>"
            f"<p>{html.escape(status)} Nothing here is on the website.</p>{''.join(parts)}</html>\n")


def read_drafts(path):
    """Check the whole report before clear_old can withdraw any earlier output."""
    path = Path(path)
    raw = path.read_bytes()
    if path.name == "report.json":
        progress = path.with_name("progress.json")
        if progress.exists() or path.with_name("run.lock").exists():
            latest = json.loads(progress.read_text("utf-8"))
            if (not isinstance(latest, dict) or latest.get("state") not in ("waiting", "finished")
                    or latest.get("report_sha256") != render.sha(raw)):
                raise ValueError("the last photo intake did not finish this report")
    report = json.loads(raw.decode("utf-8"))
    if not isinstance(report, dict) or not isinstance(report.get("products"), list):
        raise ValueError("missing product list")
    drafts = []
    for row in report["products"]:
        if not isinstance(row, dict) or row.get("verdict") not in ("ask", "linked", "not on the till") or "draft" not in row:
            raise ValueError("incomplete product")
        photos = row.get("photos")
        if not isinstance(photos, list) or not photos or not all(isinstance(p, str) and p and "\0" not in p for p in photos):
            raise ValueError("missing product photos")
        draft = row["draft"]
        if draft is None or row["verdict"] == "ask":
            continue
        if (not isinstance(draft, dict) or draft.get("photo") not in photos
                or not isinstance(draft.get("name"), str) or not draft["name"].strip()
                or any(not isinstance(draft.get(field), (str, type(None))) for field in ("maker", "size"))
                or not isinstance(draft.get("check", []), list) or not all(isinstance(c, str) for c in draft.get("check", []))):
            raise ValueError("incomplete draft")
        if "picture_photos" in draft or "check_front" in draft:
            views = draft.get("picture_photos")
            if (not isinstance(views, list) or not views or views[0] != draft["photo"]
                    or not all(p in photos for p in views) or len(set(views)) != len(views)
                    or not isinstance(draft.get("check_front"), bool)):
                raise ValueError("invalid list of picture views")
        drafts.append(row)
    if len({name_of(p) for p in drafts}) != len(drafts):
        raise ValueError("duplicate picture name")
    return drafts


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("--report", "--inbox", "--out", "--page"):
        ap.add_argument(name, required=True)
    ap.add_argument("--style", default=str(render.STYLE))
    ap.add_argument("--model", default=os.environ.get("PRODUCT_RENDER_MODEL", str(matte.MODEL)))
    ap.add_argument("--cache", default=os.environ.get("PRODUCT_RENDER_CACHE", str(matte.CACHE)))
    args = ap.parse_args(argv)
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()      # iPhone photos
    except ImportError:
        pass
    render.cv2.setNumThreads(1)
    out = Path(args.out)
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with only_run(out, args.page, args.report):
            return make(args, out)
    except BlockingIOError:
        print("another run is using the intake, picture folder or page; nothing was changed", file=sys.stderr)
        return 75
    except OSError:
        print("cannot access the intake lock, picture folder or review page; check the private work folder", file=sys.stderr)
        return 2


def make(args, out):
    # An interrupted setup must not leave last time's cards visible. Never use an unreadable style to display the error.
    def notice(text):
        write(args.page, page_text([], text, {"page": "inherit"}).encode())

    notice("Still preparing pictures. If this run stopped, check the setup and try again.")
    try:
        st = picture_style(args.style)
    except (OSError, ValueError, KeyError, IndexError, TypeError, OverflowError):
        notice("Cannot read the picture style. Restore the complete style file and try again.")
        return 2
    # A cached picture or outline can bypass model loading. Verify the file once per run, even at a reused path.
    matte.model_sha.cache_clear()
    try:
        ready = Path(args.model).is_file() and matte.model_sha(args.model) == matte.MODEL_SHA
    except OSError:
        ready = False
    if not ready:
        notice("The approved outline model is missing, unreadable or different. Restore it and try again.")
        return 2
    try:
        drafts = read_drafts(args.report)
    except (OSError, ValueError):
        write(args.page, page_text([], "Cannot read the intake report. Run photo intake again before reviewing pictures.", st).encode())
        return 2
    parts, good = [], 0

    def refresh():
        remaining = len(drafts) - len(parts)
        status = f"{len(drafts)} drafts, {good} with a picture."
        if remaining:
            status += f" Work in progress, {remaining} remaining."
        write(args.page, page_text(parts, status, st).encode())

    refresh()  # An interruption before the first picture must not leave last time's drafts on the page.
    clear_old(out, {name_of(p) for p in drafts})
    for product in drafts:
        result = picture(product, args.inbox, out, st, args.model, args.cache)
        good += result["photo"] is not None
        parts.append(card(product, result, out, st))
        refresh()
        print(f"{'pass' if result['photo'] else 'none'} {result['name']}", flush=True)
    return 1 if good < len(drafts) else 0


if __name__ == "__main__":
    sys.exit(main())
