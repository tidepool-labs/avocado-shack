"""Render the public storefront when its writer supplies a shelf item template.

A release source opts in with the template ``home/item.html``; a source without it builds as before. ``pages`` takes what
sitegen.render made of the templates (hours, notice, deals, banner: everything the owner can change stays a slot there) and
adds the food: both shelves in the page itself, so nothing needs a script to be seen, and one page for each listing.

A listing's page holds its own words. The browser reads related listings and the week's hours from wares.js.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import unicodedata
from pathlib import Path

ITEM = "home/item.html"
UNAVAILABLE = "home/unavailable.html"
NOINDEX = b'<meta name="robots" content="noindex">'
HERO_PRELOAD = b"<!-- preload-opening-photo -->"
ON_SHELF, ALONE = 480, 960
NEAR = ("Morro Bay", "Cayucos", "San Luis Obispo", "Atascadero", "Templeton", "Cambria", "Paso Robles", "Arroyo Grande",
        "San Miguel", "Big Sur", "Carpinteria", "Central Coast")  # about as far as they are from Main Street
_PLACE = re.compile(r"<!-- ([a-z]+)(?: ([a-z]+))? -->")


def esc(value) -> str:
    return html.escape(str(value), quote=True).replace("{", "&#123;").replace("}", "&#125;")


def curly(text: str) -> str:
    """The typographic apostrophe, as the shop's own texts use it."""
    return re.sub(r"(?<=\w)'(?=\w|\s|$)", "’", text)


def town(maker: dict | None) -> str:
    place = (maker or {}).get("place", "")
    return place.removesuffix(", California").replace("California’s Central Coast", "Central Coast")


def slug(row: dict) -> str:
    """A readable address that starts with the listing's number, so an old link can still be led to a renamed listing."""
    words = unicodedata.normalize("NFD", row["name"]).encode("ascii", "ignore").decode().lower().replace("'", "")
    number = row["id"].removeprefix("photo-product-")
    return re.sub(r"[^a-z0-9]+", "-", f"{number} {words}").strip("-")


def address(row: dict) -> str:
    return f"/food/{slug(row)}/"


def brand(row: dict) -> str:
    name = row.get("displayBrand") or row["brand"]
    return "" if name in ("Producer not identified", "From the market") else name


def tag(row: dict, makers: dict) -> str:
    """The line under the name: who makes it, and where."""
    if row.get("supplier"):
        return f"From {row['supplier']}"
    return ", ".join(x for x in (curly(brand(row)), town(makers.get(row.get("producerKey")))) if x)


def coffee(row: dict) -> bool:
    return row["category"] == "drinks" and "coffee" in row["description"].lower()


def label(row: dict, makers: dict) -> str:
    """The tag of one listing. A blend has a name that doesn't say what it is, so the tag does."""
    line = tag(row, makers)
    return f"Coffee by {line}" if line and coffee(row) and "coffee" not in f"{row['name']} {line}".lower() else line


def digest(site: Path, rel: str) -> str:
    return hashlib.sha256((site / rel).read_bytes()).hexdigest()[:16]


def prioritize_hero(page: bytes) -> bytes:
    """Preload the image that this writer's welcome already selects, including an owner-supplied image."""
    if HERO_PRELOAD not in page:
        return page
    figure = re.search(br'<figure class="welcome-photo">(.*?)</figure>', page, re.DOTALL)
    if not figure:
        return page.replace(HERO_PRELOAD, b"")
    source = re.search(br'<source type="([^"]+)" srcset="([^"]+)" sizes="([^"]+)">', figure[1])
    if source:
        attributes = b'type="%s" imagesrcset="%s" imagesizes="%s"' % source.groups()
    else:
        image = re.search(br'<img [^>]*\bsrc="([^"]+)"', figure[1])
        if not image:
            return page.replace(HERO_PRELOAD, b"")
        attributes = b'href="' + image[1] + b'"'
    return page.replace(HERO_PRELOAD, b'<link rel="preload" as="image" fetchpriority="high" ' + attributes + b'>')


