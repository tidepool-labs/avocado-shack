#!/usr/bin/env python3
"""Shop photo -> studio master, made once, read by two strangers, then kept. See ../SKILL.md, "Studio pictures".

make(job, draw, read, work) does the work. It calls no model itself; the caller hands in two connections:
    draw(prompt, pictures, form) -> PNG or JPEG bytes          pictures: list of PNG bytes, form: "portrait", "square" or "landscape"
    read(question, pictures, schema) -> dict                   a fresh reader each time, never the maker; schema: JSON schema of the answer
job: {"name", "product", "photo": path of the original, "box": [left, top, right, bottom] of the pack as shares of the upright photo,
      "turn": quarter turns clockwise (0), "goods": plain words for loose goods without a pack (none), "round": true for a jar, tub or bottle (its width is not measured), "proof": [paths of sharper photos of the same print]}
Everything lies in work/<name>/, so a new start goes on where the last one ended. A kept master is never made again. One run per product at a
time: a second one gets BlockingIOError.
"""
from __future__ import annotations

import io
import json
import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps

import checks
import matte
import release
import render
import studio

sha = render.sha
TRIES, PASS = 8, 8

PACK = """Re-photograph this exact retail product as a professional studio packshot for a first-class food shop. The photo is the only truth about the product.

KEEP EXACTLY: the same single package, its real shape and proportions, lid or cap, colour of glass, paper, food and liquid, and the whole printed label: every word, letter, number, logo, drawing, colour and its place, as printed. If a small word cannot be read in the photo, leave it as soft as it is there; never invent, correct, translate or complete text. Add nothing and leave nothing of the package out.

CHANGE ONLY HOW IT WAS PHOTOGRAPHED: camera exactly level and straight in front, long lens; one very large soft light from the upper left, a gentle white fill from the right; no reflection of a room, lamp or person, no glare over the label. A bag stands upright, a bar or box lies square to the camera. Leave out dust, scratches, shelf, neighbours, and what was stamped, stuck or written on this one item after printing: date, lot code, price. Crisp focus, true neutral colours, no filter, no drawing or 3D look.

SETTING: alone and centred on a completely even warm ivory background, RGB 247 242 231, filling about 80 percent, whole, with free space all round, a small soft contact shadow directly below. No props, hands, border or watermark.

THE RESULT SHOWS ONE PACKAGE, ONCE, WHOLE. Picture 1 is the package. Picture 2 is only a reading aid, the smallest places of the same package enlarged, with white between them: print them at their own small place, never show it itself. Drawings, seals and logos are print, copied line by line. A pattern that runs into a fold or the edge stays cut off there. Where a fold swallows a letter or digit, the fold is drawn there, dark and clear: never close the gap, or the rest reads as another word or number."""
GOODS = """Turn picture 1 into a studio product photo of {goods}, exactly the ones in its middle. Keep the same pieces: their number, places, shapes, colours, spots, stems and leaves, and the same basket if there is one. Real fresh goods as they are: the same natural sheen as in the photo, neither waxed nor dusty, not sharper than a good camera shows them, not more even, nothing added. Leave out loose dry leaves and crumbs, and every piece of a neighbouring basket. No label, sticker, sign or word. Plain, even, warm cream ground (RGB 247 242 231), soft even daylight from the upper left, one soft shadow directly under the goods, camera straight in front and only a little above, all of it inside the picture with space on every side."""
FORM = {"portrait": "Upright picture, 2 wide to 3 high.", "landscape": "Wide picture, 3 wide to 2 high.", "square": "Square picture."}

