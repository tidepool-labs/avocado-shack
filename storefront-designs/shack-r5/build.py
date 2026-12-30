"""Build the private r5 comparison from the ordinary, pictured shelf writer."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
from string import Template
import sys

from PIL import Image


SOURCE = Path(__file__).resolve().parent
# Monday 2026-12-28 starts the first group. Reserve foods belong to that same
# week, so dropping one cannot shift a food into the previous or next week.
WEEKS = (
    dict(home="013 173 021 128 007 186 038 100 052",
         shelf="007 021 128 173 186 038 100 013 052",
         homePhone="173 128", shelfPhone="021 128 186 100"),
    dict(home="002 177 181 110 026 108 088 158 051",
         shelf="002 026 177 181 110 108 088 158 051",
         homePhone="177 026", shelfPhone="002 177 181 110"),
    dict(home="018 003 179 049 192 125 011 084",
         shelf="018 003 179 049 192 125 011 084",
         homePhone="018 125", shelfPhone="018 003 049 125"),
    dict(home="188 174 191 182 105 050 114 086 106 187",
         shelf="182 188 174 191 105 050 114 086 106 187",
         homePhone="174 188", shelfPhone="188 174 191 182"),
)
CARD = ('<li class="display-card"$attrs><a$href><span class="display-stage"><img alt=""$image></span>'
        '<span class="display-caption"><span class="display-name">$name</span>'
        '<span class="display-maker">$credit</span><span class="display-deal" hidden>'
        'This week’s special</span></span></a></li>')


def slots(template, values):
    return re.sub(r"\{\{([\w.]+)\}\}", lambda match: values[match[1]], template)


def between(page, a, b):
    start = page.index(a)
    return page[start:page.index(b, start)]


def section(page, opening):
    start = page.index(opening)
    # Makers has no child section. The market has two, both followed by its
    # own closing tag on a separate line in the pinned render.
    end = page.index("\n</section>" if opening.startswith('<section id="market"') else "</section>", start)
    return page[start:end + (len("\n</section>") if page[end] == "\n" else len("</section>"))]


def crop(data, number, files):
    """Trim only the transparent margin of an existing, reviewed cutout."""
    image = Image.open(io.BytesIO(data)).convert("RGBA")
    alpha = image.getchannel("A")
    box = alpha.point(lambda value: 255 if value >= 160 else 0).getbbox()
    if not box:
        return None
    left, top, right, bottom = box
    if min(right - left, bottom - top) < 185 or alpha.getextrema()[0] != 0:
        return None
    image = image.crop((max(0, left - 7), max(0, top - 7),
                        min(image.width, right + 7), min(image.height, bottom + 7)))
    result = {}
    for field, size in (("image", 720), ("small", 360)):
        version = image.copy()
        version.thumbnail((size, size), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        version.save(buffer, format="WEBP", quality=88, method=3)
        payload = buffer.getvalue()
        name = f"assets/display/{number}-{hashlib.sha256(payload).hexdigest()[:12]}.webp"
        files[name] = payload
        result[field] = "/" + name
        if field == "image":
            result.update(width=version.width, height=version.height)
        else:
            result["smallWidth"] = version.width
    return result


def group_data():
    return [{key: ["photo-product-" + number for number in value.split()]
             for key, value in group.items()} for group in WEEKS]


def manifest(content, published, files, shelf, sitegen):
    # Reuse the real writer's active, pictured list. A valid catalog row alone
    # does not make a held, removed, or uncropped image eligible for the display.
    wares = json.JSONDecoder().raw_decode(published["wares.js"].decode().removeprefix("const wares="))[0]
    online = {row["id"]: row for row in wares if row["picture"] and row["at"][1:] + "index.html" in published}
    rows = {row["id"]: row for row in content.active_products() if row["id"] in online}
    makers = sitegen._visible_makers(content)
    products = {}
    reviews = (SOURCE / "photo-review.tsv").read_text().splitlines()
    for line in reviews:
        if not line or line.startswith("#"):
            continue
        number, digest, size = line.split()
        key = "photo-product-" + number
        row = rows.get(key)
        if not row or online[key]["picture"] != f"assets/shelf/{digest}-480.webp":
            continue
        original = published.get(f"assets/shelf/{digest}-960.webp")
        image = crop(original, number, files) if original else None
        if not image:
            continue
        maker = makers.get(row.get("producerKey")) or {}
        brand = shelf.curly(shelf.brand(row))
        name = shelf.curly(row["name"])
        # The catalog name remains the source. Move a leading duplicate maker
        # into the credit only; catalog search and product addresses are intact.
        if brand and name.casefold().startswith(brand.casefold() + " "):
            name = name[len(brand):].strip()
            name = name[0].upper() + name[1:]
        # The maker profile calls the business Cayucos Hot Sauce in its story;
        # its short catalog key is also the name of the town.
        maker_name = "Cayucos Hot Sauce" if row.get("producerKey") == "Cayucos" else brand
        credit = ", ".join(filter(None, (maker_name, shelf.town(maker))))
        if not credit:
            credit = row.get("supplier") or ("Fresh produce" if row["category"] in ("fruit", "vegetables") else "")
        products[key] = dict(id=key, name=name, maker=brand, kind=row["category"],
                             size=size, credit=credit, href=online[key]["at"], **image)
    specials = []
    for row in sorted(content.store.get("specials", []), key=lambda r: (r["order"], r["title"], r["id"])):
        product = row.get("product")
        if product and product not in products:
            continue
        specials.append({**{key: row[key] for key in ("start", "end", "title", "deal")},
                         "product": product})
    return dict(products=products, specials=specials, weeks=group_data())


def static_cards(data, view, esc):
    group = data["weeks"][0]
    available = data["products"]
    picked = [available[id_] for id_ in group[view] if id_ in available][:4 if view == "home" else 7]
    preferred = [card for key in group[view + "Phone"] for card in picked if card["id"] == key]
    mobile = list(dict.fromkeys(card["id"] for card in preferred + picked))[:2 if view == "home" else 4]
    cards = []
    for index, card in enumerate(picked):
        attrs = f' data-product="{card["id"]}" data-size="{card["size"]}"'
        priority = ' fetchpriority="high"' if index == 0 else ""
        image = (f' width="{card["width"]}" height="{card["height"]}" src="{card["small"]}"'
                 f' srcset="{card["small"]} {card["smallWidth"]}w, {card["image"]} {card["width"]}w"'
                 f' sizes="(max-width: 46rem) 45vw, (max-width: 64rem) 23vw, 280px"{priority}')
        cards.append(Template(CARD).substitute(attrs=attrs + (" data-extra" if card["id"] not in mobile else ""),
                                                href=f' href="{esc(card["href"])}"', image=image,
                                                name=esc(card["name"]), credit=esc(card["credit"])))
    return "".join(cards)


def new_pages(published, content, data, sitegen, shelf):
    base = published["index.html"].decode()
    head = base[:base.index("<body")]
    head = re.sub(r"<link [^>]* as=\"image\"[^>]*>\n", "", head)
    head = head.replace("</head>", '<meta name="robots" content="noindex, nofollow">\n'
                        '<link rel="stylesheet" href="/shack.css">\n</head>')
    footer = between(base, "<footer>", "</body>")
    footer = re.sub(r'<script src="/specials\.js[^"]*"[^>]*></script>', "", footer)
    footer += '<script src="/display.js" defer></script>\n'
    market = section(base, '<section id="market"')
    makers = section(base, '<section id="makers"')
    tpl = (SOURCE / "page.html").read_text()
    notice = between(base, "<main>", '<section class="welcome-hero"').removeprefix("<main>").strip()
    banner = between(base, "</header>", "<main>").removeprefix("</header>").strip()
    result = {}
    for view, route in (("home", "index.html"), ("food", "food/index.html")):
        home = view == "home"
        market_view = market if home else market.replace('id="market"', 'id="market" data-open-kinds="all"', 1)
        nav = ('<a href="/food/"' + ('' if home else ' aria-current="page"') + '>The Food</a>'
               '<a href="/hike/">The Hiking Club</a><a href="/newsletter/">The Newsletter</a>')
        store = sitegen.store_slots(content.store)
        parts = slots((SOURCE / "home.html").read_text(),
                      {**store, "market": market_view, "makers": makers}) if home else market_view + makers
        cards = static_cards(data, "home" if home else "shelf", shelf.esc)
        values = dict(nav=nav, banner=banner, notice=notice, view="home" if home else "shelf",
                      title=store["store.headlineHtml"].replace("<br>", "<br> ") if home else "Let the table fill up slowly.",
                      intro=store["store.introHtml"] if home else "What we carry changes. Ask us what’s in today.",
                      browse='<a class="shack-button" href="/food/">See the food</a>' if home else "",
                      display_heading="On our table" if home else "A small display",
                      display_heading_class="sr-only" if home else "", sections=parts, footer=footer,
                      hide_cards="" if cards else " hidden", cards=cards,
                      card_template=Template(CARD).substitute(attrs="", href="", image="", name="", credit=""))
        view_head = head if home else head.replace(
            "<title>Avocado Shack · Good food, close to home</title>", "<title>The Food · Avocado Shack</title>")
        result[route] = view_head + f'<body class="catalog-only shack-preview shack-{view}">\n' + slots(tpl, values) + "</body></html>\n"
    return result


def rebase_html(page, prefix):
    # Do not change canonical or external links, inline notices, fragments, or
    # ordinary text. URLs generated for the origin root move under the mount.
    page = re.sub(r'((?:href|src|action|data-manifest)=")(/(?!/)|(?=assets/))',
                  lambda m: m[1] + prefix + "/", page)
    return re.sub(r'((?:image)?srcset=")([^"]+)"',
                  lambda m: m[1] + re.sub(r'(^|,\s*)(/(?!/)|(?=assets/))',
                                          lambda n: n[1] + prefix + "/", m[2]) + '"', page)


def rebase(name, payload, prefix):
    if not prefix:
        return payload
    if name.endswith(".html"):
        return rebase_html(payload.decode(), prefix).encode()
    rules = {
        "style.css": [("url(/", f"url({prefix}/")],
        "script.js": [("replace('/hike'", f"replace('{prefix}/hike/'")],
        "site.js": [(r"/^\/food\/", "/^" + prefix.replace("/", r"\/") + r"\/food\/"),
                    ("'/food/'", f"'{prefix}/food/'"), ('src="/\'+esc(w.picture)', f'src="{prefix}/\'+esc(w.picture)'),
                    ("replace('/?item='", f"replace('{prefix}/?item='")],
        "wares.js": [('"at":"/food/', f'"at":"{prefix}/food/'), ('"at": "/food/', f'"at": "{prefix}/food/')],
        "shop.js": [('href="/?','href="' + prefix + '/?'), ('href="/#market"', 'href="' + prefix + '/#market"')],
        "community.js": [('src="/assets/', 'src="' + prefix + '/assets/'),
                         ('href="/hike#', 'href="' + prefix + '/hike#'),
                         ("fetch('/community.json'", f"fetch('{prefix}/community.json'"),
                         ("fetch('/hiking-preview.json'", f"fetch('{prefix}/hiking-preview.json'")],
    }
    if name in rules:
        text = payload.decode()
        for old, new in rules[name]:
            text = text.replace(old, new)
        return text.encode()
    return payload


def build(writer, output, prefix, reuse=None):
    sys.path.insert(0, str(writer))
    from hass import shelf, sitegen
    from hass.content_model import load_and_validate

    content = load_and_validate(writer / "hass/content", writer / "storefront-mockup")
    published = sitegen.publish_files(content, writer)
    files = dict(published)
    data = manifest(content, published, files, shelf, sitegen)
    files.update({path: text.encode() for path, text in new_pages(published, content, data, sitegen, shelf).items()})
    for name in ("shack.css", "display.js"):
        files[name] = (SOURCE / name).read_bytes()
    files["robots.txt"] = b"User-agent: *\nDisallow: /\n"
    # Keep the ordinary filter, links, and return behavior. The food landing
    # page opens its first group by default. Explicit and legacy kinds win.
    preserves = "  ['preserves','Jam & preserves',i=>/\\b(jam|preserves|marmalade|chutney)\\b/.test(i.key)],\n"
    site = files["site.js"].decode().replace(preserves, "")
    site = site.replace("const kinds={food:[\n", "const kinds={food:[\n" + preserves)
    site = site.replace("function setupShelf(section)", "if (!kind && !previousKind) kind = market.dataset.openKinds || '';\n\nfunction setupShelf(section)")
    site = site.replace("  const returnTo=new URL(back.href);",
                        "  const returnTo=new URL(back.href);\n"
                        "  try {\n"
                        "    const u = new URL(document.referrer);\n"
                        "    if (u.origin === location.origin && u.pathname === new URL('food/', returnTo).pathname) {\n"
                        "      returnTo.pathname = u.pathname;\n"
                        "      from = u.search;\n"
                        "    }\n"
                        "  } catch {}")
    files["site.js"] = site.encode()
    script = files["script.js"].decode().replace(
        "   if(x.textContent===want)continue;",
        "   if(x.closest('.shack-hours')){\n"
        "    x.hidden=!text;\n"
        "    x.toggleAttribute('data-shop-open', state === 'Open now');\n"
        "    if(x.textContent!==text)x.textContent=text;\n"
        "    continue;\n"
        "   }\n"
        "   if(x.textContent===want)continue;")
    files["script.js"] = script.encode()

    for path, payload in files.items():
        files[path] = rebase(path, payload, prefix)
    for card in data["products"].values():
        for field in ("href", "image", "small"):
            card[field] = prefix + card[field]
    files["display.json"] = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    versions = {asset: hashlib.sha256(files[asset]).hexdigest()[:16].encode()
                for asset in ("style.css", "site.js", "script.js", "wares.js", "shack.css", "display.js")}
    for path in [name for name in files if name.endswith(".html")]:
        payload = files[path]
        for asset, version in versions.items():
            payload = re.sub(rb"(/" + re.escape(asset.encode()) + rb')(?:\?[^"]*)?"',
                             rb"\1?v=" + version + b'"', payload)
        files[path] = payload

    output.mkdir()
    reused = 0
    for path, payload in files.items():
        target = output / path
        target.parent.mkdir(parents=True, exist_ok=True)
        previous = reuse / path if reuse else None
        if previous and previous.is_file() and not previous.is_symlink() and previous.read_bytes() == payload:
            os.link(previous, target)
            reused += 1
        else:
            target.write_bytes(payload)
    print(f"{len(files)} files, {reused} reused, {len(data['products'])} reviewed display foods")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("writer", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--prefix", default="")
    parser.add_argument("--reuse", type=Path)
    args = parser.parse_args()
    if args.prefix and not re.fullmatch(r"/hass/[a-z0-9-]+", args.prefix):
        parser.error("prefix must name a comparison under /hass/")
    build(args.writer.resolve(), args.output, args.prefix, args.reuse)