def picture(row: dict, site: Path, width: int, *, first=False, alt=None) -> tuple[str, list[str]]:
    """The <img> of a listing and the files it needs: 480 is the cut that stands among others, 960 the large one of its own page.
    A cut is named by the digest of the picture it was made from; a picture that has none yet (a new photo) is shown whole."""
    cut = f"assets/shelf/{digest(site, row['image'])}-{width}.webp"
    alt = esc(curly(row["imageAlt"]) if alt is None else alt)
    load = 'fetchpriority="high"' if first else 'loading="lazy" decoding="async"'
    if (site / cut).is_file():
        return f'<img {load} width="{width}" height="{width}" src="/{cut}" alt="{alt}">', [cut]
    return f'<img class="whole" {load} width="800" height="800" src="/{esc(row["image"])}" alt="{alt}">', [row["image"]]


def search_words(row: dict, makers: dict) -> str:
    maker = makers.get(row.get("producerKey")) or {}
    kind = "chips" if row["id"] == "photo-product-018" else row["category"]
    if coffee(row):
        kind += " coffee"
    if re.search("preserves|marmalade", row["name"], re.I):
        kind += " jam"
    # Every coffee made for the shop carries the shop's own name; "avocado" should find the fruit.
    names = " ".join(x for x in (brand(row), row.get("supplier"), maker.get("name")) if x).replace("Avocado Shack", "")
    return " ".join(f"{names} {maker.get('place', '')} {kind}".replace("/", " ").split())


def data(row: dict, makers: dict) -> str:
    return f'id="{esc(row["id"])}" data-maker="{esc(brand(row))}" data-words="{esc(search_words(row, makers))}"'


def ware(row: dict, makers: dict, site: Path, *, first=False) -> tuple[str, list[str]]:
    # The name beside the picture says it already; only a drawn picture is announced as one.
    alt = "Illustration" if row["imageAlt"].endswith("(illustration)") else ""
    image, files = picture(row, site, ON_SHELF, first=first, alt=alt)
    line = label(row, makers)
    return (f'<li class="ware" {data(row, makers)}><a href="{address(row)}"><span class="ware-pic">{image}</span>'
            f'<span class="ware-name">{esc(curly(row["name"]))}</span>' + (f'<span class="ware-tag">{esc(line)}</span>' if line else "")
            + "</a></li>\n"), files


def ends(count: int) -> str:
    """Empty places that carry the line to the end of the last row, for four, three and two products a row."""
    need = {n: -count % n for n in (4, 3, 2)}
    return "".join(f'<li class="end {" ".join(f"end{n}" for n in need if need[n] >= i)}" aria-hidden="true"><span class="ware-pic"></span></li>'
                   for i in range(1, max(need.values()) + 1))


def mix(rows: list[dict]) -> list[dict]:
    """Keep the chosen order, but never put a maker beside itself while another one is waiting."""
    left, out = list(rows), []
    while left:
        near = {brand(r) for r in out[-6:]} - {""}
        out.append(left.pop(next((i for i, r in enumerate(left) if brand(r) not in near), 0)))
    return out


def shelf(name: str, rows: list[dict], makers: dict, site: Path, opening: int, *, prioritize_cards=True) -> tuple[str, list[str]]:
    shown, words, files = [r for r in rows if "image" in r], [r for r in rows if "image" not in r], []
    shown = shown[:opening] + mix(shown[opening:])
    cards = []
    for i, row in enumerate(shown):
        card, used = ware(row, makers, site, first=prioritize_cards and name == "food" and i < 2)
        cards.append(card)
        files += used
    out = f'<ul class="wares">\n{"".join(cards)}{ends(len(cards))}</ul>\n'
    if words:
        groups: dict[str, list[dict]] = {}
        for row in words:
            groups.setdefault(tag(row, makers), []).append(row)
        blocks = "".join(
            f'<section><h4>{esc(head or "From the market")}</h4><ul>'
            + "".join(f'<li {data(r, makers)}><a href="{address(r)}">{esc(curly(r["name"]))}</a></li>' for r in group) + "</ul></section>\n"
            for head, group in sorted(groups.items(), key=lambda g: (not g[0], g[0].casefold())))
        out += f'<div class="index"><h3>Also on this shelf</h3><div class="index-columns">\n{blocks}</div></div>\n'
    return out, files


