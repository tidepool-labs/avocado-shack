"""The writer's item template alone opts into the public shelf build."""

import hashlib
import json
import re
import shutil
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from hass import shelf, sitegen
from hass.content_model import REPO_ROOT, load_content


class ShelfPublishTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.repo = Path(work.name)
        self.site = self.repo / "storefront-mockup"
        self.templates = self.repo / "hass/templates"
        shutil.copytree(REPO_ROOT / "hass/templates", self.templates)
        source = REPO_ROOT / "storefront-mockup"
        for rel in (*sitegen.PUBLISH_STATIC, *sitegen.PUBLISH_ASSETS):
            self.write(self.site / rel, (source / rel).read_bytes())
        content = load_content()
        self.food = next(p.copy() for p in content.active_products() if p["category"] == "pantry")
        self.food["cost"] = "fixture-private-cost"
        self.produce = next(p.copy() for p in content.active_products() if p["category"] == "fruit")
        self.hidden = {**self.food, "id": "photo-product-999", "name": "Fixture hidden crackers", "status": "hidden"}
        self.content = replace(content, products=[self.food, self.produce, self.hidden])
        for row in (self.food, self.produce):
            self.write(self.site / row["image"], (source / row["image"]).read_bytes())
        self.write(self.templates / sitegen.CATALOG_CARD, b"<p>{{name}}</p>")
        self.write(self.templates / sitegen.MARKET, json.dumps({
            "opening": [], "produceOpening": [], "heldPictures": [], "shopPhotos": [],
            "photos": {"entrance": {"alt": "Front doors", "height": 600, "shelf": ""}},
        }).encode())
        for width in (640, 1200):
            self.write(self.site / f"assets/shop/entrance-{width}.webp", b"old public photo")
        self.write(self.templates / "index.html", b'<html><head><meta charset="utf-8"><title>Shop</title></head>'
                   b'<body class="counter-home"><!-- shop-photo entrance -->{{store.heroImageHtml}}'
                   b'<!-- shelf food --><!-- shelf produce --><!-- makers --></body></html>')

    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def build(self):
        return sitegen.publish_files(self.content, self.repo, today=date(2026, 12, 29))

    def enable_shelf(self):
        self.write(self.templates / shelf.ITEM, b'<html><head><meta charset="utf-8"><title>[[item.title]]</title>'
                   b'</head><body>[[item.stage]]<h1>[[item.title]]</h1>{{store.addressLine}}</body></html>')
        for rel in sitegen.SHELF_ASSETS:
            self.write(self.site / rel, b"shelf fixture")

    def test_foods_the_shelf_leaves_out_for_want_of_a_picture(self):
        def missing():
            return sitegen.off_shelf(self.content.products, self.repo)

        held = [hashlib.sha256((self.site / r["image"]).read_bytes()).hexdigest() for r in (self.food, self.hidden)]
        path = self.templates / sitegen.MARKET
        self.write(path, json.dumps({**json.loads(path.read_text()), "heldPictures": held}).encode())
        self.assertEqual(missing(), {})  # the older look still lists them by name
        self.enable_shelf()
        self.assertEqual(missing(), {self.food["id"]: "picture"})

        other = self.site / self.produce["image"]  # one lost picture says nothing about the other foods
        kept = other.read_bytes()
        other.unlink()
        self.assertEqual(missing(), {self.food["id"]: "picture", self.produce["id"]: "unknown"})
        other.write_bytes(kept)
        good = path.read_bytes()
        path.write_bytes(b"{")
        self.assertEqual(missing(), {r["id"]: "unknown" for r in self.content.active_products()})
        path.write_bytes(good)

        (self.site / self.food["image"]).write_bytes(b"a better photo")
        self.assertEqual(missing(), {})

    def test_hass_and_the_shop_page_agree_on_what_it_lists(self):
        self.enable_shelf()
        bread = {**self.food, "id": "photo-product-900", "name": "Fixture bread", "category": "bread"}
        held_back = {**self.food, "id": "photo-product-008", "name": "Fixture jam"}
        self.content = replace(self.content, products=[*self.content.products, bread, held_back])
        listed = {r["id"] for r in json.loads(re.search(rb"const wares=(.*?);\n", self.build()["wares.js"])[1])}
        why = sitegen.off_shelf(self.content.products, self.repo)
        self.assertEqual(why, {bread["id"]: "shelf", held_back["id"]: "shelf"})
        self.assertEqual(listed, {r["id"] for r in self.content.active_products()} - why.keys())

    def test_older_writer_ignores_shelf_assets_and_keeps_every_byte(self):
        legacy = self.build()
        self.assertIn(b"<!-- shelf food -->", legacy["index.html"])
        for rel in sitegen.SHELF_ASSETS:
            self.write(self.site / rel, b"files alone do not turn on the shelf")
        with patch.object(shelf, "pages", side_effect=AssertionError("legacy writer entered shelf")):
            self.assertEqual(self.build(), legacy)

    def test_shelf_build_keeps_old_files_and_only_exposes_active_rows(self):
        legacy = self.build()
        home = self.templates / "index.html"
        home.write_bytes(home.read_bytes().replace(b"<!-- shop-photo entrance -->", b""))
        self.enable_shelf()
        cut = f"assets/shelf/{shelf.digest(self.site, self.food['image'])}-480.webp"
        self.write(self.site / cut, b"current cut")
        self.write(self.site / "assets/shelf/never-referenced.webp", b"not public")

        files = self.build()
        self.assertLessEqual(legacy.keys(), files.keys())
        for rel in ("shop.js", "producers.js", "catalog-products.js", "assets/shop/entrance-1200.webp", self.food["image"]):
            self.assertEqual(files[rel], legacy[rel])
        path = shelf.address(self.food)
        self.assertIn(f'href="{path}"'.encode(), files["index.html"])
        self.assertIn(f'src="/{cut}"'.encode(), files["index.html"])
        self.assertIn(shelf.curly(self.food["name"]).encode(), files[path.lstrip("/") + "index.html"])
        self.assertIn(b'https://theavocadoman.com/assets/store.jpg', files["index.html"])
        self.assertIn(shelf.address(self.produce).lstrip("/") + "index.html", files)
        self.assertIn(path.encode(), files["sitemap.xml"])
        self.assertNotIn(self.hidden["id"].encode(), files["wares.js"])
        self.assertNotIn(shelf.address(self.hidden).lstrip("/") + "index.html", files)
        self.assertNotIn("assets/shelf/never-referenced.webp", files)
        self.assertFalse(any(b"fixture-private-cost" in data for data in files.values()))

    def test_a_browser_can_pick_the_wide_photo_and_the_owners_picture_is_never_covered(self):
        class Offers(HTMLParser):
            """Every source a browser considers: only a direct child of <picture>, before its <img>."""
            def __init__(self, page):
                super().__init__()
                self.open, self.sources, self.found = [], [], []
                self.feed(page.decode())

            def handle_starttag(self, tag, attrs):
                if tag == "source" and self.open[-1:] == ["picture"]:
                    self.sources.append(dict(attrs)["srcset"])
                elif tag == "img":
                    self.found.append((dict(attrs)["src"], self.sources if self.open[-1:] == ["picture"] else []))
                    self.sources = []
                if tag not in ("img", "source", "meta", "link", "br", "input"):
                    self.open.append(tag)

            def handle_endtag(self, tag):
                if tag in self.open:
                    del self.open[len(self.open) - 1 - self.open[::-1].index(tag):]

        self.enable_shelf()
        self.assertIn(("assets/store.jpg", []), Offers(self.build()["index.html"]).found)
        choices = json.loads((self.templates / sitegen.MARKET).read_text())
        choices["photos"]["inside"] = {"alt": "Inside", "height": 1080, "shelf": ""}
        self.write(self.templates / sitegen.MARKET, json.dumps(choices).encode())
        for width in (960, 1920, 2880):
            self.write(self.site / f"assets/shop/inside-{width}.webp", b"cut %d" % width)
        cuts = "/assets/shop/inside-960.webp 960w, /assets/shop/inside-1920.webp 1920w, /assets/shop/inside-2880.webp 2880w"
        template = self.templates / "index.html"
        bare = template.read_bytes()
        for page in (bare, bare.replace(b"{{store.heroImageHtml}}", b"<picture>{{store.heroImageHtml}}</picture>")):
            template.write_bytes(page)
            files = self.build()
            self.assertIn(("assets/store.jpg", [cuts]), Offers(files["index.html"]).found)
            self.assertEqual(files["index.html"].count(b"<picture>"), 1)
            self.assertEqual(files["assets/shop/inside-2880.webp"], b"cut 2880")

        template.write_bytes(bare.replace(b"</body>", b"<!-- shop-photo inside --></body>"))  # the same photo once more, further down
        files = self.build()
        named = set(re.findall(rb"/(assets/shop/[\w-]+\.webp)", files["index.html"]))
        self.assertIn(b'src="/assets/shop/inside-2880.webp" srcset="' + cuts.encode(), files["index.html"])
        self.assertEqual(named - {rel.encode() for rel in files}, set(), "the page names a photo that is not published")
        template.write_bytes(bare)

        home = {"image": self.food["image"], "imageAlt": "The owner's own picture"}
        self.content = replace(self.content, store={**self.content.store, "homeImage": home})
        page = self.build()["index.html"]
        self.assertNotIn(b"inside-960", page)
        self.assertIn(("/" + self.food["image"], []), Offers(page).found)

    def test_required_writer_assets_are_published_and_missing_ones_are_refused(self):
        self.enable_shelf()
        files = self.build()
        for rel in sitegen.SHELF_ASSETS:
            with self.subTest(asset=rel):
                self.assertEqual(files[rel], (self.site / rel).read_bytes())
                (self.site / rel).unlink()
                try:
                    with self.assertRaisesRegex(OSError, rel):
                        self.build()
                finally:
                    self.write(self.site / rel, files[rel])

    def test_manifest_tracks_required_writer_sources(self):
        manifest = Path(__file__).parent / "fixtures" / "shelf_writer_assets.json"
        sources = json.loads(manifest.read_text(encoding="utf-8"))["assets"]
        self.assertEqual(sources, {path: "storefront-mockup/" + path for path in sitegen.SHELF_ASSETS})

    def test_hidden_hike_idea_is_absent_from_the_page_and_public_data(self):
        self.enable_shelf()
        ideas = self.content.community["routeIdeas"]
        hidden = {**ideas[0], "title": "Fixture hidden route", "status": "hidden"}
        self.content = replace(self.content, community={**self.content.community, "routeIdeas": [*ideas, hidden]})
        hike = self.templates / "hike/index.html"
        hike.write_bytes(hike.read_bytes().replace(b"</main>", b"<!-- walks --></main>"))
        files = self.build()
        self.assertIn(shelf.esc(ideas[0]["title"]).encode(), files["hike/index.html"])
        self.assertNotIn(b"Fixture hidden route", files["hike/index.html"])
        self.assertNotIn(b"Fixture hidden route", files["community.json"])

    def test_opening_image_hint_respects_the_actual_picture(self):
        home = self.templates / "index.html"
        home.write_bytes(home.read_bytes().replace(b"</head>", shelf.HERO_PRELOAD + b"</head>")
                         .replace(b"{{store.heroImageHtml}}", b'<figure class="welcome-photo">{{store.heroImageHtml}}</figure>'))
        self.enable_shelf()
        prefix = b'<link rel="preload" as="image" fetchpriority="high" '
        self.assertIn(prefix + b'href="assets/store.jpg">', self.build()["index.html"])
        owner = {"image": self.food["image"], "imageAlt": "A shop photo"}
        self.content = replace(self.content, store={**self.content.store, "homeImage": owner})
        self.assertIn(prefix + f'href="/{owner["image"]}">'.encode(), self.build()["index.html"])
        framed = shelf.HERO_PRELOAD + b'<figure class="welcome-photo"><picture><source type="image/webp" ' \
            b'srcset="/photo-960.webp 960w" sizes="70vw"><img src="fallback.jpg"></picture></figure>'
        hint = prefix + b'type="image/webp" imagesrcset="/photo-960.webp 960w" imagesizes="70vw">'
        self.assertTrue(shelf.prioritize_hero(framed).startswith(hint))

    def test_pictured_only_shelf_keeps_unavailable_links_out_of_public_lists(self):
        self.enable_shelf()
        choices = self.templates / sitegen.MARKET
        photo = self.site / self.food["image"]
        self.write(choices, json.dumps({**json.loads(choices.read_bytes()), "picturedOnly": True,
                                       "heldPictures": [hashlib.sha256(photo.read_bytes()).hexdigest()]}).encode())
        notice = b'<html><head>' + shelf.NOINDEX + b'</head><body><h1>This food is unavailable</h1></body></html>'
        self.write(self.templates / shelf.UNAVAILABLE, notice)
        special = {"product": self.food["id"], "picture": True, "title": "Fixture deal", "deal": "Fixture offer",
                   "start": "2026-12-29", "end": "2026-12-29"}
        special_home = self.templates / "index.html"
        special_home.write_bytes(special_home.read_bytes().replace(b"</body>", b"{{specials.html}}</body>"))
        self.content = replace(self.content, store={**self.content.store, "specials": [special]})
        path = shelf.address(self.food)
        for canonical in (False, True):
            if canonical:
                self.write(self.templates / sitegen.ADDRESS_FILE, sitegen.ADDRESS.encode())
            with self.subTest(canonical=canonical):
                files = self.build()
                self.assertEqual(files[path.lstrip("/") + "index.html"], notice)
                for rel in ("index.html", "catalog-products.js", "wares.js", "sitemap.xml"):
                    self.assertNotIn(path.encode(), files[rel])
                    self.assertNotIn(self.food["id"].encode(), files[rel])
                self.assertNotIn(b"Fixture offer", files["index.html"])
                self.assertIn(shelf.address(self.produce).encode(), files["sitemap.xml"])

        photo.write_bytes(b"replacement photograph")
        files = self.build()
        self.assertIn(path.encode(), files["sitemap.xml"])
        self.assertIn(self.food["id"].encode(), files["wares.js"])
        self.assertIn(b"Fixture offer", files["index.html"])

    def test_pictured_only_market_requires_a_shelf_template(self):
        choices = self.templates / sitegen.MARKET
        self.write(choices, json.dumps({**json.loads(choices.read_bytes()), "picturedOnly": True}).encode())
        with self.assertRaisesRegex(ValueError, "needs its shelf item template"):
            self.build()

    def test_pictured_only_keeps_a_special_for_pictured_food_outside_the_shelf(self):
        self.enable_shelf()
        choices = self.templates / sitegen.MARKET
        self.write(choices, json.dumps({**json.loads(choices.read_bytes()), "picturedOnly": True}).encode())
        self.write(self.templates / shelf.UNAVAILABLE, shelf.NOINDEX)
        home = self.templates / "index.html"
        home.write_bytes(home.read_bytes().replace(b"</body>", b"{{specials.html}}</body>"))
        bread = {**self.food, "category": "bread"}
        special = {"product": bread["id"], "title": "Fixture bread", "deal": "Pictured bread special",
                   "start": "2026-12-29", "end": "2026-12-29"}
        self.content = replace(self.content, products=[bread], store={**self.content.store, "specials": [special]})
        files = self.build()
        self.assertIn(b"Pictured bread special", files["index.html"])
        self.assertNotIn(bread["id"].encode(), files["wares.js"])

    def test_shelf_uses_the_opted_in_address_for_canonical_share_and_sitemap(self):
        self.enable_shelf()
        self.write(self.templates / sitegen.ADDRESS_FILE, sitegen.ADDRESS.encode())
        files = self.build()
        rel = shelf.address(self.food)
        canonical = sitegen.ADDRESS + rel
        page = files[rel.lstrip("/") + "index.html"].decode()
        self.assertIn(f'<meta charset="utf-8"><link rel="canonical" href="{canonical}">', page)
        self.assertIn(f'<meta property="og:url" content="{canonical}">', page)
        self.assertEqual(files[sitegen.SITEMAP].count(f"<loc>{canonical}</loc>".encode()), 1)
        self.assertNotIn(b"theavocadoman.com", files[sitegen.SITEMAP])
        self.assertIn(f"Sitemap: {sitegen.ADDRESS}/sitemap.xml".encode(), files["robots.txt"])
