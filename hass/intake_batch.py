"""A folder of shop photos -> products, each with a till verdict and a draft. Reads and reports only: no listing, no link, no till change.

    python3 -B hass/intake_batch.py --host host.json --inbox PHOTOS --work PRIVATE_DIR --page intake.html

Needs Pillow and zxing-cpp, and pillow-heif for iPhone photos (a venv of its own; the Hass services do not import this file). Every photo is turned upright and copied without
its metadata (place, phone) first; only that copy is scanned here and read by Hass's own label reader (hass/label_reader.py, the route in
host.json). Each reading is kept in ``reads/`` by picture, so a stopped run goes on where it was and a photo is never read twice.

Made for hundreds of photos without anybody watching: ``progress.json`` in the work folder says how far it is; a file that is still being
copied waits; after five failed readings in a row it stops asking. Exit 0: every photo was looked at. Exit 75: some still wait or a run
is busy. Try later. A complete or partial report has a matching digest in progress.json. Other visible files are listed without being read.

Rules, in this order:
  1. Photos belong together when they show the same barcode, or the same maker, name and size, all three read. Nothing else joins them: a
     photo with only a barcode, or only a front, is asked about with its neighbours in the folder, never joined by guess. When the barcode
     is on exactly one till item and one front in the folder says exactly that item, or fits that one better than any other, they are asked
     about together, as one row, in any order; that never links or drafts, because a barcode can be saved on the wrong till item. The same maker
     and name with a size that was not read, or the same words in another order (12 x 6 oz and 6 x 12 oz, milk chocolate and chocolate
     milk), may be one product or two: that is asked. One exception: two nearly identical
     pictures (a burst) with the same words and nothing that speaks against it are one product.
  2. A barcode with a right check digit on exactly one till item may link, and only if the label says the same: the maker is in both, the rest
     of the name is the same words and numbers in the same order, and both give the same size. Everything else is a question: a word or number
     more on one side, no readable maker, a size missing or unclear, the same barcode twice on the till, or photos that name different products.
     A separate pack count on any view must not conflict, and a multipack needs the same explicit count on the till, not just one unit's size.
  3. A name never links. It only lists till items to choose from.
  4. A shelf photo with several products is reported, never split and never joined to anything.
  5. A draft needs a readable maker, product, size and barcode, with no open question or possible website listing. Each view is
     identified by its bytes so a new photo with the same filename cannot become the picture of an earlier product. The picture is a
     complete view without a barcode; a barcode side alone is never drafted. Only a person can confirm which side is the front.
Verdicts: ``linked`` | ``ask`` | ``not on the till``. A product without a readable name is always ``ask``.
"""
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
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import quote_from_bytes
from zoneinfo import ZoneInfo

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PIL import Image, ImageOps

from hass import label_reader
from hass.clover.mapper import norm_name

PICTURES = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif")
MAX_BYTES, LONG_SIDE = 60_000_000, 2048
SETTLED, GIVE_UP = 60, 5   # seconds a file must be left alone before it is read; failed readings in a row before the run stops asking
NEARLY = 64   # of 256 bits: a second shot with the hand moved a little differs by 41 (51 at most), two different shop photos by 103 or more

SMALL = frozenset("a an and the of in with for by from oz fl lb lbs g kg ml l ct pack organic fresh local natural original large small medium".split())


def check_digit(code):
    """Is this a whole retail barcode (EAN-8, UPC-A, EAN-13, GTIN-14) with its own check digit right? Zeros alone are a placeholder."""
    if not re.fullmatch(r"\d{8}|\d{12,14}", str(code or "")) or not key(code):
        return False
    return sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(reversed(str(code)))) % 10 == 0


def key(code):
    """One number for UPC-A and the same code read as EAN-13: no leading zeros."""
    return str(code).strip().lstrip("0")


def tokens(text):
    """The words and numbers of a line in order, without accents, plural endings and "and"."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", norm_name(str(text or ""))) if not unicodedata.combining(c))   # Chèvre is Chevre on the till
    found = (w[:-1] if len(w) > 3 and w.endswith("s") else w for w in re.findall(r"[^\W\d_]+|\d+", plain.replace("'", "")))
    return [w for w in found if w not in ("and", "the")]


def words(*texts):
    return {w for t in texts for w in tokens(t) if w not in SMALL and len(w) > 1}


def identity(maker, name):
    """(is the maker in this name?, its other words and numbers in order). Sizes are taken out, they are compared on their own."""
    who, line = tokens(maker), tokens(SIZE.sub(" ", lower(name)))
    rest, found = [], False
    while line:
        if who and line[:len(who)] == who:
            found, line = True, line[len(who):]
        else:
            rest.append(line.pop(0))
    return found, rest


def same_name(label, name):
    """Is this the label's product: its maker, and exactly its other words in order? The maker may stand elsewhere in the name."""
    mine = identity(label.get("brand"), label.get("name"))[1]
    return bool(mine) and identity(label.get("brand"), name) == (True, mine)


def disagree(one, two):
    """Do two labels name different makers or products? A line that wasn't read says nothing."""
    a, b = tokens(one.get("brand")), tokens(two.get("brand"))
    maker = one.get("brand") or two.get("brand")
    return bool(a and b and a != b or one.get("name") and two.get("name") and identity(maker, one["name"])[1] != identity(maker, two["name"])[1])


def same_words(text):
    """The words of a label line without their order. Good for asking "is this the same?", never as proof: order can carry the meaning."""
    return " ".join(sorted(re.findall(r"\w+", norm_name(str(text or "")))))