def makers_list(rows: list[dict], makers: dict) -> str:
    """Every maker with something on a shelf, by town: the coast first, in the order one drives, then the others."""
    keys = {r["producerKey"]: brand(r) for r in rows if r.get("producerKey") in makers and brand(r)}
    towns: dict[str, list[str]] = {}
    for key, name in sorted(keys.items(), key=lambda k: k[1].casefold()):
        towns.setdefault(town(makers[key]), []).append(name)
    near = [t for t in NEAR if t in towns]
    link = lambda name: f'<a href="/?maker={esc(re.sub("%2F", "/", _quote(name)))}#market">{esc(curly(name))}</a>'  # noqa: E731
    line = lambda t: f'<div><dt>{esc(t)}</dt><dd>{", ".join(map(link, towns[t]))}</dd></div>\n'  # noqa: E731
    far = [t for t in sorted(towns) if t not in near]
    out = f'<dl class="towns">\n{"".join(map(line, near))}</dl>\n'
    if far:
        out += f'<details><summary>From farther away</summary>\n<dl class="towns towns-far">\n{"".join(map(line, far))}</dl></details>\n'
    return out


def walks(ideas: list[dict]) -> str:
    """The trails the club has written up, each with the official page it comes from. They are places, not dates."""
    def one(t):
        facts = [("Distance", t.get("distance")), ("Difficulty", t.get("difficulty")), (t.get("elevationLabel") or "Elevation", t.get("elevation")), ("Allow", t.get("duration"))]
        return (f'<div class="walk"><h3>{esc(t["title"])}</h3><p class="walk-place">{esc(t.get("place", ""))}</p><dl>'
                + "".join(f"<div><dt>{esc(k)}</dt><dd>{esc(v)}</dd></div>" for k, v in facts if v) + f'</dl><p>{esc(t["description"])}</p>'
                + f'<a href="{esc(t["sourceUrl"])}" target="_blank" rel="noopener">Trail guide<span class="sr-only"> for {esc(t["title"])}</span> ↗</a> <span class="walk-source">{esc(t.get("sourceName", ""))}</span></div>')
    return f'<div class="walk-list">{"".join(map(one, ideas))}</div>' if ideas else ""


def _quote(text: str) -> str:
    from urllib.parse import quote
    return quote(text, safe="")


def shared(page: str, base: str, path: str, title: str, words: str, image: str, alt: str) -> str:
    """What another app shows when someone sends this address on."""
    tags = [("og:type", "website"), ("og:site_name", "Avocado Shack"), ("og:url", base + path), ("og:title", title),
            ("og:description", words), ("og:image", f"{base}/{image}"), ("og:image:alt", alt)]
    lines = "".join(f'<meta property="{k}" content="{esc(v)}">\n' for k, v in tags)
    return page.replace("</head>", f'{lines}<meta name="twitter:card" content="summary_large_image">\n</head>', 1)


def head_text(page: str) -> tuple[str, str]:
    title = re.search(r"<title>(.*?)</title>", page)
    words = re.search(r'<meta name="description" content="([^"]*)">', page)
    return html.unescape(title[1]), html.unescape(words[1]) if words else ""


def short(text: str, limit=155) -> str:
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0].rstrip(",;:. ") + "…"


def item_page(template: str, row: dict, makers: dict, site: Path) -> tuple[str, list[str]]:
    maker = makers.get(row.get("producerKey")) or {}
    image, files = picture(row, site, ALONE, first=True) if "image" in row else ("", [])
    who, story = curly(brand(row)), maker.get("story") or ""
    link = maker.get("url") or ""
    about = ""
    if story or link:
        about = (f'<section class="item-maker"><h2>About {esc(who or maker["name"])}</h2>' + (f"<p>{esc(story)}</p>" if story else "")
                 + (f'<p><a href="{esc(link)}" target="_blank" rel="noopener">Visit {esc(curly(maker["name"]))}<span class="sr-only"> (another website)</span> ↗</a></p>'
                    if link else "") + "</section>")
    produce = row["category"] in ("fruit", "vegetables") and row["id"] != "photo-product-018"
    slots = {
        "id": esc(row["id"]), "title": esc(curly(row["name"])), "words": esc(short(row["description"])), "description": esc(row["description"]),
        "tag": f'<p class="item-tag">{esc(label(row, makers))}</p>' if label(row, makers) else "",
        "stage": f'<div class="item-stage">{image}</div>' if image else "", "kind": "" if image else " item-words-only",
        "maker": about, "brand": esc(brand(row)), "season": "What’s on our shelves changes with the season. " if produce else "",
        "back": "Back to fresh produce" if produce else "Back to the food",
    }
    return re.sub(r"\[\[item\.([a-z]+)\]\]", lambda m: slots[m[1]], template), files


