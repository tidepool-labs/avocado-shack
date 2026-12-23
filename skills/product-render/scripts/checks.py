"""Measured checks: the finished picture as a shopper sees it (on the page colour) against the photo it came from."""
from __future__ import annotations

import io

import cv2
import numpy as np
from PIL import Image


def on_page(webp, page):
    im = Image.open(io.BytesIO(webp)).convert("RGBA")
    return np.asarray(Image.alpha_composite(Image.new("RGBA", im.size, (*page, 255)), im).convert("RGB"), np.float32)


def lab(rgb):
    return cv2.cvtColor((np.clip(rgb, 0, 255) / 255).astype(np.float32), cv2.COLOR_RGB2LAB)


def detail(a, b, inside, win=21):
    """How alike the fine detail (print, edges) is, window by window: the lowest percentile where the photo has any detail."""
    k = (win, win)
    ha, hb = a - cv2.GaussianBlur(a, (0, 0), 12), b - cv2.GaussianBlur(b, (0, 0), 12)
    w = inside.astype(np.float32)
    n = np.maximum(cv2.blur(w, k), 1e-3)

    def mean(x):
        return cv2.blur(x * w, k) / n

    ma, mb = mean(ha), mean(hb)
    va, vb = np.maximum(mean(ha * ha) - ma * ma, 0), np.maximum(mean(hb * hb) - mb * mb, 0)
    alike = (mean(ha * hb) - ma * mb) / np.sqrt(np.maximum(va * vb, 1e-6))
    use = inside & (n > .9) & (vb > 60)
    return float(np.percentile(alike[use], 1)) if use.sum() >= 200 else 1.0


def frame(seen, page, share):
    """Largest step between the picture's outer frame and the page colour, 0..255. Anything a shopper could see as a box shows here."""
    s = seen.shape[0]
    b = round(s * share)
    ring = np.ones(seen.shape[:2], bool)
    ring[b:-b, b:-b] = False
    return int(np.abs(seen - page).max(2)[ring].max())


def lost(seen, raw, product, page):
    """Share of the product's area that is clearly goods in the photo (strong colour or dark) but bare page in the picture. The deep
    shadow at the foot of the goods is dark too, but it fades out; a lost piece ends in a sharp edge, so only those pieces count."""
    share = raw / page
    goods = (share.max(2) - share.min(2) > .38) | (share.mean(2) < .40)
    goods = cv2.morphologyEx(goods.astype(np.uint8), cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    hit = goods & (np.abs(seen - page).max(2) < 12).astype(np.uint8)
    hit = cv2.morphologyEx(hit, cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))  # thinner than this is the outline's own tolerance
    n, lab, stat, _ = cv2.connectedComponentsWithStats(hit, connectivity=8)
    near = cv2.dilate((product > .3).astype(np.uint8), np.ones((9, 9), np.uint8)) > 0
    total = 0
    for i in range(1, n):
        if stat[i, cv2.CC_STAT_AREA] >= 30 and edge_step(raw, lab == i, near) > EDGE:
            total += int(stat[i, cv2.CC_STAT_AREA])
    return total / max(1, int((product > .5).sum()))


EDGE = 80  # levels between a piece and what lies just outside it; measured: shadows 24 to 38, real lost pieces 105 to 208


def edge_step(raw, piece, near):
    """Median brightness and colour step across the free outer edge of a piece, from 3 px inside to 5 px outside."""
    k = np.ones((3, 3), np.uint8)
    m = piece.astype(np.uint8)
    out = (cv2.dilate(m, k, iterations=5) > 0) & (cv2.dilate(m, k, iterations=4) == 0) & ~near
    if out.sum() < 12:
        return 0.0
    mean_in = cv2.blur(raw * m[..., None], (17, 17)) / np.maximum(cv2.blur(m.astype(np.float32), (17, 17)), 1e-3)[..., None]
    return float(np.median(np.abs(raw - mean_in).max(2)[out]))


