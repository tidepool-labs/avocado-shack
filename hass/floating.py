"""AGE-7674: a product photo that floats on the page. Deterministic; Pillow only; no model.

``render(data)`` takes a product picture on a plain seamless background (a catalog master or a photo_polish edit) and
returns a square transparent WebP: the product, its own soft contact shadow, and nothing else, so no photo box can show.

How it stays faithful. The background is known (a smooth field fitted to the empty part of the picture), so the picture
is first flat-fielded: every pixel is multiplied by page colour / background, which gives every product the same light
and turns the empty part into exactly the page colour. Then each pixel is split into colour and opacity so that laying
it over the page gives the flat-fielded pixel back. A wrong product outline can therefore not change a letter of a
label: it only moves opacity between two layers whose sum is fixed. ``report["max_error"]`` measures that sum.

``page_contrast`` is the release check: how far the outer frame of the finished picture, laid over the page colour, is
from the page colour. It must be 0.
"""
from __future__ import annotations

import io
import math
import re
from pathlib import Path

from hass import newitem_render
from hass.content_model import REPO_ROOT

STYLE = REPO_ROOT / "storefront-mockup" / "style.css"
SIZE = 1080          # a phone shows the picture up to 360 px wide at three device pixels each
FILL = 0.88          # longest side of the product, as a share of the square
FOOT = 0.945         # lowest edge of the product, so neighbours in the grid stand on one line
MAX_ENLARGE = 1.25
QUALITY = 78
GRID = 64            # the background field is fitted on a GRID x GRID copy
NOISE = 4.0          # levels: a background pixel this close to the page is page
HAZE = 8.0           # levels over which a shadow comes in, so the wide faint part of a cast shadow is no grey patch
TINT = 0.14          # difference between the colour channels (share of the page) above which a pixel is not shadow
SOFT = 2.0           # px: a shadow has no grain
GRAIN = 4.0          # opacity levels a shadow pixel may differ from its neighbours and still count as grain
BORDER = 0.14        # share of the source over which a shadow fades out before the photo's own edge
GAIN = (0.80, 1.25)  # flat-field limits; outside them the picture was not on a pale seamless background
FRAME = 0.03         # outer share of the finished picture that must be bare page

_HALF = [255 if v > 127 else 0 for v in range(256)]  # lookup tables for Image.point
_ANY = [255 if v > 2 else 0 for v in range(256)]


class Refused(ValueError):
    """The picture is not a product on a plain pale background; ``args[0]`` is a short code."""


def page_colour(css=None):
    """The page colour behind the catalog: the last ``--cream`` token in the stylesheet (the shop page's own)."""
    text = Path(css or STYLE).read_text("utf-8")
    found = re.findall(r"--gallery-paper:\s*#([0-9a-fA-F]{6})", text) or re.findall(r"--cream:\s*#([0-9a-fA-F]{6})", text)
    if not found:
        raise Refused("palette")
    return tuple(int(found[-1][i:i + 2], 16) for i in (0, 2, 4))


def _solve(rows, values, weights):
    """Weighted least squares by the normal equations (six unknowns, no numpy in the Hass interpreter)."""
    n = len(rows[0])
    m = [[sum(w * r[i] * r[j] for r, w in zip(rows, weights)) + (1e-9 if i == j else 0) for j in range(n)]
         + [sum(w * r[i] * v for r, v, w in zip(rows, values, weights))] for i in range(n)]
    for i in range(n):
        p = max(range(i, n), key=lambda k: abs(m[k][i]))
        m[i], m[p] = m[p], m[i]
        for k in range(n):
            if k != i:
                f = m[k][i] / m[i][i]
                m[k] = [a - f * b for a, b in zip(m[k], m[i])]
    return [m[i][n] / m[i][i] for i in range(n)]