def face(im):
    """The look of a picture in 256 bits: is each of 16 x 16 spots lighter than the one to its right?"""
    px = list(im.convert("L").resize((17, 16), Image.Resampling.BOX).getdata())
    return f"{sum((px[y * 17 + x] > px[y * 17 + x + 1]) << (y * 16 + x) for y in range(16) for x in range(16)):064x}"


def burst(a, b):
    """Two shots of one product: nearly the same picture, the same words, and no barcode or size that says otherwise."""
    if not a.get("face") or not b.get("face") or (int(a["face"], 16) ^ int(b["face"], 16)).bit_count() > NEARLY:
        return False
    la, lb = a["label"], b["label"]
    if not all(la.get(k) and same_words(la.get(k)) == same_words(lb.get(k)) for k in ("brand", "name")):
        return False
    sizes = {norm_name(str(x.get("size") or "")) for x in (la, lb)} - {""}
    return len(sizes) < 2 and not (a["codes"] and b["codes"] and not a["codes"] & b["codes"])


def group(seen):
    """[[photo names]] that show one product, in folder order. ``seen``: {photo: {"codes": set, "label": dict, "at": place in the folder}}."""
    names, parent = list(seen), {n: n for n in seen}

    def root(n):
        while parent[n] != n:
            n = parent[n]
        return n

    first = {}
    for n in names:
        s = seen[n]
        marks = [("code", c) for c in s["codes"]]
        lab = s["label"]
        brand, name, size = (norm_name(str(lab.get(k) or "")) for k in ("brand", "name", "size"))
        if brand and name and size:   # a front often repeats the maker before the name
            marks.append(("label", brand, name.removeprefix(brand + " "), size))
        for m in marks:
            if m in first:
                parent[root(n)] = root(first[m])
            else:
                first[m] = n
    runs = []      # shots taken one after the other. A photo between them that waits or can't be used ends the run: it may show something else
    for n in names:
        last = seen[runs[-1][-1]] if runs else None
        if last and seen[n]["at"] == last["at"] + 1 and burst(last, seen[n]):
            runs[-1].append(n)
        else:
            runs.append([n])
    for shots in runs:
        # All of a run or nothing. With two sizes or two barcodes in it, the shot that shows neither could belong to either product.
        roots = {root(n) for n in shots}
        joined = [n for n in names if root(n) in roots]
        sizes = {norm_name(str(seen[n]["label"].get("size") or "")) for n in joined} - {""}
        codes = set().union(*(seen[n]["codes"] for n in joined))
        if len(roots) > 1 and len(sizes) < 2 and len(codes) < 2:
            for r in roots - {root(shots[0])}:
                parent[r] = root(shots[0])
    out = {}
    for n in names:
        out.setdefault(root(n), []).append(n)
    return list(out.values())


UNIT = r"(fl\.?\s*oz|fluid ounces?|oz|ounces?|lbs?|pounds?|kg|g|grams?|ml|l|lit(?:er|re)s?)\b"
SIZE = re.compile(r"(\d+(?:\.\d+)?|\.\d+)\s*-?\s*" + UNIT)
# An explicit parenthesized pounds-and-ounces declaration is one weight, not two sizes.
PACKAGE_AMOUNT = re.compile(r"\(\s*(\d+)\s*lbs?\.?\s+([0-9]|1[0-5])\s*oz\.?\s*\)|" + SIZE.pattern)
# The whole number before a unit, with its fraction: [whole] number [/ under] unit. SIZE alone reads "0/3 g" as 3 g.
MEASURE = re.compile(r"(?<![0-9.,])(?:([0-9]+)[ -]+(?=[0-9]+\s*/))?([0-9]*[.,]?[0-9]+)(?:\s*/\s*([0-9]+))?\s*-?\s*(?:mg\b|" + UNIT + ")")
COUNT_WORDS = dict(zip("one two three four five six seven eight nine ten eleven twelve".split(), map(str, range(1, 13))))
COUNT_NUMBER = rf"(?:[0-9]+|(?:{'|'.join(COUNT_WORDS)})\b)"
COUNT_UNIT = r"(?:packs?|pk|ct|count|bars?|pieces?|units?|items?)"
COUNT_PHRASE = rf"(?:packs?\s+of\s+({COUNT_NUMBER})(?![.,/][0-9])|({COUNT_NUMBER})[\s-]*{COUNT_UNIT})"
PACK_COUNT = re.compile(rf"(?:{COUNT_PHRASE}|({COUNT_NUMBER}))\.?", re.I)
NAMED_COUNT = re.compile(rf"(?<![\w.,/+-])(?:{COUNT_PHRASE}\b|({COUNT_NUMBER})\s*[x×]\s*(?={SIZE.pattern}))", re.I)
UNITS = {"fl": ("fluid", False, 1), "ml": ("fluid", True, 1), "l": ("fluid", True, 1000), "li": ("fluid", True, 1000), "oz": ("oz", False, 1), "ou": ("oz", False, 1),
         "lb": ("dry", False, 16), "po": ("dry", False, 16), "kg": ("dry", True, 1000), "g": ("dry", True, 1), "gr": ("dry", True, 1)}
PLAIN = frozenset("net wt weight vol volume contents e jar bottle bag box can".split())   # what may stand beside a size and leave it clear


def best_fits(label, till):
    """The till items a front speaks for when none has exactly its words: the maker, a word of the product, no other size, and no item that fits better."""
    who, own = tokens(label.get("brand")), words(label.get("name")) - words(label.get("brand"))
    return [t for t in till if who and who[0] in tokens(t.name) and own & words(t.name)
            and same_size(label, t.name) is not False and not fits_better(label, t, till)]