WORDS = """Picture 1 is a shop photo of one package, picture 2 the whole photo. Product: {product}. Enlarge. "lines": every printed line of its front, letter by letter, top to bottom, capital and small letters exactly (oz is not OZ: compare the height with the digits beside it); never guess. "unreadable": what is printed there but cannot be read, with its place. "quantity": the line with the net weight, volume or count, empty when the front prints none. "quantity_clear": true when each digit and unit of it can be read for certain, or none is printed. "small": up to five places of picture 1 that are hard to copy at a small size, the hardest first (seals and shields with letters, web addresses, the smallest lines), each as [left, top, right, bottom], shares 0 to 1 of picture 1. Leave out dates, lot codes and price stickers."""
CHECK = """You did not make this picture and you are hard to please. Picture 1 is a finished shop picture, picture 2 the true photo of the pack, the others the whole photo and sharper photos of the same print. Product: {product}. Enlarge all. "words_true": every word, number, capital letter and seal that can be read in picture 1 is the same as in the photo, weights and web addresses first (OZ for oz is wrong); a date, lot code or price that is gone is right; print too small to read may be soft, not wrong. "type_true": the lines a customer reads without enlarging, the product name first, have the same kind of letters as in the photo: serif or plain, script or print, upright or slanted; false when one of them has another kind, also when every word is right. No fault: the same letters heavier, softer or with cleaner edges and tips; small lines whose letter ends cannot be told at normal size; a photo too soft to tell; nothing printed. "same_product": same package or goods, number of pieces, shape, colours, content. "content_true": the food that shows through a window, glass or clear box: as many pieces, leaves and bare stems as in the photo, the same gaps and the same empty top; compare above, left, right and below the label one after the other; false when it looks fuller or emptier, brighter light alone is no fault; true when no food shows. "whole": once, nothing cut off or missing. "upright": straight. "mark" 0 to 10 like a picky customer of a first-class food shop: 8 means nothing disturbs, real, no plastic look, no hard edge, no leftover of the shelf. Its size and height in the square are the same rule for every product and no fault. "faults": each fault with its place, the worst first."""
UNSEEN = """You check one thing only. Picture 1 is a finished shop picture, the others are photos of the same product: {product}. In the photo another reader could not read: {places}. Enlarge those places and every other small print or seal in picture 1. "invented": each letter, number, word or sign that can be read in picture 1 and that no photo shows, with its place. Print as soft or as cut off as in the photo is right and is not listed."""


def schema(**kinds):
    one = {"p": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}}, "s": {"type": "string"}, "b": {"type": "boolean"}, "n": {"type": "number"}, "a": {"type": "array", "items": {"type": "string"}}}
    return {"type": "object", "additionalProperties": False, "required": list(kinds), "properties": {k: one[v] for k, v in kinds.items()}}


WORDS_FORM = schema(lines="a", unreadable="a", quantity="s", quantity_clear="b", small="p")
CHECK_FORM = schema(words_true="b", same_product="b", content_true="b", type_true="b", whole="b", upright="b", mark="n", faults="a")
UNSEEN_FORM = schema(invented="a")
RECIPE = sha("\0".join((PACK, GOODS, *FORM.values(), WORDS, CHECK, UNSEEN)).encode())


def png(im):
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


def smaller(im, most=2048):
    im = im.copy()
    im.thumbnail((most, most), Image.Resampling.LANCZOS)
    return im


