#!/usr/bin/env python3
"""Render a product photo the Avocado Shack way: the product alone, floating on the page colour. See ../SKILL.md.

render.py --out DIR PHOTO [PHOTO ...]     one <stem>.webp and one <stem>.json (manifest with the checks) per photo
render.py --out DIR --list FILE           the photos named in FILE, one path per line

Exit 0: every picture passed its checks. Exit 1: at least one was held (its .json says why; no .webp is written for it).
Exit 2: wrong use or a missing tool. Same photo, same style.json, same model file: same bytes out.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import checks  # noqa: E402
import matte  # noqa: E402

STYLE = HERE.parent / "style.json"


class Held(Exception):
    """This photo cannot be rendered to the standard; the text says why in plain words."""


SCREENSHOT = "this looks like a screenshot. Use an original photo of the product"


def screenshot_name(photo):
    # A phone's default capture name, with or without a date or sequence number.
    return re.fullmatch(r"screen[ _-]*(?:shot|capture)(?:[ ._-]*\(?[0-9].*)?", Path(photo).stem, re.I) is not None


def phone_controls(im):
    """A renamed, stripped capture can still show all three phone controls."""
    w, h = im.size
    if w < 400 or h < 1.8 * w:
        return False

    def marks(y):
        # Compare the ends at a common width. Look for ink on plain strips
        # on either a light or a dark screen, away from the product.
        strip = im.crop((0, y, w, y + w // 10)).convert("L").resize((400, 40))
        grey = np.asarray(strip, dtype=np.int16)
        ink = np.abs(grey - np.median(grey)) > 90
        if ink.mean() > .15:
            return []
        return cv2.connectedComponentsWithStats(ink.astype(np.uint8))[2][1:]

    # Solid, centred swipe bar. It must coincide with both clock digits
    # at top left and a battery-sized mark at top right.
    if not any(80 <= width <= 176 and 3 <= height <= 9 and abs(x + width / 2 - 200) <= 6 and count >= .8 * width * height
               for x, _, width, height, count in marks(h - w // 10)):
        return False
    top = marks(0)
    digits = sum(8 <= x <= 106 and 2 <= width <= 14 and 7 <= height <= 18 for x, _, width, height, _ in top)
    return digits >= 3 and any(310 <= x <= 373 and 18 <= width <= 38 and 6 <= height <= 18 for x, _, width, height, _ in top)


def sha(data) -> str:
    return hashlib.sha256(data).hexdigest()


def load_style(path=STYLE):
    st = json.loads(Path(path).read_text("utf-8"))
    st["page_rgb"] = [int(st["page"][i:i + 2], 16) for i in (1, 3, 5)]
    return st


def open_photo(data):
    im = Image.open(io.BytesIO(data))
    im.load()
    # A renamed capture can still identify itself. Read only the Software
    # fields, never infer this from portrait proportions or free-form notes.
    for maker in (im.info.get("Software"), im.getexif().get(305)):
        if isinstance(maker, str) and re.fullmatch(r"screen[ _-]*(?:shot|capture)", maker.strip(), re.I):
            raise Held(SCREENSHOT)
    upright = ImageOps.exif_transpose(im).convert("RGB")
    if phone_controls(upright):
        raise Held(SCREENSHOT)
    return upright


# ------------------------------------------------------------------ light: turn the photo's own paper into the page colour
def paper(rgb, product, st):
    """(the bare background as a smooth surface, its gain, how plain it is 0..1). The surface is fitted to empty cells; a cast shadow gets
    almost no say. Plain: the share of empty cells within 12 levels of that surface; 0 when it is not pale at all."""
    n, k = 64, np.zeros(6)
    h, w = product.shape
    small = cv2.resize(rgb, (n, n), interpolation=cv2.INTER_AREA)
    near = cv2.dilate((cv2.resize(product, (n, n), interpolation=cv2.INTER_AREA) > .008).astype(np.uint8), np.ones((5, 5), np.uint8))
    free = near.ravel() == 0
    if free.sum() < n * n // 12:
        return None, None, 0.0      # the product fills the photo: no paper to measure
    yy, xx = np.mgrid[0:n, 0:n] / (n - 1) - .5
    term = lambda x, y: np.stack([np.ones_like(x), x, y, x * y, x * x, y * y], -1)  # noqa: E731
    a = term(xx, yy).reshape(-1, 6)[free]
    big = term(*np.meshgrid((np.arange(w) + .5) / w * n / (n - 1) - .5 / (n - 1) - .5, (np.arange(h) + .5) / h * n / (n - 1) - .5 / (n - 1) - .5))
    out, even = np.empty_like(rgb), np.ones(int(free.sum()), bool)
    for c in range(3):
        v = small[..., c].ravel()[free].astype(np.float64)
        weight = np.where(np.abs(v - np.quantile(v, .7)) < 12, 1.0, .01)
        for _ in range(8):
            k = np.linalg.solve(a.T @ (a * weight[:, None]) + np.eye(6) * 1e-9, a.T @ (v * weight))
            left = v - a @ k
            weight = np.where(left < -2.5, .02, 1 / (1 + np.abs(left)))
        even &= np.abs(v - a @ k) < 12
        out[..., c] = np.maximum(big @ k, 1)
    lo, hi = st["light"]["paper_gain"]
    gain = np.array(st["page_rgb"]) / out.reshape(-1, 3).mean(0)
    fair = ((gain >= lo) & (gain <= hi)).all() and gain.max() / gain.min() <= st["light"]["cast"]      # more than this is no small correction any more
    return out, gain, float(even.mean()) if fair else 0.0


def missed(rgb, mask):
    """Goods beside the product that the outline model left out (a whole orange behind a jar), never a deep or warm shadow. Goods have a
    sharp outer edge, and most have a colour of their own. Measured on the shop's 170 pictures: goods 60 to 122 levels of edge and .30 or
    more of tint; shadows .25 at most, with 54 or less except for a few thin strips. What this leaves out wrongly, ``lost_product`` holds."""
    rim = np.concatenate([rgb[:20].reshape(-1, 3), rgb[-20:].reshape(-1, 3), rgb[:, :20].reshape(-1, 3), rgb[:, -20:].reshape(-1, 3)])
    share = rgb / np.maximum(np.median(rim, axis=0), 1)
    tint, luma = share.max(2) - share.min(2), share.mean(2)
    weak = ((tint > .15) | (luma < .66)).astype(np.uint8)
    strong = (tint > .38) | (luma < .45)
    core = (mask > .5).astype(np.uint8)
    left = cv2.morphologyEx(weak & (1 - cv2.dilate(core, np.ones((5, 5), np.uint8))), cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
    n, lab, stat, _ = cv2.connectedComponentsWithStats(left, connectivity=8)
    keep, near = np.zeros(core.shape, np.uint8), cv2.dilate((mask > .3).astype(np.uint8), np.ones((9, 9), np.uint8)) > 0
    for i in range(1, n):
        one = lab == i
        if stat[i, cv2.CC_STAT_AREA] > .002 * core.size and strong[one].mean() > .4:
            edge = checks.edge_step(rgb, one, near)
            if edge > checks.EDGE or (edge > 45 and np.median(tint[one]) > .28):
                keep |= one.astype(np.uint8)
    if not keep.any():
        return mask
    keep |= cv2.dilate(keep, np.ones((7, 7), np.uint8)) & weak
    return np.maximum(mask, cv2.GaussianBlur(keep.astype(np.float32), (0, 0), 1.2))


def whole(mask):
    """Hold goods that run out of the photo: the pack itself, or a neighbour that was cut out with it."""
    edge = np.concatenate([mask[:3].max(0), mask[-3:].max(0), mask[:, :3].max(1), mask[:, -3:].max(1)]) > .5
    if edge.sum() > .01 * sum(mask.shape):
        raise Held("the product, or another one beside it, runs out of the photo; leave space all round and move the others away")


def tidy(mask):
    """Firm the outline and drop crumbs of paper texture."""
    a = np.clip((mask - .06) / .86, 0, 1)
    n, lab, stat, _ = cv2.connectedComponentsWithStats((a > .5).astype(np.uint8), connectivity=8)
    if n < 2:
        raise Held("no product found in the photo")
    big = stat[1:, cv2.CC_STAT_AREA].max()
    for i in range(1, n):
        if stat[i, cv2.CC_STAT_AREA] < big * .0006:
            a[lab == i] = 0
    return a


def near_light(seen, al, page, st):
    """How much of the photo's own shadow to keep, 0..1: all of it where the goods touch the ground, falling off fast (``curve``), none past
    ``fade`` px. A broad dark shadow kept at one strength and then stopped looks like a band. The same for every product and every side.
    Never cuts into the goods."""
    r = st["near"]
    t = np.clip(1 - cv2.distanceTransform((al <= .5).astype(np.uint8), cv2.DIST_L2, 5) / r["fade"], 0, 1)
    need = np.maximum((page - seen) / page, 0).max(2)
    need = np.clip((need - r["haze"]) / (1 - r["haze"]), 0, 1)     # paper grain is not a shadow
    return need * t ** r["curve"]


def inside(st, ramp):
    """1 in the picture, falling to 0 over ``ramp`` of its size before the bare outer frame."""
    s = st["size"]
    e = np.minimum(np.arange(s), s - 1 - np.arange(s)).astype(np.float32) / s
    t = np.clip((e - st["bare_frame"] - .002) / ramp, 0, 1)
    t = t * t * (3 - 2 * t)
    return np.outer(t, t)


# ------------------------------------------------------------------ frame: every product looks equally large and stands on one line
def place(flat, a, st):
    ys, xs = np.nonzero(a > .5)
    box = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
    _col, al, mat, _raw = fit(flat, a, box, st)
    for _ in range(2):  # clear rims reach past the firm outline: fit again to everything that shows well
        ys, xs = np.nonzero(al > .3)
        k, left, top = mat[0, 0], mat[0, 2], mat[1, 2]
        wide = (xs.min() - left) / k, (xs.max() + 1 - left) / k, (ys.min() - top) / k, (ys.max() + 1 - top) / k
        box = min(box[0], wide[0]), max(box[1], wide[1]), min(box[2], wide[2]), max(box[3], wide[3])
        col, al, mat, raw = fit(flat, a, box, st)
    return col, al, mat, raw


def fit(flat, a, box, st):
    s, f, page = st["size"], st["frame"], np.array(st["page_rgb"], np.float32)
    x0, x1, y0, y1 = box
    # by the area one sees: a full square basket at the length of a bottle would look twice as big.
    k = min(f["widest"] * s / (x1 - x0), f["tallest"] * s / (y1 - y0), f["look"] * s / float(np.sqrt((a > .5).sum())), f["max_enlarge"])
    mid = .5 + (y1 - y0) * k / s / 2
    foot = min(f["ground"], mid + f["pull_to_ground"] * max(0, f["ground"] - mid))
    mat = np.float32([[k, 0, s / 2 - (x0 + x1) / 2 * k], [0, k, foot * s - y1 * k]])
    if k < 1 and (sig := .45 * (1 / k - 1)) > .05:
        flat, a = cv2.GaussianBlur(flat, (0, 0), sig), cv2.GaussianBlur(a, (0, 0), sig)
    seen = cv2.warpAffine(flat, mat, (s, s), flags=cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_CONSTANT, borderValue=st["page_rgb"])
    al = np.clip(cv2.warpAffine(a, mat, (s, s), flags=cv2.INTER_CUBIC), 0, 1)
    if st.get("busy"):
        return own_edges(seen, al), al, mat, seen
    al = np.maximum(al, np.maximum(clear_parts(seen, al, page, st) * inside(st, .02), near_light(seen, al, page, st) * inside(st, .02)))
    thin = np.clip(al, .02, 1)[..., None]
    return np.clip((seen - (1 - thin) * page) / thin, 0, 255), al, mat, seen


def own_edges(seen, al):
    """The soft edge pixels hold some of the wall behind the goods. Give each the colour of the nearest pixel that is all goods."""
    whole = (cv2.erode((al > .97).astype(np.uint8), np.ones((3, 3), np.uint8)) == 0).astype(np.uint8)
    if whole.all():
        raise Held("no firm outline of the product")
    _, lab = cv2.distanceTransformWithLabels(whole, cv2.DIST_L2, 5, labelType=cv2.DIST_LABEL_PIXEL)
    table = np.zeros((lab.max() + 1, 3), np.float32)
    table[lab[whole == 0]] = seen[whole == 0]
    return np.where((whole == 1)[..., None], table[lab], np.clip(seen, 0, 255))


def clear_parts(seen, al, page, st):
    """How much of clear plastic and glass to keep beside the firm outline, 0..1. A moulded rim catches light: it has strong bright and
    strong dark lines side by side (22 levels or more each way in the shop's photos). A cast shadow never has both (17 at most), so it
    is left out. A see-through pack has no edge to cut along: inside the hull of goods and rims the photo is shown as it is, and
    outside it fades out over a few pixels, so a lip, a corner or a tab is whole. Such a rim stands off the goods (24 px or more in the
    shop's clear packs); a shiny seam, dry roots or a basket's own lip stay within 12 px and are no reason to keep the ground."""
    r = st["clear"]
    g = seen.mean(2)
    fine = g - cv2.GaussianBlur(g, (0, 0), r["line_sigma"])
    line = np.clip((np.abs(fine) - r["line_from"]) / r["line_range"], 0, 1).astype(np.float32)
    firm = (al > .5).astype(np.uint8)
    zone = cv2.dilate(firm, np.ones((r["reach"], r["reach"]), np.uint8))
    outside = zone & (1 - cv2.dilate(firm, np.ones((5, 5), np.uint8)))
    sharp = cv2.morphologyEx(((line > .5).astype(np.uint8)) & outside, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    n, lab, stat, _ = cv2.connectedComponentsWithStats(sharp, connectivity=8)
    rim, away = np.zeros(firm.shape, np.uint8), cv2.distanceTransform(1 - firm, cv2.DIST_L2, 5)
    for i in range(1, n):  # a rim is a long line; grain and paper marks are short
        if max(stat[i, cv2.CC_STAT_WIDTH], stat[i, cv2.CC_STAT_HEIGHT]) >= r["min_length"]:
            low, high = np.percentile(fine[lab == i], (5, 95))
            if min(-low, high) >= r["both_ways"] and np.percentile(away[lab == i], 90) >= r["stands_off"]:
                rim[lab == i] = 1
    if not rim.any():
        return np.zeros(firm.shape, np.float32)
    points = cv2.findNonZero(firm | rim)
    pack = cv2.fillConvexPoly(np.zeros(firm.shape, np.uint8), cv2.convexHull(points), 1)
    t = np.clip(1 - cv2.distanceTransform(1 - pack, cv2.DIST_L2, 5) / r["fade"], 0, 1)
    keep = (t * t * (3 - 2 * t)).astype(np.float32)
    need = np.maximum((page - seen) / page, (seen - page) / (255 - page)).max(2)
    return np.clip(need * keep, 0, 1)


def sharpen(col, al, st):
    p = st["sharpen"]
    hi = col - cv2.GaussianBlur(col, (0, 0), p["sigma"])
    hi = np.sign(hi) * np.maximum(np.abs(hi) - p["threshold"], 0)
    return np.clip(col + p["amount"] * hi * (al > .98)[..., None], 0, 255)


def layers(col, al):
    """Colour and outline as one picture. Bare pixels get a warm dark colour nobody sees; it keeps a shrunk edge from turning grey."""
    c = (col * al[..., None]) / np.maximum(al, 1e-4)[..., None]
    c = np.where((al < 1e-3)[..., None], np.array([62, 46, 30], np.float32), c)
    return Image.fromarray(np.clip(np.dstack([c, al * 255]) + .5, 0, 255).astype(np.uint8), "RGBA")


def render(data, st, model, cache=None):
    """(webp bytes, manifest). Raises Held when the photo cannot meet the standard."""
    im = open_photo(data)
    side = max(im.size)
    if min(im.size) < st["min_photo_px"]:
        raise Held(f"the photo is only {min(im.size)} px on its short side; {st['min_photo_px']} is the minimum")
    if side > 2400:
        im.thumbnail((2400, 2400), Image.Resampling.LANCZOS)
    rgb = np.asarray(im, np.float32)
    mask = first = matte.outline(im, model, cache, sha(data))
    whole(mask)
    _, _, plain = paper(rgb, mask, st)
    st = {**st, "busy": plain < st["light"]["plain_from"]}
    if st["busy"]:      # a shelf, a kitchen: no paper to match, so the photo keeps its own light and only the goods stay
        flat, gain = rgb, [1.0, 1.0, 1.0]
        mask = np.clip((mask - .25) / .75, 0, 1)      # a little inside the outline: the wall shows in its softest part
    else:
        mask = missed(rgb, mask)
        bg, gain, _ = paper(rgb, mask, st)
        if bg is None:
            raise Held("not enough paper around the full pack to measure the background; leave more space all round")
        flat = np.clip(rgb * (np.array(st["page_rgb"], np.float32) / bg), 0, 255)
    col, al, mat, _ = place(flat, tidy(mask), st)
    picture = layers(sharpen(col, al, st), al)
    buf = io.BytesIO()
    picture.save(buf, "WEBP", quality=st["webp_quality"], alpha_quality=100, method=6)
    webp = buf.getvalue()
    found = checks.measure(webp, rgb, first, mat, st)
    fails = checks.fails(found, st)
    return webp, {"style": st["version"], "photo_sha256": sha(data), "matte_model_sha256": matte.model_sha(model),
                  "picture_sha256": sha(webp), "bytes": len(webp), "background": "busy" if st["busy"] else "plain", "plain": round(plain, 3), "paper_gain": [round(float(g), 4) for g in gain],
                  "transform": [[round(float(v), 4) for v in row] for row in mat], "checks": found, "fails": fails}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--list")
    ap.add_argument("--style", default=str(STYLE))
    ap.add_argument("--model", default=os.environ.get("PRODUCT_RENDER_MODEL", str(matte.MODEL)))
    ap.add_argument("--cache", default=os.environ.get("PRODUCT_RENDER_CACHE", str(matte.CACHE)))
    ap.add_argument("photos", nargs="*")
    args = ap.parse_args(argv)
    photos = args.photos + ([p for p in Path(args.list).read_text("utf-8").splitlines() if p.strip()] if args.list else [])
    if not photos:
        ap.error("no photo given")
    if not Path(args.model).is_file():
        print(f"outline model missing: {args.model} (see SKILL.md, set-up)", file=sys.stderr)
        return 2
    cv2.setNumThreads(1)  # the same sums in the same order every time
    st, out, held = load_style(args.style), Path(args.out), 0
    out.mkdir(parents=True, exist_ok=True)
    for photo in photos:
        stem = Path(photo).stem
        try:
            if screenshot_name(photo):
                raise Held(SCREENSHOT)
            webp, note = render(Path(photo).read_bytes(), st, args.model, args.cache)
        except (Held, OSError) as e:
            webp, note = b"", {"style": st["version"], "fails": [str(e)]}
        note = {"photo": Path(photo).name, "result": "held" if note["fails"] else "pass", **note}
        target = out / f"{stem}.webp"
        if note["fails"]:
            held += 1
            target.unlink(missing_ok=True)
        else:
            target.write_bytes(webp)
        (out / f"{stem}.json").write_text(json.dumps(note, indent=1, sort_keys=True) + "\n")
        print(f"{note['result']:4} {stem} {'; '.join(note['fails'])}".rstrip(), flush=True)
    return 1 if held else 0


if __name__ == "__main__":
    sys.exit(main())