def may_be_one(one, two):
    """Could two sides of one pack say this? The back often names the company (Linn's, Linn's Fruit Bin) and the kind (jam, preserves).
    A line that wasn't read says nothing. Good for asking, never as proof."""
    a, b = tokens(one.get("brand")), tokens(two.get("brand"))
    mine, theirs = (words(x.get("name")) - words(one.get("brand"), two.get("brand")) for x in (one, two))
    return (not a or not b or a[:len(b)] == b or b[:len(a)] == a) and (not mine or not theirs or bool(mine & theirs))


def pair_up(groups, seen, till):
    """(groups, {first photo: (verdict, reason, [till item])}): a front without a barcode and a barcode side without a whole label, put in one
    row when each of them alone points at the same single till item, and there is one of each. Only a question: the till may be wrong."""
    fronts, backs = {}, {}
    for members in groups:
        codes, labels = set().union(*(seen[n]["codes"] for n in members)), [seen[n]["label"] for n in members]
        whole = [lab for lab in labels if all(lab.get(k) for k in ("brand", "name", "size"))]
        if len(codes) == 1 and not whole:
            hits = [t for t in till if t.code and check_digit(t.code) and key(t.code) in codes]
            side = backs
        elif not codes and whole and not any(seen[n]["has_barcode"] for n in members):
            hits = [t for t in till if same_name(whole[0], t.name) and same_size(whole[0], t.name)] or best_fits(whole[0], till)
            side = fronts
        else:
            continue
        if len(hits) == 1 and not hits[0].hidden:
            side.setdefault(hits[0].id, []).append((members, labels, hits[0]))
    joined, asked = {}, {}
    for item in fronts.keys() & backs.keys():
        if len(fronts[item]) > 1 or len(backs[item]) > 1:
            continue
        (front, one, hit), (back, two, _) = fronts[item][0], backs[item][0]
        if not one_size(one + two) or not all(may_be_one(a, b) for a in one for b in two):
            continue
        both = [n for n in seen if n in front or n in back]
        joined.update({front[0]: both, back[0]: both})
        label = next(lab for lab in one if all(lab.get(k) for k in ("brand", "name", "size")))
        says = "" if same_name(label, hit.name) else f", which says {label['brand']} {label['name']},"
        asked[both[0]] = ("ask", f"the barcode photo ({', '.join(back)}) and the front ({', '.join(front)}){says} both point to {hit.name}; are they the same product?", [hit])
    out = []
    for members in groups:
        both = joined.get(members[0], members)
        if both not in out:
            out.append(both)
    return out, asked


def lower(text):
    return re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", str(text or "").lower())


def amounts(text):
    """[(kind, metric?, ounces or grams or millilitres)] of the sizes in a text; the kind is "oz" when it doesn't say whether fluid or by weight."""
    found = []
    for pounds, ounces, n, unit in PACKAGE_AMOUNT.findall(lower(text)):
        if pounds:
            found.append(("dry", False, float(pounds) * 16 + int(ounces)))
        else:
            kind, metric, scale = UNITS[unit[:2]]
            found.append((kind, metric, float(n) * scale))
    kinds = {kind for kind, _, _ in found} - {"oz"}
    if len(kinds) == 1:
        kind, = kinds
        return [(kind if k == "oz" else k, metric, n) for k, metric, n in found]
    return found


def impossible(text):
    """True when a text states a size no package has: none of a unit, or a fraction over zero."""
    return any(under and not int(under) or not int(whole or 0) and not float(number.replace(",", "."))
               for whole, number, under, *_ in (m.groups() for m in MEASURE.finditer(lower(text))))


def same_amount(a, b):
    """The same units have to give the same number. Ounces against grams or millilitres may differ by the rounding on a label. None: weight against volume."""
    if len({a[0], b[0]} - {"oz"}) > 1:
        return None
    if a[1] == b[1]:
        return abs(a[2] - b[2]) < 1e-6
    metric, ounces = (a, b) if a[1] else (b, a)
    return abs(ounces[2] * (29.5735 if metric[0] == "fluid" else 28.3495) - metric[2]) <= max(1, metric[2] * 0.005)


def compare_amounts(one, two):
    """Compare like with like. An explicit weight says nothing about an explicit volume or vice versa."""
    checks = {same_amount(a, b) for a in one for b in two} - {None}
    return all(checks) if checks else None


def stated(label):
    """The sizes a label gives in its size field and in its name. None: the size field holds something that is not one clear size."""
    if set(tokens(SIZE.sub(" ", lower(label.get("size"))))) - PLAIN:
        return None
    return amounts(label.get("size")) + amounts(label.get("name"))


def one_size(labels):
    """Can all sizes that the views of one product give be the same? A view without a size says nothing."""
    raw_clash = len(size_words(labels)) > 1
    given = [stated(lab) for lab in labels]
    if None in given and (any(given) or raw_clash):
        return False
    if raw_clash and any(lab.get("size") and not amounts(lab["size"]) for lab in labels):
        return False
    measured = [one for one in given if one]
    for i, one in enumerate(measured):
        if compare_amounts(one, one) is not True:
            return False
        for other in measured[:i]:
            # Across photos, a bare ounce does not establish a fluid measure.
            if any({a[0], b[0]} == {"oz", "fluid"} for a in one for b in other):
                return False
            if compare_amounts(one, other) is not True:
                return False
    return True


def same_size(label, name):
    """True or False when label and till name each give one clear size, else None: no size, a pack of several, or two sizes that don't belong together."""
    mine, theirs = stated(label), amounts(name)
    if not mine or not theirs or any(map(impossible, (label.get("size"), label.get("name"), name))):
        return None
    if any(compare_amounts(side, side) is False for side in (mine, theirs)):
        return None
    return compare_amounts(mine, theirs)