def _field(im, product):
    """[three F images]: the bare background under and around the product, fitted to cells that are clearly empty."""
    from PIL import Image, ImageFilter
    small = im.resize((GRID, GRID), Image.Resampling.BOX)
    near = product.resize((GRID, GRID), Image.Resampling.BOX).point(_ANY)
    free = [v == 0 for v in near.filter(ImageFilter.MaxFilter(5)).get_flattened_data()]
    px = list(small.get_flattened_data())
    cells = [i for i, ok in enumerate(free) if ok]
    if len(cells) < GRID * GRID // 12:
        raise Refused("crowded")
    at = lambda i: ((i % GRID) / (GRID - 1) - .5, (i // GRID) / (GRID - 1) - .5)  # noqa: E731
    term = lambda x, y: (1.0, x, y, x * y, x * x, y * y)  # noqa: E731
    rows = [term(*at(i)) for i in cells]
    out = []
    for c in range(3):
        values = [px[i][c] for i in cells]
        bare = sorted(values)[len(values) * 7 // 10]  # shadow and any product the outline missed are darker than bare paper
        weights = [1.0 if abs(v - bare) < 12 else .01 for v in values]
        for _ in range(8):  # a cast shadow is darker than the field: give it almost no say
            k = _solve(rows, values, weights)
            left = [v - sum(a * b for a, b in zip(r, k)) for r, v in zip(rows, values)]
            weights = [.02 if d < -2.5 else 1 / (1 + abs(d)) for d in left]
        smooth = [max(1.0, sum(a * b for a, b in zip(term(*at(i)), k))) for i in range(GRID * GRID)]
        f = Image.new("F", (GRID, GRID))
        f.putdata(smooth)
        out.append(f.resize(im.size, Image.Resampling.BICUBIC))
    return out


def _border(size):
    """L image: 255 inside, falling to 0 at the source's own edge, so a shadow never ends in a straight line."""
    from PIL import Image, ImageChops
    w, h = size
    ease = lambda t: t * t * (3 - 2 * t)  # noqa: E731 - no visible start or end
    ramp = lambda n: [round(255 * ease(min(1.0, min(i, n - 1 - i) / (n * BORDER)))) for i in range(n)]  # noqa: E731
    across, down = Image.new("L", (w, 1)), Image.new("L", (1, h))
    across.putdata(ramp(w))
    down.putdata(ramp(h))
    return ImageChops.multiply(across.resize((w, h)), down.resize((w, h)))


def _math(expression, **images):
    from PIL import ImageMath
    return ImageMath.lambda_eval(expression, **images)


def _own(bands, page):
    """L mask of pixels with their own colour. A shadow dims red, green and blue alike; anything else is product, even
    where the outline missed it (a whole orange beside a jar, a sprig of herbs)."""
    from PIL import ImageFilter
    share = [_math(lambda a, c=float(page[c]): a["f"] / c, f=f) for c, f in enumerate(bands)]
    tint = _math(lambda a: a["max"](a["max"](a["r"], a["g"]), a["b"]) - a["min"](a["min"](a["r"], a["g"]), a["b"]),
                 r=share[0], g=share[1], b=share[2])
    own = _math(lambda a: a["convert"](a["min"](a["max"]((a["t"] - TINT) * 255.0 / TINT, 0.0), 255.0), "L"), t=tint)
    return own.filter(ImageFilter.MedianFilter(7)).filter(ImageFilter.GaussianBlur(1.0))


def product_mask(im):
    """The house cut-out of a picture on a plain background, or Refused."""
    mask, _report = newitem_render.isolate(im)
    if mask is None:
        raise Refused("busy")
    return mask


def split(im, page, mask=None):
    """(RGBA at the source size, product mask, report). RGBA over ``page`` equals the flat-fielded picture."""
    from PIL import Image, ImageChops, ImageFilter
    im = im.convert("RGB")
    mask = (mask or product_mask(im)).convert("L")
    if mask.size != im.size:
        raise Refused("mask")
    # the paper's rough colour, from the photo's own rim, is enough to tell coloured product from paper before the fit
    rim = im.resize((GRID, GRID), Image.Resampling.BOX)
    rim = [rim.getpixel((x, y)) for x in range(GRID) for y in range(GRID) if min(x, y) < 2 or max(x, y) >= GRID - 2]
    paper = tuple(sorted(c[i] for c in rim)[len(rim) // 2] for i in range(3))
    field = _field(im, ImageChops.lighter(mask, _own([b.convert("F") for b in im.split()], paper)))
    gains = [page[c] / (sum(f.resize((8, 8), Image.Resampling.BOX).get_flattened_data()) / 64) for c, f in enumerate(field)]
    if not all(GAIN[0] <= g <= GAIN[1] for g in gains):
        raise Refused("background")
    flat = []
    for c, band in enumerate(im.split()):
        flat.append(_math(lambda a: a["min"](a["i"] * a["p"] / a["b"], 255.0), i=band.convert("F"), b=field[c],
                          p=Image.new("F", im.size, page[c])))
    # opacity a pixel needs at least, to be made from the page and a colour in 0..255 (darker or lighter than the page)
    need = None
    for c, f in enumerate(flat):
        low = float(page[c])
        part = _math(lambda a: a["max"]((a["p"] - a["f"]) / a["p"], (a["f"] - a["p"]) / (255.0 - a["p"] + 1e-6)), f=f,
                     p=Image.new("F", im.size, low))
        need = part if need is None else _math(lambda a: a["max"](a["x"], a["y"]), x=need, y=part)
    mask = ImageChops.lighter(mask, _own(flat, page))
    dark = _math(lambda a: a["max"](a["max"](a["pr"] - a["r"], a["pg"] - a["g"]), a["pb"] - a["b"]), r=flat[0], g=flat[1], b=flat[2],
                 pr=Image.new("F", im.size, page[0]), pg=Image.new("F", im.size, page[1]), pb=Image.new("F", im.size, page[2]))
    # outside the product only what is darker than the page counts (shadow, or product the outline missed); paper noise is page
    keep = _math(lambda a: a["min"](a["max"]((a["d"] - NOISE) / HAZE, 0.0), 1.0), d=dark)
    # right beside the product even a faint mark can be clear plastic or a glass rim: keep it whole there
    near = mask.filter(ImageFilter.MaxFilter(15)).filter(ImageFilter.GaussianBlur(5)).convert("F")
    keep = _math(lambda a: a["max"](a["k"], a["n"] / 255.0), k=keep, n=near)
    window = _border(im.size).convert("F")
    outside = _math(lambda a: a["n"] * a["k"] * a["w"] / 255.0, n=need, k=keep, w=window)
    soft = _math(lambda a: a["convert"](a["o"] * 255.0 + 0.5, "L"), o=outside).filter(ImageFilter.GaussianBlur(SOFT)).convert("F")
    # smooth away the shadow's grain only; anything with structure (print the outline missed) keeps its exact opacity
    soft = _math(lambda a: a["s"] + (a["o"] * 255.0 - a["s"]) * a["min"](a["max"](abs(a["o"] * 255.0 - a["s"]) - GRAIN, 0.0) / GRAIN, 1.0),
                 s=soft, o=outside)
    solid = mask.convert("F")  # inside the outline a pixel is never thinner than its colour needs
    alpha = _math(lambda a: a["min"](a["max"](a["max"](a["s"] / 255.0, a["o"] / 255.0), a["n"] * a["min"](a["s"] / 8.0, 1.0)), 1.0),
                  s=solid, o=soft, n=need)
    a8 = _math(lambda a: a["convert"](a["a"] * 255.0 + 0.5, "L"), a=alpha)
    bands = []
    for c, f in enumerate(flat):
        bands.append(_math(lambda a: a["convert"](a["min"](a["max"](
            (a["f"] - a["p"] * (1.0 - a["a"] / 255.0)) * 255.0 / a["max"](a["a"], 1.0) + 0.5, 0.0), 255.0), "L"),
            f=f, a=a8.convert("F"), p=Image.new("F", im.size, page[c])))
    out = Image.merge("RGBA", (*bands, a8))
    over = Image.alpha_composite(Image.new("RGBA", im.size, (*page, 255)), out).convert("RGB")
    want = Image.merge("RGB", [_math(lambda a: a["convert"](a["f"] + 0.5, "L"), f=f) for f in flat])
    inside = mask.point(_HALF).filter(ImageFilter.MinFilter(3))
    diff = ImageChops.difference(over, want).split()
    worst = ImageChops.darker(ImageChops.lighter(ImageChops.lighter(diff[0], diff[1]), diff[2]), inside)
    return out, mask, {"gains": [round(g, 4) for g in gains], "max_error": worst.getextrema()[1]}


def render(data, *, mask=None, page=None):
    """{"webp": bytes, "report": {...}} for one picture's bytes. ``mask`` is an optional better outline (L, same size)."""
    from PIL import Image, ImageChops, ImageFilter
    page = page or page_colour()
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
    except (OSError, ValueError):
        raise Refused("unreadable") from None
    cut, mask, report = split(im, page, mask)
    box = mask.point(_HALF).getbbox()
    if box is None:
        raise Refused("blank")
    x0, y0, x1, y1 = box
    scale = min(FILL * SIZE / max(x1 - x0, y1 - y0), MAX_ENLARGE)
    # premultiplied resize: a transparent neighbour never bleeds its colour into the product's edge
    big = cut.convert("RGBa").resize((max(1, round(cut.width * scale)), max(1, round(cut.height * scale))),
                                     Image.Resampling.LANCZOS).convert("RGBA")
    left = round(SIZE / 2 - (x0 + x1) / 2 * scale)
    height = (y1 - y0) * scale
    top = round(min(FOOT * SIZE - y1 * scale, SIZE / 2 + height / 2 - y1 * scale + (FOOT - .5 - FILL / 2) * SIZE))
    canvas = Image.new("RGBA", (SIZE, SIZE), (*page, 0))
    canvas.paste(big, (left, top))
    red, green, blue, alpha = canvas.split()
    band = math.ceil(SIZE * FRAME) + 1  # a wide shadow fades out before the frame that must stay bare page
    fade = Image.new("L", (SIZE - 2 * band, SIZE - 2 * band), 0)
    fade.paste(_border(fade.size), (0, 0))
    window = Image.new("L", (SIZE, SIZE), 0)
    window.paste(fade, (band, band))
    solid = Image.new("L", (SIZE, SIZE), 0)
    solid.paste(mask.resize(big.size, Image.Resampling.LANCZOS), (left, top))
    alpha = ImageChops.lighter(ImageChops.multiply(alpha, window), ImageChops.darker(alpha, solid))
    colour = Image.merge("RGB", (red, green, blue))
    # sharpen the product only; a shadow's colour is hidden behind a thin opacity, so its grain is smoothed instead
    sharp = colour.filter(ImageFilter.UnsharpMask(radius=1.2, percent=45, threshold=2))
    colour = Image.composite(sharp, colour.filter(ImageFilter.GaussianBlur(4)), solid)
    canvas = Image.merge("RGBA", (*colour.split(), alpha))
    buf = io.BytesIO()
    canvas.save(buf, "WEBP", quality=QUALITY, alpha_quality=100, method=6)
    webp = buf.getvalue()
    report.update(scale=round(scale, 4), left=left, top=top, bytes=len(webp), page=list(page), contrast=page_contrast(webp, page))
    return {"webp": webp, "report": report}


def page_contrast(webp, page=None):
    """Largest difference (levels) between the page colour and the picture's outer frame laid over the page."""
    from PIL import Image, ImageChops
    page = page or page_colour()
    im = Image.open(io.BytesIO(webp)).convert("RGBA")
    base = Image.new("RGBA", im.size, (*page, 255))
    seen = Image.alpha_composite(base, im).convert("RGB")
    diff = ImageChops.difference(seen, base.convert("RGB"))
    band = max(1, math.ceil(max(im.size) * FRAME))
    inner = Image.new("RGB", (im.width - 2 * band, im.height - 2 * band))
    diff.paste(inner, (band, band))
    return max(hi for _lo, hi in diff.getextrema())