def shadow_under(seen, source, product):
    """How much the style darkened the ground just under the product's lowest edge, in levels 0..255. The photo's own old
    shadow does not count, so a missing shadow cannot hide behind it."""
    s = seen.shape[0]
    ins = product > .5
    low = np.where(ins.any(0), s - 1 - np.argmax(ins[::-1], 0), -1)
    foot = low.max()
    dark = source.mean(2) - seen.mean(2)
    got = [dark[low[x] + 2:low[x] + 9, x].mean() for x in np.nonzero(low > foot - 14)[0] if low[x] + 9 < s]
    return float(np.median(got)) if got else 0.0


def outline(product):
    """(width of the soft edge in px, extra pieces). Behind goods in a busy place there is no paper to compare with, so the outline itself has
    to be sure: a firm one is about 2 px soft all round; a doubtful one is wide. A neighbour cut out with the goods is an extra piece."""
    firm = (product > .5).astype(np.uint8)
    line = firm - cv2.erode(firm, np.ones((3, 3), np.uint8))
    soft = ((product > .1) & (product < .9)).sum() / max(1, int(line.sum()))
    n, _, stat, _ = cv2.connectedComponentsWithStats(firm, connectivity=8)
    areas = sorted((int(stat[i, cv2.CC_STAT_AREA]) for i in range(1, n)), reverse=True)
    return round(float(soft), 2), sum(a > .01 * areas[0] for a in areas[1:])


def measure(webp, source, product, raw, st):
    """``source``: the photo, evenly lit, moved to the same place on the page colour. ``product``: its outline 0..1 there.
    ``raw``: the same photo before anything was cut away."""
    page = np.array(st["page_rgb"], np.float32)
    seen, s = on_page(webp, st["page_rgb"]), st["size"]
    solid = cv2.erode((product > .98).astype(np.uint8), np.ones((5, 5), np.uint8)) > 0
    off = np.linalg.norm(cv2.GaussianBlur(lab(seen), (0, 0), 6) - cv2.GaussianBlur(lab(source), (0, 0), 6), axis=2)[solid]
    ys, xs = np.nonzero(product > .5)
    foot = int(ys.max())
    out = {"frame_edge": frame(seen, page, st["bare_frame"]), "label_detail": round(detail(seen.mean(2), source.mean(2), solid), 3),
           "colour_mean": round(float(off.mean()), 2), "colour_worst": round(float(np.percentile(off, 99.5)), 2),
           "size_in_frame": round(float(max(xs.max() - xs.min(), foot - ys.min()) + 1) / s, 3), "ground_line": round((foot + 1) / s, 3),
           "shadow": round(shadow_under(seen, source, product), 1), "lost_product": 0.0 if st.get("busy") else round(lost(seen, raw, product, page), 4)}
    if st.get("busy"):
        out["outline_width"], out["extra_pieces"] = outline(product)
    for width in st["phone_widths"]:  # the browser shrinks the picture; the frame must stay bare there too
        small = cv2.resize(seen, (width, width), interpolation=cv2.INTER_AREA)
        out[f"frame_edge_{width}"] = frame(small, page, st["bare_frame"])
    return out


def fails(found, st):
    lim, bad = st["limits"], []
    if max(v for k, v in found.items() if k.startswith("frame_edge")) > lim["frame_edge"]:
        bad.append("the picture's edge shows against the page colour")
    if found["label_detail"] < lim["label_detail"]:
        bad.append("fine print differs from the photo")
    if found["colour_mean"] > lim["colour_mean"] or found["colour_worst"] > lim["colour_worst"]:
        bad.append("the product's colour differs from the photo")
    if not lim["size_in_frame"][0] <= found["size_in_frame"] <= lim["size_in_frame"][1]:
        bad.append("the product is too small or too large in the picture")
    if not lim["shadow"][0] <= found["shadow"] <= lim["shadow"][1]:
        bad.append("the soft shadow under the product is missing or too strong")
    if found["lost_product"] > lim["lost_product"]:
        bad.append("a part of the product was cut away")
    if found.get("outline_width", 0) > lim["outline_width"]:
        bad.append("the outline is not sure on this background; take the photo in front of something plain")
    if found.get("extra_pieces"):
        bad.append("more than one thing was cut out; move the other goods away")
    return bad