def count_number(match):
    """The one count captured by the matched form, or empty if it said zero."""
    text = next(value for value in match.groups() if value is not None).lower()
    return COUNT_WORDS.get(text, text.lstrip("0"))


def named_counts(text):
    """Count marks such as '6 pack' or '6 x 6 oz', never a bare number or a weight."""
    return {count_number(m) for m in NAMED_COUNT.finditer(text or "")} - {""}


def pack_question(labels, till_name):
    """Check the reader's separate count against all views and an otherwise matching till name."""
    counts = set()
    for lab in labels:
        raw = lab.get("count")
        if raw is None or isinstance(raw, str) and not raw.strip():
            continue
        match = PACK_COUNT.fullmatch(raw.strip()) if isinstance(raw, str) else None
        if not match or not (count := count_number(match)):
            return "the pack count is not clear; check how many are sold together"
        counts.add(count)
    if not counts:
        return None  # leave the existing inline-size checks alone when no separate count was read
    for lab in labels:
        counts.update(named_counts(lab.get("name")) | named_counts(lab.get("size")))
    if len(counts) > 1:
        return f"the label readings disagree on how many come in the package ({' / '.join(sorted(counts))}); check the pack count"
    count, = counts
    if count != "1" and named_counts(till_name) != counts:
        return f"the label says {count} to a pack; check how many are sold together on the till"
    return None


def fits_better(label, hit, till):
    """The till items the label speaks for more than for ``hit``: they share all of its words and more, or the same and have fewer words of their own."""
    mine = words(label.get("brand"), label.get("name"))

    def of(t):
        theirs = words(t.name)
        return mine & theirs, {w for w in theirs - mine if not w.isdigit()}
    same, extra = of(hit)
    out = []
    for t in till:
        both, more = of(t)
        if t.id != hit.id and (both > same or both == same and more < extra):
            out.append((-len(both), len(more), t.name, t))
    return [row[3] for row in sorted(out, key=lambda row: row[:3])]


def candidates(label, till, limit=5):
    """Till items that share words with the label, best first. Two shared words, or every word of a short till name. When some share the
    brand, only those stay; when some of them share more than the brand, only those."""
    brand, mine = words(label.get("brand")), words(label.get("brand"), label.get("name"))
    rows = []
    for t in till:
        theirs = words(t.name)
        both = len(mine & theirs)
        if theirs and (both >= 2 or both == len(theirs)):
            rows.append((-both / len(theirs), -both, t.name, t))
    for closer in (lambda w: w & brand, lambda w: w & mine - brand):
        rows = [r for r in rows if closer(words(r[2]))] or rows
    return [r[3] for r in sorted(rows, key=lambda r: r[:3])[:limit]]


def alike(label, site):
    """Website products whose name says the same with more or fewer words: every word of one is in the other, two at least."""
    mine = words(label.get("brand"), label.get("name"))
    out = []
    for p in site:
        theirs = words(p.get("displayBrand") or p.get("brand"), p["name"])
        if len(mine & theirs) >= 2 and (mine <= theirs or theirs <= mine):
            out.append({"id": p["id"], "name": p["name"]})
    return out


def verdict(codes, label, till, links):
    """(verdict, reason, [till items])."""
    if len(codes) > 1:
        return "ask", "these photos show more than one barcode", []
    if not label.get("name"):
        on = [t for t in till if codes and t.code and check_digit(t.code) and key(t.code) == key(next(iter(codes)))]
        known = f". The till has this barcode on {on[0].name}" if len(on) == 1 and not on[0].hidden else ""
        return "ask", "the product name is not readable; a clear photo of the front is needed" + known, []
    if codes:
        code = next(iter(codes))
        hits = [t for t in till if t.code and check_digit(t.code) and key(t.code) == key(code)]
        if len(hits) > 1:
            return "ask", "the till has this barcode on more than one item", hits
        if hits:
            if hits[0].hidden:
                return "ask", "the till item with this barcode is hidden", hits
            if not tokens(label.get("brand")):
                return "ask", f"same barcode, but the maker is not readable on the label: {label['name']} / {hits[0].name}", [*hits, *fits_better(label, hits[0], till)[:4]]
            if not same_name(label, hits[0].name):
                return ("ask", f"the label and the till name do not agree: {label['brand']} {label['name']} / {hits[0].name}",
                        [*hits, *fits_better(label, hits[0], till)[:4]])
            if not (same := same_size(label, hits[0].name)):
                why = "same barcode and name, but the size can't be compared" if same is None else "the barcode is on this till item, but the sizes differ"
                return "ask", f"{why}: {label.get('size') or 'none read'} / {hits[0].name}", hits
            return "linked", "same barcode", hits
    near = candidates(label, [t for t in till if not t.hidden])
    if near:
        return "ask", "the barcode is not on the till, but these names are close" if codes else "no readable barcode; these till names are close", near
    return ("not on the till", "no till item has this barcode or a close name", []) if codes else ("ask", "no readable barcode and no close till name; a photo of the barcode side is needed", [])


def picture_views(members, seen):
    """The group already agrees on maker, name and size. Require all three in the picture itself, and no barcode: a barcode panel can
    identify a product, but it is not its front. Break ties by content, not arrival."""
    return sorted((n for n in members if all(seen[n]["label"].get(k) for k in ("brand", "name", "size")) and not seen[n]["has_barcode"]),
                  key=lambda n: seen[n]["sha"])