def enlarged(pack, places, proof):
    """One sheet: the small places cut from the photo at full size, then the sharper photos of the same print."""
    parts = []
    for l, t, r, b in places[:5]:
        box = (round(max(0, l) * pack.width), round(max(0, t) * pack.height), round(min(1, r) * pack.width), round(min(1, b) * pack.height))
        if box[2] - box[0] > 3 and box[3] - box[1] > 3:
            parts.append(pack.crop(box))
    sheet = [ImageOps.contain(p, (1000, 380), Image.Resampling.LANCZOS) for p in parts + proof]
    if not sheet:
        return smaller(pack)
    out, y = Image.new("RGB", (1040, sum(p.height + 24 for p in sheet) + 24), "white"), 24
    for p in sheet:
        out.paste(p, ((1040 - p.width) // 2, y))
        y += p.height + 24
    return out


def keep(path, data):
    """The whole file or none; anything but bytes is written as JSON."""
    release.put(path.parent, path.name, data if isinstance(data, bytes) else (json.dumps(data, indent=1, ensure_ascii=False) + "\n").encode())


def once(path, work):
    """Each answer is asked for once and kept."""
    if not path.exists():
        keep(path, work())
    return json.loads(path.read_text("utf-8"))


def lens(photo):
    """Focal length as on 35 mm film, from the photo's own data; None when it has none."""
    with Image.open(photo) as im:
        v = im.getexif().get_ifd(0x8769).get(0xA405)
    return float(v) if v else None


def print_width(photo, picture, f35, box=(0, 0, 1, 1)):
    """How much wider the print of a flat front is in the picture than on the real pack, 1.0 = right; None when it cannot be measured for sure.

    Matched print gives the plane H from picture to photo; with the lens K, K^-1 H = [a r1, b r2, t]: a/b is the stretch, and r1, r2 must stand at a
    right angle, which tells whether to believe it. Never from the pack's outline: a view from above or a shelf tag makes that too wide."""
    if not f35:
        return None
    sift = cv2.SIFT_create(12000)
    picture = picture.resize((2160, 2160), Image.Resampling.LANCZOS)
    only = np.zeros(photo.size[::-1], np.uint8)      # the same pack often stands beside it
    l, t, r, b = (round(s * n) for s, n in zip(box, photo.size * 2))
    only[max(0, t):b, max(0, l):r] = 255
    (k1, d1), (k2, d2) = (sift.detectAndCompute(np.asarray(im.convert("L")), m) for im, m in ((picture, None), (photo, only)))
    if d1 is None or d2 is None or len(d2) < 2:
        return None
    good = [p[0] for p in cv2.BFMatcher().knnMatch(d1, d2, k=2) if len(p) == 2 and p[0].distance < .75 * p[1].distance]
    if len(good) < 60:
        return None
    a, b = np.float64([k1[m.queryIdx].pt for m in good]), np.float64([k2[m.trainIdx].pt for m in good])
    cv2.setRNGSeed(1)
    h, ok = cv2.findHomography(a, b, cv2.RANSAC, 4, maxIters=20000, confidence=.9999)
    if h is None or ok.sum() < 60:
        return None
    ok = ok.ravel() > 0
    f = f35 / 36 * max(photo.size)
    back = np.linalg.inv(np.array([[f, 0, photo.width / 2], [0, f, photo.height / 2], [0, 0, 1]]))

    def stretch(rows):
        g = back @ cv2.findHomography(a[rows], b[rows], 0)[0]
        x, y = np.linalg.norm(g[:, 0]), np.linalg.norm(g[:, 1])
        return y / x, abs(float(g[:, 0] @ g[:, 1])) / (x * y)

    rows, rng = np.nonzero(ok)[0], np.random.default_rng(1)
    wide, angle = stretch(rows)
    halves = [stretch(rng.choice(rows, len(rows) // 2, replace=False))[0] for _ in range(20)]
    steady = (np.percentile(halves, 90) - np.percentile(halves, 10)) / 2
    return float(wide) if angle <= .03 and steady <= .01 and math.isfinite(wide) else None


def make(job, draw, read, work, model=matte.MODEL, cache=matte.CACHE, tries=TRIES):
    """The record of this product. record["result"]: "kept" (master.png is the master, record["lock"] its line for the lock), "held" (record["why"])."""
    D = Path(work) / job["name"]
    D.mkdir(parents=True, exist_ok=True)
    with release.only_writer(D):      # from the look for a kept master to the last write
        return _make(D, job, draw, read, model, cache, tries)


def _make(D, job, draw, read, model, cache, tries):
    master, done = D / "master.png", D / "record.json"
    source = Path(job["photo"]).read_bytes()
    order = {"photo_sha256": sha(source), "recipe": RECIPE} | {k: job.get(k) for k in ("product", "box", "turn", "goods", "round")}
    if done.exists():
        old = json.loads(done.read_text("utf-8"))
        if old["result"] == "kept":
            if sha(master.read_bytes()) != old["lock"]["master_sha256"]:
                raise ValueError(f"{master} is not the kept master")
            return old
    first = once(D / "order.json", lambda: order)
    if first != order:
        raise ValueError(f"{D} holds the work of another photo, box or recipe; use a new folder")

    def end(result, **more):
        r = order | {"name": job["name"], "result": result} | more
        keep(done, r)
        return r

    whole = ImageOps.exif_transpose(Image.open(io.BytesIO(source))).convert("RGB")
    l, t, r, b = (round(s * n) for s, n in zip(job["box"], whole.size * 2))
    m = round(.08 * max(r - l, b - t))
    pack = whole.crop((max(0, l - m), max(0, t - m), min(whole.width, r + m), min(whole.height, b + m))).rotate(-90 * (job.get("turn") or 0), expand=True)
    w, h = (b - t, r - l) if (job.get("turn") or 0) % 2 else (r - l, b - t)
    form = "portrait" if w / h < .72 else "landscape" if w / h > 1.4 else "square"
    near, wide = png(smaller(pack)), png(smaller(whole))
    sharper = [ImageOps.exif_transpose(Image.open(p)).convert("RGB") for p in job.get("proof") or []]
    proof, aid = [png(smaller(p)) for p in sharper], near
    goods, places = job.get("goods"), "none named"
    if goods:
        text = GOODS.format(goods=goods)
    else:
        words = once(D / "words.json", lambda: read(WORDS.format(product=job["product"]), [near, wide, *proof], WORDS_FORM))
        if not words["quantity_clear"]:
            return end("held", why=f"no photo shows the quantity for certain: {words['quantity']}", words=words)
        if not words["lines"]:
            return end("held", why="no print of the front can be read", words=words)
        places = "; ".join(words["unreadable"]) or places
        aid = png(enlarged(pack, words["small"], sharper))
        text = PACK + "\n\nThe printed lines, exactly:\n" + "\n".join(words["lines"]) + "\nNothing else is printed there in readable size."
        if words["unreadable"]:
            text += "\nThese places cannot be read in the photo. Something as soft or as hidden as in the photo stands there, nothing readable, and the place is not left empty: " + places
    text += "\n" + FORM[form]
    st, log, f35 = studio.load_style(), [], lens(job["photo"])

    def finished(data, k=1.0):
        """(picture on the page, its record), or (None, faults)"""
        try:
            webp, note = studio.finish(data, st, model, cache, loose=bool(goods), width=k)
        except render.Held as e:
            return None, [str(e)]
        if note["fails"]:
            return None, note["fails"]
        return Image.fromarray(np.uint8(checks.on_page(webp, st["page_rgb"]))), note

    for n in range(1, tries + 1):
        raw = D / f"try-{n}.png"
        if not raw.exists():
            faults = log[-1]["faults"][:6] if log else []
            keep(raw, png(Image.open(io.BytesIO(draw(text + ("\n\nThe last try was refused, avoid: " + "; ".join(faults) if faults else ""), [near, aid], form))).convert("RGB")))
        data, k = raw.read_bytes(), 1.0
        seen, note = finished(data)
        stretch = None if goods or job.get("round") or seen is None else print_width(smaller(whole, 4300), seen, f35, job["box"])
        if stretch and abs(stretch - 1) >= .01:
            k = round(1 / stretch, 4)
            if not .8 <= k <= 1.25:
                log.append({"try": n, "faults": [f"the package was drawn {abs(stretch - 1):.0%} too {'wide' if stretch > 1 else 'narrow'}"]})
                continue
            seen, note = finished(data, k)
        if seen is None:
            log.append({"try": n, "faults": note})
            continue
        shot = png(seen)
        v = once(D / f"check-{n}.json", lambda: read(CHECK.format(product=job["product"]), [shot, near, wide, *proof], CHECK_FORM))
        faults = v["faults"]
        good = v["words_true"] and v["same_product"] and v["content_true"] and v["type_true"] and v["whole"] and v["upright"] and v["mark"] >= PASS
        if good and not goods:
            new = once(D / f"unseen-{n}.json", lambda: read(UNSEEN.format(product=job["product"], places=places), [shot, near, wide, *proof], UNSEEN_FORM))["invented"]
            good, faults = not new, ["print that no photo shows, leave it soft: " + q for q in new] + faults
        log.append({"try": n, "mark": v["mark"], "faults": faults})
        if good:
            keep(master, data)
            return end("kept", tries=log, width_measured=stretch is not None,
                       lock={"master": str(master), "master_sha256": sha(data), "size": 1.0, "loose": bool(goods), "width": k})
    return end("held", why=f"{tries} tries, none good enough", tries=log)
