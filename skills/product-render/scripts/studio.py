#!/usr/bin/env python3
"""Kept studio master -> shop picture: ground, size and one contact shadow, the same bytes every time. See ../SKILL.md, "Studio pictures".

studio.py --out DIR --lock FILE [NAME ...]

FILE: {"products": {NAME: {"master": path, "master_sha256": digest, "size": 1.0, "loose": false, "width": 1.0, "clear": false}}}. ``size`` is only for two sizes of one
product, ``loose`` for goods without a pack, ``width`` corrects a master whose print is wider or narrower than on the real pack,
``clear`` is for clear boxes with round corners.
A master is made once per photo and kept. This script never calls an image model and changes no print.
Exit 0: all made. Exit 1: at least one was held (its .json says why; no .webp). Exit 2: wrong use, or a master is not the locked one: nothing is made.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import checks  # noqa: E402
import matte  # noqa: E402
import release  # noqa: E402
import render  # noqa: E402

STYLE = HERE.parent / "studio.json"
sha = render.sha


def load_style():
    """The floating style, and over it the values that only studio pictures have."""
    return render.load_style() | json.loads(STYLE.read_text("utf-8"))


# ------------------------------------------------------------------ outline: the model's, and the plain ground where the model cut into the pack
def ground_of(lab):
    """the plain ground under the product, a smooth surface laid through the rim of the picture"""
    h, w = lab.shape[:2]
    y, x = np.mgrid[0:h, 0:w].astype(np.float32)
    y, x = y / h - .5, x / w - .5
    t = np.stack([np.ones_like(x), x, y, x * x, y * y, x * y], -1)
    r = round(.035 * w)
    rim = np.ones((h, w), bool)
    rim[r:-r, r:-r] = False
    a, b, keep = t[rim], lab[rim], np.ones(int(rim.sum()), bool)
    for _ in range(4):
        k, *_ = np.linalg.lstsq(a[keep], b[keep], rcond=None)
        off = np.linalg.norm(b - a @ k, axis=1)
        keep = off < max(3 * np.median(off), 1)
    return t @ k, float(np.median(off))


def stands_out(rgb, foot=True):
    lab = cv2.cvtColor(np.float32(rgb) / 255, cv2.COLOR_RGB2LAB)
    g, noise = ground_of(lab)
    d = cv2.GaussianBlur(lab - g, (0, 0), 1.0)
    hue, dark = np.hypot(d[..., 1], d[..., 2]), -d[..., 0]
    edge = np.hypot(cv2.Sobel(lab[..., 0], cv2.CV_32F, 1, 0) / 8, cv2.Sobel(lab[..., 0], cv2.CV_32F, 0, 1) / 8)
    edge = cv2.dilate(cv2.GaussianBlur(edge, (0, 0), 1.2), np.ones((5, 5), np.uint8))
    out = np.linalg.norm(d, axis=2) > max(4.0, 5 * noise)
    shadow = (dark > 0) & (hue < 2.0 + .22 * dark) & (edge < 1.6)
    # at the foot the shadow is dark and has an edge: there it is told by its colour, the ground's own colour times one number
    ys = np.nonzero((out & ~shadow).sum(1) > .05 * out.shape[1])[0]
    if foot and len(ys):
        page = np.clip(cv2.cvtColor(np.float32(g), cv2.COLOR_LAB2RGB), .05, 1)
        times = cv2.GaussianBlur(np.float32(rgb) / 255, (0, 0), 1.0) / page
        near_foot = np.zeros(out.shape, bool)
        near_foot[int(ys.max() - .05 * (ys.max() - ys.min())):] = True
        shadow |= near_foot & (np.ptp(times, axis=2) < .13) & (times.max(2) < 1.0)
    k = (out & ~shadow).astype(np.uint8)
    k = cv2.morphologyEx(k, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    return cv2.morphologyEx(k, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))


def biggest(k):
    """the biggest part without holes"""
    _, lb, st, _ = cv2.connectedComponentsWithStats(k.astype(np.uint8))
    core = (lb == 1 + int(np.argmax(st[1:, cv2.CC_STAT_AREA]))).astype(np.uint8)
    cs, _ = cv2.findContours(core, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    full = np.zeros(core.shape, np.uint8)
    cv2.drawContours(full, cs, -1, 1, -1)
    return full, cs


def outline(im, model, cache):
    """(the outline used, the model's own), both 0..1"""
    m = np.asarray(matte.outline(im, model, cache, sha(im.tobytes() + repr(im.size).encode())), np.float32)
    full, cs = biggest((m > .5) | (stands_out(np.asarray(im.convert("RGB"))) > 0))
    # a lost part is thick: at least 2.4 percent of the picture's width. Thin lines are soft edge or shadow.
    t = 2 * round(.012 * im.width) + 1
    lost = cv2.morphologyEx(((full > 0) & (m < .5)).astype(np.uint8), cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (t, t)))
    if not lost.any():
        return m, m
    # The foot: under the pack lies a thin dark line. Where the model has the pack's foot, its foot counts; elsewhere the line does.
    rgb = np.asarray(im.convert("RGB"))
    full, _ = biggest((m > .5) | (stands_out(rgb, foot=False) > 0))
    ys = np.nonzero(full.sum(1) > .05 * im.width)[0]
    tall = ys.max() - ys.min()
    top = int(ys.max() - .07 * tall)
    light = cv2.GaussianBlur(cv2.cvtColor(np.float32(rgb) / 255, cv2.COLOR_RGB2LAB)[..., 0], (0, 0), 1.0)
    drop = light[:-3] - light[3:]      # light above, dark below
    cols = np.nonzero(full[top - 5:top].any(0))[0]
    foot, sure = np.zeros(len(cols)), np.zeros(len(cols), bool)
    end = min(len(drop), ys.max() + 4)
    for j, x in enumerate(cols):
        own = np.nonzero(m[top:, x] > .5)[0]
        if len(own) and m[top, x] > .5:
            foot[j], sure[j] = top + own.max() + 1, True
        else:
            foot[j] = top + int(np.argmax(drop[top:end, x])) + 1
    # one straight line through all of them; single columns that see something else do not count
    t, keep = np.stack([np.ones(len(cols)), cols / im.width, (cols / im.width) ** 2], 1), np.ones(len(cols), bool)
    for _ in range(6):
        k, *_ = np.linalg.lstsq(t[keep], foot[keep], rcond=None)
        off = np.abs(foot - t @ k)
        keep = off < max(2.5 * np.median(off[keep]), 2)
    fit = t @ k
    rim = np.minimum(cols - cols.min(), cols.max() - cols) < .05 * len(cols)      # a corner may be round there
    line = np.where(sure & ((np.abs(foot - fit) < 4) | (rim & (foot < fit) & (foot > fit - .03 * tall))), foot, fit)
    n = max(3, len(cols) // 20)      # a jump of a few columns is no foot
    pad = np.pad(line, n, mode="edge")
    line = np.where(rim, line, np.median(np.lib.stride_tricks.sliding_window_view(pad, 2 * n + 1), axis=1))
    for x, y in zip(cols, np.round(line).astype(int)):
        full[y:, x] = 0
        full[top:y, x] = 1
    full[top:, np.setdiff1d(np.arange(im.width), cols)] = 0
    # the sides go on in the direction they had above the foot
    rows = np.arange(int(top - .12 * tall), top)
    ends = np.array([(np.argmax(full[y]), im.width - 1 - np.argmax(full[y][::-1])) for y in rows])
    for side in (0, 1):
        s1, s0 = np.polyfit(rows, ends[:, side], 1)
        for y in range(top, end):
            x = s0 + s1 * y
            if side == 0:
                full[y, :max(0, int(np.ceil(x)))] = 0
            else:
                full[y, int(np.floor(x)) + 1:] = 0
    full, _ = biggest(full)
    full = cv2.erode(full, np.ones((3, 3), np.uint8))      # the outermost pixel is half ground
    return cv2.GaussianBlur(full.astype(np.float32), (0, 0), .8), m


def round_corners(o, rgb):
    """The outline carries the sides straight down to the foot; under a round, clear corner that is bare ground. Ground-coloured pixels there, joined to the outside, go."""
    lab = cv2.cvtColor(np.float32(rgb) / 255, cv2.COLOR_RGB2LAB)
    far = cv2.GaussianBlur(np.linalg.norm(lab - ground_of(lab)[0], axis=2), (0, 0), 1.2)
    ys, xs = np.nonzero((o > .5).any(1))[0], np.nonzero((o > .5).any(0))[0]
    zone = np.zeros(o.shape, bool)
    zone[int(ys.max() - .10 * np.ptp(ys)):, :] = True
    zone[:, int(xs.min() + .16 * np.ptp(xs)):int(xs.max() - .16 * np.ptp(xs))] = False
    bare = zone & (o > .5) & (far < 6)
    open_ = bare | (zone & (o <= .5))
    _, lb = cv2.connectedComponents(cv2.morphologyEx(open_.astype(np.uint8), cv2.MORPH_OPEN, np.ones((5, 5), np.uint8)))
    out = np.unique(lb[zone & (o <= .5)])
    gone = np.isin(lb, out[out > 0]) & (o > .5)
    keep = cv2.morphologyEx(((o > .5) & ~gone).astype(np.uint8), cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))
    new = cv2.GaussianBlur(cv2.erode(keep, np.ones((3, 3), np.uint8)).astype(np.float32), (0, 0), .8)
    return np.where(cv2.dilate(gone.astype(np.uint8), np.ones((13, 13), np.uint8)) > 0, np.minimum(o, new), o).astype(np.float32)