def size_words(labels):
    return {re.sub(r"(?<=\d) *(?=[a-z×])|(?<=[x×]) *(?=\d)", " ", norm_name(str(lab.get("size") or ""))) for lab in labels} - {""}


def website_match(label, till_id, listed, by_name, links):
    """A verified direct link can settle namesakes. A name cannot settle conflicting links."""
    direct = listed.get(till_id, ())
    if len(direct) > 1:
        return None, "several website listings link to this till item. Check which listing belongs to this pack"
    if direct:
        return direct[0], None
    names = by_name.get((norm_name(label.get("brand") or ""), norm_name(label.get("name") or "")), ())
    if len(names) > 1:
        return None, "several website listings have this name. Check which one matches this pack"
    if names and names[0] in links:
        return None, "the website listing with this name has a till link we could not confirm for this pack"
    return (names[0] if names else None), None


def run(looks, till, site, links, makers=()):
    """One row per product, plus photos that could not be used. ``looks``: one dict per photo in folder order, from ``look`` below.
    ``till`` items need id, name, code, hidden; ``site`` is the product list; ``makers`` the maker names on the site."""
    seen, unusable, same = {}, [], {}
    for at, one in enumerate(looks):
        name = one["photo"]
        if one.get("why"):
            unusable.append({"photo": name, "why": one["why"]})
        elif one["sha"] in same:
            unusable.append({"photo": name, "why": f"the same picture as {same[one['sha']]}"})
        elif one["label"].get("several"):
            unusable.append({"photo": name, "why": "several products in one photo; take one photo per product, front first, then the barcode side"})
        else:
            found = {key(c): c for c in [*one["codes"], one["label"].get("barcode")] if check_digit(c)}
            seen[name] = {"codes": set(found), "label": one["label"], "face": one.get("face"), "at": at, "sha": one["sha"],
                          "has_barcode": bool(one["codes"] or one["label"].get("barcode")), "earlier_label": one.get("earlier_label")}
        same.setdefault(one.get("sha"), name)
    brands = {norm_name(s["label"].get("brand") or "") for s in seen.values()} - {""}
    for s in seen.values():   # the back of a jar often shows the brand alone: that is not the product's name
        if not s["label"].get("brand") and norm_name(s["label"].get("name") or "") in brands:
            s["label"] = {**s["label"], "brand": s["label"]["name"], "name": None}
    listed, by_name = {}, {}
    for pid, link in links.items():
        if isinstance(link, dict) and isinstance(link.get("cloverId"), str) and link["cloverId"]:
            listed.setdefault(link["cloverId"], []).append(pid)
    for p in site:
        by_name.setdefault((norm_name(p.get("displayBrand") or p.get("brand") or ""), norm_name(p["name"])), []).append(p["id"])
    known = {norm_name(m): m for m in makers}
    order, rows = list(seen), []
    groups, asked = pair_up(group(seen), seen, till)
    named = {}   # words of (maker, name) -> {first photo: words of the sizes read} of every product with those words in this folder
    for members in groups:
        for lab in (seen[n]["label"] for n in members):
            if lab.get("brand") and lab.get("name"):
                named.setdefault((same_words(lab["brand"]), same_words(lab["name"])), {}).setdefault(members[0], set()).add(same_words(lab.get("size")))
    for members in groups:
        front = max(members, key=lambda n: (bool(seen[n]["label"].get("name")) + bool(seen[n]["label"].get("brand")),
                                            bool(seen[n]["label"].get("size")), len(seen[n]["label"])))
        label = seen[front]["label"]
        got = set().union(*(seen[n]["codes"] for n in members))
        labels = [seen[n]["label"] for n in members]
        sizes = size_words(labels)
        apart = None if members[0] in asked else next(((a, b) for i, a in enumerate(members) for b in members[:i] if disagree(seen[a]["label"], seen[b]["label"])), None)
        clash = not one_size(labels)
        earlier = [seen[n]["earlier_label"] or lab for n, lab in zip(members, labels)]
        # Discarded text can keep an old conflict on hold, but can never support a match or appear in the report.
        earlier_clash = earlier != labels and (not one_size(earlier)
                                               or any(disagree(a, b) for i, a in enumerate(earlier) for b in earlier[:i]))
        if clash or apart or earlier_clash:
            if clash:
                sizes |= {m.group() for lab in labels for m in SIZE.finditer(lower(lab.get("name")))}
                why = "these photos show conflicting package sizes: " + " / ".join(sorted(sizes)) + "; check which size is correct"
            elif apart:
                why = "these photos name different products: " + " / ".join(" ".join(filter(None, (seen[n]["label"].get("brand"), seen[n]["label"].get("name")))) for n in apart[::-1])
            else:
                why = "the saved label readings may disagree; check the labels before matching this pack"
            rows.append({"photos": members, "name": label.get("name"), "brand": label.get("brand"), "size": None, "barcode": sorted(got),
                         "verdict": "ask", "why": why,
                         "till": [], "on_site": None, "maybe_on_site": [], "draft": None, "neighbours": []})
            continue
        say, why, items = asked.get(members[0]) or verdict(got, label, till, links)
        others = named.get((same_words(label.get("brand")), same_words(label.get("name"))), {})
        own = others.get(members[0], set())
        twins = [first for first, sizes in others.items() if first != members[0] and ("" in sizes | own or sizes & own)]   # not joined, so not proven the same
        if twins and say != "linked":
            say, why = "ask", "another photo has the same words in another order, or a size is not readable: one product, or two?"
        till_name = items[0].name if say == "linked" else None
        pack_why = pack_question(labels, till_name) or (pack_question(earlier, till_name) if earlier != labels else None)
        if pack_why:
            say, why = "ask", f"{why}; {pack_why}" if say == "ask" else pack_why
        if any(impossible(lab.get("size")) for lab in labels + earlier):
            zero = "a package size reads as zero or has a zero under the line; check the size on the pack"
            say, why = "ask", f"{why}; {zero}" if say == "ask" else zero
        brand = label.get("brand")
        title = label_reader.identity_text("name", label.get("name"), title=True)
        already, question = (website_match(label, items[0].id if say == "linked" else None, listed, by_name, links)
                             if brand and title else (None, None))
        if question:
            say, why = "ask", f"{why}. {question.capitalize()}" if say == "ask" else question
        i = order.index(members[0])
        maybe = [] if already else alike(label, site)
        draft = None
        if say != "ask" and not title:
            say, why = "ask", "the product name is not readable; a clear photo of the front is needed"
        elif say != "ask" and not (brand and label.get("size")):
            why += "; no draft until the maker and package size are readable"
        elif say != "ask" and len(got) == 1 and not already and not maybe and not (views := picture_views(members, seen)):
            why += "; no draft until a photo shows the front without the barcode"
        elif say != "ask" and len(got) == 1 and not already and not maybe:
            said = title.split()
            if norm_name(" ".join(said[:len(brand.split())])) == norm_name(brand):   # the website shows the maker by itself
                title = " ".join(said[len(brand.split()):]) or title
            draft = {"name": title, "maker": known.get(norm_name(brand or ""), brand),
                     "maker_known": norm_name(brand or "") in known, "size": label.get("size"), "category": label.get("category"),
                     "photo": views[0], "picture_photos": views, "check_front": False,   # the renderer still asks for it
                     "photo_sha256": {n: seen[n]["sha"] for n in members},
                     "check": label.get("printed_claims", [])}
        rows.append({"photos": members, "name": label.get("name"), "brand": brand, "size": label.get("size"), "barcode": sorted(got),
                     "verdict": say, "why": why, "till": [{"id": t.id, "name": t.name} for t in items], "on_site": already, "maybe_on_site": maybe, "draft": draft,
                     "neighbours": twins or ([order[j] for j in (i - 1, i + len(members)) if 0 <= j < len(order) and order[j] not in members] if say == "ask" and not items else [])})
    return {"products": rows, "unusable": unusable}