def pages(files: dict[str, bytes], site: Path, template: str, food: list[dict], produce: list[dict], makers: dict,
          ideas: list[dict], share: tuple[str, str], *, base: str,
          unavailable: bytes | None = None) -> tuple[dict[str, bytes], list[str]]:
    """Fill the rendered pages. Returns them and the extra pictures they use."""
    out, assets = dict(files), []
    if unavailable is not None:
        unavailable_paths = [address(r)[1:] + "index.html" for r in food + produce if "image" not in r]
        food = [r for r in food if "image" in r]
        produce = [r for r in produce if "image" in r]
    parts = {}
    for name, rows in (("food", food), ("produce", produce)):
        parts[("shelf", name)], used = shelf(name, rows, makers, site, 4, prioritize_cards=unavailable is None)
        assets += used
    rows = food + produce
    parts[("makers", None)] = makers_list(rows, makers)
    page = _PLACE.sub(lambda m: parts.get((m[1], m[2]), m[0]), files["index.html"].decode("utf-8"))
    # A deal shows the same cut as the shelf and leads to the food's own page.
    for row in rows:
        page = page.replace(f'href="?item={esc(row["id"])}#market">See it below<', f'href="{address(row)}">See this food<')
        if "image" in row and f'src="{esc(row["image"])}"' in page:
            cut = picture(row, site, ON_SHELF)[1]
            page = page.replace(f'src="{esc(row["image"])}"', f'src="/{cut[0]}"')
            assets += cut
    out["index.html"] = page.encode("utf-8")
    out["hike/index.html"] = files["hike/index.html"].replace(b"<!-- walks -->", walks(ideas).encode("utf-8"))
    # Share metadata belongs to the HTML pages. Existing scripts and other
    # assets remain part of the publish set for clients holding older pages.
    for rel in [r for r in out if r == "index.html" or r.endswith("/index.html")]:
        text = out[rel].decode("utf-8")
        out[rel] = shared(text, base, "/" + rel.removesuffix("index.html"), *head_text(text), *share).encode("utf-8")
    for row in rows:
        text, used = item_page(template, row, makers, site)
        assets += used
        # The share picture must be a kind every app can show, so a listing sends its largest cut.
        image = (used[-1], curly(row["imageAlt"])) if used else share
        out[address(row)[1:] + "index.html"] = shared(text, base, address(row), *head_text(text), *image).encode("utf-8")
    wares = [dict(id=r["id"], name=r["name"], at=address(r), brand=curly(brand(r)), tag=label(r, makers), who=tag(r, makers),
                  picture=picture(r, site, ON_SHELF)[1][0] if "image" in r else "") for r in rows]
    week = re.search(r'data-weekly-hours="([^"]*)"', page)
    # Named for the browser: the listings of both shelves in page order, and the week's hours.
    out["wares.js"] = (f"const wares={json.dumps(wares, ensure_ascii=False)};\n"
                       f"const week={html.unescape(week[1]) if week else 'null'};\n").encode("utf-8")
    urls = (base + "/" + rel.removesuffix("index.html") for rel in sorted(out) if rel == "index.html" or rel.endswith("/index.html"))
    out["sitemap.xml"] = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                          + "".join(f"<url><loc>{url}</loc></url>\n" for url in urls) + "</urlset>\n").encode("utf-8")
    out["robots.txt"] = f"User-agent: *\nAllow: /\nSitemap: {base}/sitemap.xml\n".encode("utf-8")
    if unavailable is not None:
        # Keep saved addresses usable without JavaScript. These responses carry no listing data or share metadata.
        out.update(dict.fromkeys(unavailable_paths, unavailable))
    return out, sorted(set(assets))
