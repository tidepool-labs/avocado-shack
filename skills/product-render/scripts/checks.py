"""Measured checks: the finished picture as a shopper sees it (on the page colour) against the untouched photo it came from.

Nothing the renderer worked out on the way is trusted here, only where it put the photo: the light change, the colours, the print and
what was cut away are all measured again from the two pictures."""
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
    w = inside.astype(np.float32)
    near = np.maximum(cv2.GaussianBlur(w, (0, 0), 12), 1e-3)
    ha, hb = (x - cv2.GaussianBlur(x * w, (0, 0), 12) / near for x in (a, b))      # of the goods only: behind them is a shelf in one and the page in the other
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


def moved(x, mat, size):
    """The photo (or its outline) in the place the picture has it, and nothing else done to it."""
    k = float(mat[0][0])
    if k < 1 and (sig := .45 * (1 / k - 1)) > .05:
        x = cv2.GaussianBlur(x, (0, 0), sig)
    return cv2.warpAffine(x, np.float32(mat), (size, size), flags=cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_REPLICATE)


def smooth(x, inside, sigma):
    """Blur that only looks at pixels inside, so nothing beside the product colours it."""
    m = inside.astype(np.float32)
    return cv2.GaussianBlur(x * m[..., None], (0, 0), sigma) / np.maximum(cv2.GaussianBlur(m, (0, 0), sigma), 1e-3)[..., None]


def lost(photo, paper, bare, product):
    """Pixels that are clearly goods in the untouched photo but bare page in the picture. The deep shadow at the foot of the goods is dark
    too, but it fades out: a lost piece has a sharp edge, and lost print has fine lines. Paper has neither."""
    share = photo / paper
    goods = (share.max(2) - share.min(2) > .38) | (share.mean(2) < .40)
    hit = cv2.morphologyEx(goods.astype(np.uint8), cv2.MORPH_OPEN, np.ones((5, 5), np.uint8)) & bare
    hit = cv2.morphologyEx(hit, cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))  # thinner than this is the outline's own tolerance
    near = cv2.dilate(product.astype(np.uint8), np.ones((9, 9), np.uint8)) > 0
    n, lab_, stat, _ = cv2.connectedComponentsWithStats(hit, connectivity=8)
    total = sum(int(stat[i, cv2.CC_STAT_AREA]) for i in range(1, n) if stat[i, cv2.CC_STAT_AREA] >= 30 and edge_step(photo, lab_ == i, near) > EDGE)
    grey = photo.mean(2)
    line = ((cv2.GaussianBlur(grey, (0, 0), 3) - grey) > 18) & (bare > 0) & ~near
    word = cv2.morphologyEx(line.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    n, _, stat, _ = cv2.connectedComponentsWithStats(word, connectivity=8)
    return total + sum(int(stat[i, cv2.CC_STAT_AREA]) for i in range(1, n) if stat[i, cv2.CC_STAT_AREA] >= 60)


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


def dark_added(seen, source, product):
    """How much darker than the photo the ground just under the product's lowest edge is, in levels. Below 0: the photo's shadow was faded."""
    s = seen.shape[0]
    low = np.where(product.any(0), s - 1 - np.argmax(product[::-1], 0), -1)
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


def measure(webp, photo, first, mat, st):
    """``photo``: the untouched photo. ``first``: the outline model's own answer for it, 0..1, before anything was changed. ``mat``: where
    the photo went in the picture."""
    page, s = np.array(st["page_rgb"], np.float32), st["size"]
    seen = on_page(webp, st["page_rgb"])
    shown = np.asarray(Image.open(io.BytesIO(webp)).convert("RGBA"), np.float32)[..., 3] / 255
    was, own = np.clip(moved(photo, mat, s), 0, 255), np.clip(moved(first, mat, s), 0, 1)
    product, solid = shown > .5, cv2.erode((shown > .98).astype(np.uint8), np.ones((5, 5), np.uint8)) > 0
    light = seen[solid].mean(0) / np.maximum(was[solid].mean(0), 1)      # one even light change is allowed, in small limits; all else is a colour change
    even = np.clip(was * light, 0, 255)
    off = np.linalg.norm(smooth(lab(seen), solid, 6) - smooth(lab(even), solid, 6), axis=2)[solid]
    rim = np.concatenate([photo[:20].reshape(-1, 3), photo[-20:].reshape(-1, 3), photo[:, :20].reshape(-1, 3), photo[:, -20:].reshape(-1, 3)])
    gone = int(((own > .5) & (shown < .1)).sum())      # the model called it product and it is not shown
    if not st.get("busy"):      # in front of a shelf there is no paper, so what else was goods cannot be told
        gone += lost(was, np.maximum(np.median(rim, 0), 1), (np.abs(seen - page).max(2) < 12).astype(np.uint8), product)
    ys, xs = np.nonzero(product)
    foot = int(ys.max())
    out = {"frame_edge": frame(seen, page, st["bare_frame"]), "label_detail": round(detail(seen.mean(2), was.mean(2), solid), 3),
           "colour_mean": round(float(off.mean()), 2), "colour_worst": round(float(np.percentile(off, 99.5)), 2),
           "light_change": round(float(np.abs(light - 1).max()), 3), "cast": round(float(light.max() / light.min()), 3),
           "size_in_frame": round(float(max(xs.max() - xs.min(), foot - ys.min()) + 1) / s, 3), "ground_line": round((foot + 1) / s, 3),
           "look": round(float(np.sqrt(product.mean())), 3), "dark_added": round(dark_added(seen, even, own > .5), 1),
           "lost_product": round(gone / max(1, int(product.sum())), 4)}
    if st.get("busy"):
        out["outline_width"], out["extra_pieces"] = outline(own)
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
    if found["colour_mean"] > lim["colour_mean"] or found["colour_worst"] > lim["colour_worst"] or found["cast"] > lim["cast"]:
        bad.append("the product's colour differs from the photo")
    if not lim["size_in_frame"][0] <= found["size_in_frame"] <= lim["size_in_frame"][1]:
        bad.append("the product is too small or too large in the picture")
    if found["light_change"] > lim["light_change"]:
        bad.append("the product is much lighter or darker than in the photo")
    if found["dark_added"] > lim["dark_added"]:
        bad.append("something dark was added under the product")
    if found["lost_product"] > lim["lost_product"]:
        bad.append("a part of the product was cut away")
    if found.get("outline_width", 0) > lim["outline_width"]:
        bad.append("the outline is not sure on this background; take the photo in front of something plain")
    if found.get("extra_pieces"):
        bad.append("more than one thing was cut out; move the other goods away")
    return bad