class OneProductReader(label_reader.LabelReader):
    """Hass's label reader with one more question: is this one product or a shelf?"""
    PROMPT = ("Respond with one raw JSON object. Start with { and end with }. Omit all Markdown, code fences and backticks. "
              "Also return several: true when the photo shows two or more DIFFERENT products (a shelf, a display, a group), false when it "
              "shows one product or more packs of the same one. ") + label_reader.PROMPT

    @staticmethod
    def keep(result, categories, *, saved=False):
        several = result.get("several")
        return {**label_reader.keep(result, categories, saved=saved), **({"several": True} if several is True or (saved and several) else {})}


def open_heic():
    """Let Pillow open iPhone photos. Without the add-on such a photo is reported with what to do, like any file that does not open."""
    try:
        import pillow_heif
    except ImportError:
        return False
    pillow_heif.register_heif_opener()
    return True


def upright(path):
    """The picture turned the right way, as pixels only: whatever else the file said (place, time, phone) stays behind."""
    with Image.open(path) as im:
        return ImageOps.exif_transpose(im).convert("RGB")


def jpeg(im, side, quality):
    out = io.BytesIO()
    small = ImageOps.contain(im, (side, side)) if max(im.size) > side else im
    Image.frombytes("RGB", small.size, small.tobytes()).save(out, "JPEG", quality=quality)
    return out.getvalue()


def scan(im):
    """The barcodes a scanner finds at full size and at two smaller ones."""
    import zxingcpp
    grey, out = im.convert("L"), set()
    for side in (0, 1600, 1000):
        picture = ImageOps.contain(grey, (side, side)) if side else grey
        out |= {r.text for r in zxingcpp.read_barcodes(picture, try_rotate=True, try_downscale=True)}
    return sorted(out)


class SavedReads(dict):
    """A damaged older index leaves it unknown which photos have already been read."""
    old_unreadable = False


def kept_reads(work):
    """{sha: reading}. An earlier version kept all of them in one reads.json: what is in there is taken over once and never asked again."""
    kept = Path(work) / "reads"
    kept.mkdir(mode=0o700, exist_ok=True)
    reads = SavedReads()
    try:
        old = json.loads((Path(work) / "reads.json").read_text("utf-8"))
        if not isinstance(old, dict):
            raise ValueError("expected stored readings")
    except FileNotFoundError:
        old = {}
    except (OSError, ValueError):
        reads.old_unreadable = True
        old = {}
    for sha, one in old.items():
        if not (kept / f"{sha}.json").exists():
            write(kept / f"{sha}.json", json.dumps(one))
    for p in kept.glob("*.json"):
        try:
            reads[p.stem] = json.loads(p.read_text("utf-8"))
        except (OSError, ValueError):
            reads[p.stem] = None  # keep the file for inspection, don't ask the reader again without warning
    return reads