def frame(f, o, size, nudge=0):
    """The frame for this pack. Low ones (bars, an egg carton) stand together on ``low``, tall ones on their own line, those between in between: on one
    common line an outside judge gave twelve low packs 7.4 instead of 8.1 ("sits too low, empty above"). A square pack (a coffee bag) is shown up to ``square`` larger, or it looks farther away than a jar."""
    ys, xs = np.nonzero(o > .5)
    w, h = xs.max() + 1 - xs.min(), ys.max() + 1 - ys.min()
    look = f["look"] * size * (1 + (f["square"] - 1) * max(0.0, 1 - abs(float(np.log(w / h))) / f["square_to"]))
    k = min(f["widest"] / w, f["tallest"] / h, look / float(np.sqrt((o > .5).sum())), f["max_enlarge"])
    mid = .5 + h * k / 2
    tall = mid + f["pull_to_ground"] * max(0, f["ground"] - mid)
    share = min(1.0, max(0.0, (h * k - f["low_to"]) / (f["tall_from"] - f["low_to"])))
    return f | {"pull_to_ground": 1.0, "ground": round(max(mid, f["low"] + share * (tall - f["low"])) + nudge / 1080, 6), "look": look}


def ground(al, st):
    """Strength 0..1 of the contact shadow: the outline, a little lower and soft, only near the product's foot, never in the bare frame."""
    p, s = st["ground_shadow"], st["size"]
    ys = np.nonzero((al > .5).any(1))[0]
    foot, tall = ys.max() + 1, ys.max() + 1 - ys.min()

    def low(drop, soft):
        m = np.zeros_like(al)
        m[drop:] = al[:-drop]
        return cv2.GaussianBlur(m, (0, 0), soft)

    shade = p["tight"] * low(p["tight_drop"], p["tight_soft"]) + (1 - p["tight"]) * low(p["wide_drop"], p["wide_soft"])
    ramp = np.clip((np.arange(s, dtype=np.float32) - (foot - p["from_foot"] * tall)) / max(p["ramp"] * tall, 1), 0, 1)[:, None]
    return np.clip(shade, 0, 1) * ramp * p["strength"] * render.inside(st, .02)