def look(path, name, reads, reader, categories, scanner=scan):
    """One photo -> {"photo", "sha", "codes", "label"} or {"photo", "why"}, with "waits" when the next run has to look again. A failed reading
    is not kept. Without a ``reader`` only kept readings count."""
    try:
        with path.open("rb") as photo:
            info = os.fstat(photo.fileno())
            if info.st_size > MAX_BYTES:
                return {"photo": name, "why": "the file is too large"}
            if 0 <= time.time() - info.st_ctime < SETTLED:      # a copy can keep the photo's old modification time
                return {"photo": name, "why": "still being copied; the next run reads it", "waits": "copy"}
            data = photo.read(MAX_BYTES + 1)
            if info.st_ctime_ns != os.fstat(photo.fileno()).st_ctime_ns or len(data) != info.st_size:
                return {"photo": name, "why": "still being copied; the next run reads it", "waits": "copy"}
    except OSError:
        return {"photo": name, "why": "the file is gone or cannot be read; copy it again"}
    sha = hashlib.sha256(data).hexdigest()
    cached = sha in reads
    if not cached:
        if isinstance(reads, SavedReads) and reads.old_unreadable:
            return {"photo": name, "why": "the earlier readings cannot be opened; restore that file before asking for this photo again"}
        if reader is None:
            return {"photo": name, "why": "not read yet; the reader was not answering, the next run goes on", "waits": "reader"}
        try:
            im = upright(io.BytesIO(data))
        except (OSError, ValueError, Image.DecompressionBombError):
            return {"photo": name, "why": "the file does not open; export it from Photos as JPEG"}
        label = reader.read(jpeg(im, LONG_SIDE, 90), categories)
        if reader.last_error:
            return {"photo": name, "why": f"not read yet ({reader.last_error}); the next run asks again", "waits": "reader"}
        reads[sha] = {"codes": scanner(im), "label": label, "face": face(im), "thumb": base64.b64encode(jpeg(im, 320, 70)).decode("ascii")}
    saved = reads[sha]
    if (not isinstance(saved, dict) or not isinstance(saved.get("label"), dict) or not isinstance(saved.get("codes"), list)
            or not all(isinstance(c, str) for c in saved["codes"])
            or any(not isinstance(saved["label"].get(k), (str, type(None))) for k in ("name", "brand", "size", "barcode"))
            or not isinstance(saved["label"].get("printed_claims", []), list)
            or not all(isinstance(claim, str) for claim in saved["label"].get("printed_claims", []))
            or (saved.get("face") and (not isinstance(saved["face"], str) or not re.fullmatch("[a-f0-9]{64}", saved["face"])))):
        return {"photo": name, "why": "the saved reading is damaged; check this photo's record before trying again"}
    # Recheck old reads in memory; keep the receipt byte-for-byte and never call the reader again for it.
    original = saved["label"]
    label = OneProductReader.keep(original, categories, saved=True) if cached else original
    fields = ("name", "brand", "size", "count")
    earlier = {k: original.get(k) for k in fields} if any(label.get(k) != original.get(k) for k in fields) else None
    return {**saved, "label": label, "earlier_label": earlier, "photo": name, "sha": sha}


def look_all(photos, reads, reader, categories, keep, tell, scanner=scan):
    """Every photo once. ``keep(sha)`` saves a new reading at once; ``tell(done, waiting)`` reports after each photo."""
    looks, failed = [], 0
    for path, name in photos:
        before = len(reads)
        one = look(path, name, reads, reader if failed < GIVE_UP else None, categories, scanner)
        if len(reads) > before:
            keep(one["sha"])
        failed = failed + 1 if one.get("waits") == "reader" else 0 if len(reads) > before else failed
        looks.append(one)
        tell(len(looks), sum("waits" in x for x in looks))
    return looks


def photos_in(inbox, *, skipped=None):
    """Natural photo order (IMG_2 before IMG_10). List other visible files separately, without opening them."""
    inbox = Path(inbox)
    if inbox.is_symlink() or not inbox.is_dir():
        raise SystemExit("the photo folder is missing or not a directory")

    def fail(error):
        raise error  # An unreadable folder is not a successful empty batch.

    found = []
    for folder, dirs, files in os.walk(inbox, onerror=fail):
        dirs[:] = [d for d in dirs if not d.startswith(".") and not (Path(folder) / d).is_symlink()]
        for name in files:
            p = Path(folder) / name
            if name.startswith(".") or p.is_symlink() or not p.is_file():
                continue
            relative = str(p.relative_to(inbox))
            try:
                relative.encode("utf-8")
            except UnicodeEncodeError:
                # Never hand a changed path to the renderer. The ./ prefix separates a display-only, escaped
                # name from a real relative name such as IMG_%E9.jpg. A parent directory can need renaming too.
                if skipped is not None:
                    display = "./" + quote_from_bytes(os.fsencode(relative))
                    skipped.append({"photo": display, "why": "the file or folder name is not UTF-8; rename it and try again (bytes shown as %XX)"})
                continue
            if p.suffix.lower() in PICTURES:
                found.append(p)
            elif skipped is not None:
                skipped.append({"photo": relative, "why": "unsupported file type; export photos as JPEG, PNG, WebP or HEIC/HEIF"})
    if skipped is not None:
        skipped.sort(key=lambda row: row["photo"])
    return [(p, str(p.relative_to(inbox))) for p in sorted(found, key=lambda p: [int(t) if t.isdecimal() else t.lower() for t in re.split(r"(\d+)", str(p))])]


CSS = ("body{font:16px/1.45 system-ui;margin:1rem auto;max-width:60rem;padding:0 1rem;background:#f7f2e7;color:#222}article{background:#fff;border-radius:8px;"
       "padding:.7rem 1rem;margin:.7rem 0;overflow:hidden}img{height:110px;margin:.3rem .5rem .3rem 0;border-radius:4px}h3{margin:.2rem 0}small{color:#555}")
TITLES = (("ask", "Questions"), ("linked", "Found on the till by barcode"), ("not on the till", "Not on the till yet"))


def page(out, looks, now):
    esc = html.escape
    thumbs = {o["photo"]: o.get("thumb") for o in looks}

    def card(r):
        shown = " ".join(x for x in (r["brand"], r["name"], r["size"]) if x) or "Name not readable"
        notes = [r["why"][:1].upper() + r["why"][1:] + "."]
        if r["till"]: notes.append("Till: " + "; ".join(t["name"] for t in r["till"]) + ".")
        if r["on_site"]: notes.append(f"Already on the website ({r['on_site']}).")
        if r["maybe_on_site"]: notes.append("Is it one of these on the website? " + "; ".join(p["name"] for p in r["maybe_on_site"]) + ".")
        if r["neighbours"]: notes.append("Look at: " + ", ".join(r["neighbours"]) + ".")
        if r["draft"]:
            d = r["draft"]
            notes.append(f"Draft: {d['name']}" + (f", {d['size']}" if d["size"] else "") + (f". Maker {d['maker']}" + ("" if d["maker_known"] else " (new)") if d["maker"] else ". Maker not readable") + ".")
            if d["check"]: notes.append("Words to check before use: " + "; ".join(d["check"]) + ".")
        return (f"<article><h3>{esc(shown)}</h3>" + "".join(f'<img alt="{esc(p)}" src="data:image/jpeg;base64,{thumbs[p]}">' for p in r["photos"] if thumbs.get(p))
                + "".join(f"<p>{esc(n)}</p>" for n in notes) + f"<small>{esc(', '.join(r['photos']))}</small></article>")

    parts = []
    for say, title in TITLES:
        rows = [r for r in out["products"] if r["verdict"] == say]
        parts.append(f"<h2>{title}: {len(rows)}</h2>" + "".join(map(card, rows)))
    parts.append(f"<h2>Files not used: {len(out['unusable'])}</h2><ul>" + "".join(f"<li>{esc(u['photo'])}: {esc(u['why'])}</li>" for u in out["unusable"]) + "</ul>")
    return ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
            f"<title>Avocado Shack photo intake</title><style>{CSS}</style><h1>Photo intake</h1><p>Made {now:%B %-d, %Y, %-I:%M %p}. Nothing here is on the website or the till.</p>"
            + "".join(parts) + "</html>\n")


@contextmanager
def only_run(work, page):
    """One run at a time for this work folder and for this page: two would each keep half of the readings."""
    held = []
    try:
        for path in (Path(work) / "run.lock", Path(page).with_name(f".{Path(page).name}.lock")):
            held.append(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600))
            try:
                fcntl.flock(held[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("another intake run is using this folder or page; wait for it", file=sys.stderr)
                raise SystemExit(75) from None
        yield
    finally:
        for fd in held:
            os.close(fd)


def write(path, text):
    """Whole file or nothing, readable by this user only, wherever it is."""
    fd, tmp = tempfile.mkstemp(dir=Path(path).parent, prefix=".intake-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("--host", "--inbox", "--work", "--page"):
        ap.add_argument(name, required=True)
    args = ap.parse_args(argv)
    work = Path(args.work)
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    with only_run(work, args.page):
        photos, skipped = [], []

        def tell(done, waiting, state="reading", **result):
            write(work / "progress.json", json.dumps({"photos": len(photos), "other_files": len(skipped), "done": done - waiting, "waiting": waiting, "state": state,
                                                      "at": datetime.now(ZoneInfo("America/Los_Angeles")).isoformat(timespec="seconds"), **result}))
        # The picture step also runs after errors. Withdraw the previous completion before any source can fail.
        tell(0, 0)
        write(args.page, '<!doctype html><meta charset="utf-8"><meta name="robots" content="noindex"><h1>Photo intake</h1>'
              '<p>The current intake is incomplete. Wait for it to finish. If it stopped, check the photo folder and till snapshot before trying again.</p>')
        photos = photos_in(args.inbox, skipped=skipped)
        tell(0, 0)
        from hass import editor, host
        from hass.clover import cache, cli, reports
        from hass.content_model import CATEGORIES
        open_heic()
        clover, state = cli._setup(args.host)
        snapshot, _ = cache.read(state, cache.identity_of(clover))
        if snapshot is None:
            raise SystemExit("no till cache")
        content, links = reports.read_inputs(state, editor._load(str(state))[2])
        reads = kept_reads(work)
        reader = host.labels_of(host.load_host(args.host)["interpreter"], OneProductReader)
        looks = look_all(photos, reads, reader, CATEGORIES, lambda sha: write(work / "reads" / f"{sha}.json", json.dumps(reads[sha])), tell)
        out = run(looks, snapshot.items, [p for p in content["products"] if p.get("status") == "active"], links,
                  [m["name"] for m in content.get("makers", {}).values() if isinstance(m, dict) and m.get("name")])
        out["unusable"].extend(skipped)
        report = json.dumps(out, indent=1, ensure_ascii=False)
        write(work / "report.json", report)
        write(args.page, page(out, looks, datetime.now(ZoneInfo("America/Los_Angeles"))))
        waiting = sum("waits" in x for x in looks)
        tell(len(looks), waiting, "waiting" if waiting else "finished", report_sha256=hashlib.sha256(report.encode()).hexdigest())
    print(json.dumps({"photos": len(looks), "other files": len(skipped), "waiting": waiting, "not used": len(out["unusable"]) - waiting - len(skipped),
                      **{say: sum(r["verdict"] == say for r in out["products"]) for say, _ in TITLES}}))
    return 75 if waiting else 0


if __name__ == "__main__":
    sys.exit(main())