def encode(col, al, st):
    buf = io.BytesIO()
    render.layers(col, al).save(buf, "WEBP", quality=st["webp_quality"], alpha_quality=100, method=6)
    return buf.getvalue()


def finish(data, st, model, cache=None, size=1.0, loose=False, width=1.0, clear=False):
    """The picture on its line. WebP works in blocks and swallows more or less fine print by where a line lies: when only that check fails, the pack
    moves by up to two pixels, in a fixed order, to the first place that keeps the print. The limit stays."""
    if width != 1.0:
        im, b = Image.open(io.BytesIO(data)).convert("RGB"), io.BytesIO()
        im.resize((round(im.width * width), im.height), Image.Resampling.LANCZOS).save(b, "PNG")
        webp, note = finish(b.getvalue(), st, model, cache, size, loose, clear=clear)
        return webp, note | {"master_sha256": sha(data), "width": width}
    tries = []
    for px in st["frame"]["nudge"]:
        tries.append(at(data, st, model, cache, size, loose, clear, px))
        if tries[-1][1]["fails"] != ["fine print differs from the photo"]:
            return tries[-1]
    return tries[0]


def at(data, st, model, cache, size, loose, clear, nudge):
    """(webp bytes, record). Raises render.Held when the master cannot meet the standard."""
    im = Image.open(io.BytesIO(data)).convert("RGB")
    if min(im.size) < st["min_photo_px"]:
        raise render.Held(f"the master is only {min(im.size)} px on its short side; {st['min_photo_px']} is the minimum")
    if max(im.size) > 2400:
        im.thumbnail((2400, 2400), Image.Resampling.LANCZOS)
    rgb = np.asarray(im, np.float32)
    first, own = outline(im, model, cache)
    if loose:      # the outline from the plain ground keeps patches of shadow between stems and roots
        first = own
    if clear:
        first = round_corners(first, rgb)
    render.whole(first)
    st = st | {"busy": True, "frame": frame(st["frame"], first, size * (st["frame"]["loose"] if loose else 1), nudge)}      # the goods only, edge colours from the goods
    mask = render.tidy(np.clip((first - .25) / .75, 0, 1))
    col, al, mat, _ = render.place(rgb, mask, st)
    col = render.sharpen(col, al, st)
    # measured before the shadow is laid under the pack: nothing added can hide a fault
    found = checks.measure(encode(col, al, st), rgb, first, mat, st)
    bad = checks.fails(found, st)
    s = ground(al, st) * (1 - al)
    both = al + s
    shade = np.array(st["ground_shadow"]["colour"], np.float32)
    webp = encode((col * al[..., None] + shade * s[..., None]) / np.maximum(both, 1e-4)[..., None], both, st)
    if checks.frame(checks.on_page(webp, st["page_rgb"]), np.array(st["page_rgb"], np.float32), st["bare_frame"]) > st["limits"]["frame_edge"]:
        bad.append("the picture's edge shows against the page colour")
    return webp, {"result": "fail" if bad else "pass", "style": st["version"], "master_sha256": sha(data), "size": size, "outline_from": "model" if first is own else "ground",
                  "picture_sha256": sha(webp), "bytes": len(webp), "checks": found, "fails": bad}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--lock", required=True)
    ap.add_argument("--model", default=os.environ.get("PRODUCT_RENDER_MODEL", str(matte.MODEL)))
    ap.add_argument("--cache", default=os.environ.get("PRODUCT_RENDER_CACHE", str(matte.CACHE)))
    ap.add_argument("names", nargs="*")
    args = ap.parse_args(argv)
    products = json.loads(Path(args.lock).read_text("utf-8"))["products"]
    names = args.names or sorted(products)
    masters, wrong = {}, [n for n in names if n not in products]
    for n in set(names) - set(wrong):
        f = Path(products[n]["master"])
        masters[n] = f.read_bytes() if f.is_file() else b""
        if sha(masters[n]) != products[n]["master_sha256"]:
            wrong.append(n)
    if wrong or not Path(args.model).is_file():
        print("nothing made; not the locked master: " + ", ".join(sorted(wrong)) if wrong else f"outline model missing: {args.model}", file=sys.stderr)
        return 2
    cv2.setNumThreads(1)      # the same sums in the same order every time
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    try:
        with release.only_writer(out):
            return write(args, products, names, masters, out)
    except BlockingIOError:
        print(f"another run is writing to {out}; nothing made", file=sys.stderr)
        return 2


def write(args, products, names, masters, out):
    st, held = load_style(), 0
    for n in names:
        try:
            webp, note = finish(masters[n], st, args.model, args.cache, products[n].get("size", 1.0), products[n].get("loose", False), products[n].get("width", 1.0), products[n].get("clear", False))
        except render.Held as e:
            webp, note = b"", {"result": "fail", "style": st["version"], "master_sha256": sha(masters[n]), "fails": [str(e)]}
        target = out / f"{n}.webp"
        if note["fails"]:
            held += 1
            target.unlink(missing_ok=True)
        else:
            release.put(out, target.name, webp)
        release.put(out, f"{n}.json", (json.dumps(note, indent=1, sort_keys=True) + "\n").encode())
        print(f"{'held' if note['fails'] else 'pass'} {n} {'; '.join(note['fails'])}".rstrip(), flush=True)
    return 1 if held else 0


if __name__ == "__main__":
    sys.exit(main())
