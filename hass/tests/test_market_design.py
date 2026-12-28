"""Version A of the shop pages (AGE-8150): the two shelves sitegen builds and the page sources the live writer adopts."""
import hashlib
import json
import re
import shutil
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from xml.etree import ElementTree

from hass import sitegen
from hass.content_model import REPO_ROOT, SITE_DIR, load_and_validate

DESIGN = REPO_ROOT / "storefront-designs" / "version-a"
PAGES = ("index.html", "hike/index.html", "newsletter/index.html", "404.html")


def _lists(script: bytes) -> list:
    text = script.decode("utf-8")
    return [json.JSONDecoder().raw_decode(text.split(f"const {name}=", 1)[1])[0] for name in ("catalog", "produceList")]


class Shelves(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Path(tmp.name)
        (self.site / "assets/products").mkdir(parents=True)
        self.page = (b'<body class="catalog-only counter-home"><div class="products" id="catalog-grid"></div>'
                     b'<noscript><p class="micro">Enable JavaScript.</p></noscript>')
        self.card = (DESIGN / "hass/templates" / sitegen.CATALOG_CARD).read_text(encoding="utf-8")

    def product(self, pid, category="pantry", **more):
        image = more.pop("image", f"assets/products/{pid}.webp")
        (self.site / image).write_bytes(pid.encode())
        return dict(id=pid, name=pid, brand="Maker", category=category, status="active", description="Tasty", image=image, **more)

    def digest(self, pid):
        return hashlib.sha256(pid.encode()).hexdigest()

    def build(self, products, **choices):
        market = {"opening": [], "produceOpening": [], "heldPictures": [], "shopPhotos": [], **choices}
        content = replace(load_and_validate(), products=products)
        page, script = sitegen._public_catalog(self.page, self.card, content, market, self.site)
        return page.decode("utf-8"), script, *_lists(script)

    def test_held_picture_is_words_only_until_its_bytes_change(self):
        products = [self.product("held"), self.product("shown"), self.product("owner", image="assets/products/photo-0123456789abcdef.jpg")]
        page, script, food, _ = self.build(products, heldPictures=[self.digest("held")], shopPhotos=[self.digest("shown")])
        self.assertEqual([r["id"] for r in food], ["shown", "owner", "held"])
        self.assertNotIn("image", food[2])
        self.assertNotIn("held.webp", page + script.decode())
        self.assertEqual([r["imageAlt"] for r in food[:2]], ["shown", "owner"])
        self.assertEqual(re.findall(r'data-product-id="([^"]+)"', page), ["shown", "owner", "held"])
        (self.site / products[0]["image"]).write_bytes(b"a better photo")
        content = replace(load_and_validate(), products=products)
        market = {"opening": [], "produceOpening": [], "heldPictures": [self.digest("held")], "shopPhotos": []}
        food = _lists(sitegen._public_catalog(self.page, self.card, content, market, self.site)[1])[0]
        self.assertEqual(food[0]["imageAlt"], "held (illustration)")

    def test_shelves_order_and_private_fields(self):
        products = [self.product("pear", "fruit"), self.product("kale", "vegetables"), self.product("photo-product-018", "vegetables"),
                    self.product("photo-product-008"), self.product("loaf", "bread"), self.product("gone", status_note="x"),
                    self.product("jam", sellingPrice="9.01", cost="4.44", stock=63427, available="yes", available_on="2026-12-25"),
                    self.product("new", addedOn="2026-12-27")]
        products[5]["status"] = "hidden"
        page, script, food, produce = self.build(products, opening=["photo-product-018"], produceOpening=["kale"])
        self.assertEqual([r["id"] for r in food], ["photo-product-018", "new", "jam"])
        self.assertEqual([r["id"] for r in produce], ["kale", "pear"])
        self.assertNotRegex(page + script.decode(), r"9\.01|4\.44|63427|sellingPrice|cost|stock|available|status_note")

    def test_choices_that_do_not_read_stop_the_build(self):
        root = self.site / "templates"
        (root / "home").mkdir(parents=True)
        self.assertIsNone(sitegen._market(root))
        for bad in ('{"opening": []}', '{"opening": "x", "produceOpening": [], "heldPictures": [], "shopPhotos": []}', "[]", "{",
                    '{"opening": [], "produceOpening": [], "heldPictures": [], "shopPhotos": [], "photos": {"../private": {"alt": "x", "height": 1, "shelf": ""}}}',
                    '{"opening": [], "produceOpening": [], "heldPictures": [], "shopPhotos": [], "withdrawHeld": "yes"}',
                    '{"opening": [], "produceOpening": [], "heldPictures": [], "shopPhotos": [], "keepNewsletter": 1}'):
            (root / sitegen.MARKET).write_text(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sitegen._market(root)


class Pages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.repo = Path(cls._tmp.name)
        content = load_and_validate()
        # The live shop shows the shelves and the visit part; its signup part is hidden.
        sections = [dict(id=i, shown=i in ("market", "visit")) for i in ("market", "our-way", "newsletter", "visit")]
        cls.content = replace(content, store={**content.store, "homeSections": sections})
        shutil.copytree(REPO_ROOT / "hass/templates", cls.repo / "hass/templates")
        images = {p["image"] for p in cls.content.active_products()}
        for rel in {*sitegen.PUBLISH_STATIC, *sitegen.PUBLISH_ASSETS, *images}:
            (cls.repo / "storefront-mockup" / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SITE_DIR / rel, cls.repo / "storefront-mockup" / rel)
        for source in (p for p in DESIGN.rglob("*") if p.is_file() and p.name != "README.md"):
            target = cls.repo / source.relative_to(DESIGN)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        special = dict(id="s1", title="Test pears", deal="Two for one", start="2026-12-28", end="2026-12-31")
        cls.files = sitegen.publish_files(cls.content, cls.repo, today=date(2026, 12, 28))
        store = {**cls.content.store, "specials": [special]}
        cls.deal = sitegen.publish_files(replace(cls.content, store=store), cls.repo, today=date(2026, 12, 28))["index.html"].decode()

    def test_every_page_has_the_one_menu_first_and_no_form(self):
        for rel in PAGES:
            page = self.files[rel].decode("utf-8")
            with self.subTest(rel=rel):
                self.assertRegex(page, r'<a class="skip-link"[^>]*>[^<]*</a>\s*<header class="market-header">')
                self.assertEqual(page.count("<header"), 1)
                self.assertEqual(re.findall(r'<form\b|mailto:|type="email"|class="topline"|GOOD FOOD\. CLOSE TO HOME', page), [])

    def test_every_script_and_style_link_carries_its_own_digest(self):
        for rel in PAGES:
            links = re.findall(rb'(?:href|src)="/?([\w.-]+\.(?:css|js))([^"]*)"', self.files[rel])
            self.assertTrue(links)
            for name, version in links:
                with self.subTest(rel=rel, name=name):
                    self.assertEqual(version, b"?v=" + hashlib.sha256(self.files[name.decode()]).hexdigest()[:16].encode())

    def test_every_shop_photo_a_page_names_is_published_without_camera_data(self):
        used = {m for rel in PAGES for m in re.findall(rb"/(assets/shop/[\w.-]+)", self.files[rel])}
        published = {rel.encode() for rel in self.files if rel.startswith("assets/shop/")}
        self.assertTrue(used)
        self.assertEqual(used, published)
        for rel in published:
            data = self.files[rel.decode()]
            self.assertEqual((data[:4], data[8:12]), (b"RIFF", b"WEBP"))
            self.assertFalse([tag for tag in (b"EXIF", b"XMP ", b"Exif", b"GPS", b"ICCP") if tag in data], rel)

    def test_an_unknown_shop_photo_stops_the_build(self):
        template = self.repo / "hass/templates/home/visit.html"
        kept = template.read_text(encoding="utf-8")
        self.addCleanup(template.write_text, kept, encoding="utf-8")
        marker = "<!-- shop-photo entrance -->"
        self.assertEqual(kept.count(marker), 1)
        for bad in ("<!-- shop-photo entrence -->", "<!-- shop-photo Entrance -->", "<!-- shop-photo entrance2 -->",
                    "<!--shop-photo entrance-->", "<!--  Shop-Photo  entrance -->", "<!-- shop-photo -->"):
            for page in (bad, marker + bad, bad + marker):
                template.write_text(kept.replace(marker, page), encoding="utf-8")
                with self.subTest(page=page), self.assertRaisesRegex(ValueError, "names a shop photo"):
                    sitegen.publish_files(self.content, self.repo, today=date(2026, 12, 28))
        template.write_text(kept, encoding="utf-8")  # a known photo, but no choices at all
        choices = self.repo / "hass/templates" / sitegen.MARKET
        self.addCleanup(choices.write_bytes, choices.read_bytes())
        choices.unlink()
        with self.assertRaisesRegex(ValueError, "names a shop photo"):
            sitegen.publish_files(self.content, self.repo, today=date(2026, 12, 28))

    def test_held_picture_files_leave_the_website_only_when_the_choices_say_so(self):
        choices = self.repo / "hass/templates" / sitegen.MARKET
        kept = choices.read_text(encoding="utf-8")
        self.addCleanup(choices.write_text, kept, encoding="utf-8")
        products = [p for p in self.content.active_products() if p["image"] != (self.content.store.get("homeImage") or {}).get("image")]
        picture = self.repo / "storefront-mockup" / products[0]["image"]
        original = picture.read_bytes()
        self.addCleanup(picture.write_bytes, original)
        held = {**json.loads(kept), "heldPictures": [hashlib.sha256(original).hexdigest()]}

        def files(**more):
            choices.write_text(json.dumps({**held, **more}), encoding="utf-8")
            return sitegen.publish_files(self.content, self.repo, today=date(2026, 12, 28))

        stays, gone = files(), files(withdrawHeld=True)
        same = {p["image"] for p in products if stays[p["image"]] == original}
        self.assertEqual(stays[products[0]["image"]], original)
        self.assertEqual(stays, {**gone, **dict.fromkeys(same, original)})  # nothing else changes, so no page or list named them
        self.assertEqual(stays.keys() - gone.keys(), same)
        self.assertFalse([rel for rel in same for data in gone.values() if rel.encode() in data])
        picture.write_bytes(b"a better photo")
        self.assertEqual(files(withdrawHeld=True)[products[0]["image"]], b"a better photo")

    def test_newsletter_page_stays_as_published_only_when_the_choices_say_so(self):
        choices = self.repo / "hass/templates" / sitegen.MARKET
        kept = choices.read_text(encoding="utf-8")
        self.addCleanup(choices.write_text, kept, encoding="utf-8")

        def files(text):
            choices.write_text(text, encoding="utf-8")
            return sitegen.publish_files(self.content, self.repo, today=date(2026, 12, 28))

        page = "newsletter/index.html"
        before = sitegen._newsletter_page(self.content, self.repo / "hass/templates", date(2026, 12, 28))
        stays = files(json.dumps({**json.loads(kept), "keepNewsletter": True}))
        self.assertEqual(stays[page], before)
        self.assertNotIn(b"?v=", stays[page])
        self.assertEqual({**stays, page: self.files[page]}, self.files)  # every other file is the same
        opt_in = self.repo / "hass/templates" / sitegen.ADDRESS_FILE
        self.addCleanup(opt_in.unlink, missing_ok=True)
        opt_in.write_text(sitegen.ADDRESS, encoding="utf-8")
        both = files(json.dumps({**json.loads(kept), "keepNewsletter": True}))
        self.assertEqual(both[page], before)  # the address goes on every other page; the site map still names this one
        self.assertIn(b'rel="canonical"', both["hike/index.html"])
        self.assertIn(b"<loc>https://www.avoshack.com/newsletter/</loc>", both["sitemap.xml"])
        opt_in.unlink()
        self.assertEqual(files(json.dumps({**json.loads(kept), "keepNewsletter": False})), self.files)

    def test_active_deal_sits_between_the_welcome_and_the_shelves(self):
        self.assertNotIn("weekly-specials", self.files["index.html"].decode())
        places = [self.deal.index(mark) for mark in ('class="welcome-hero"', 'class="weekly-specials"', 'id="market"')]
        self.assertEqual(places, sorted(places))

    def test_the_card_layout_is_released_not_pending(self):
        # A pending layout makes the live writer refuse every product change (publish_live._pending_counter).
        self.assertEqual(sitegen.counter_card_layout(self.repo / "storefront-mockup"), {})

    def with_address(self, content=None, text=sitegen.ADDRESS + "\n"):
        opt_in = self.repo / "hass/templates" / sitegen.ADDRESS_FILE
        self.addCleanup(opt_in.unlink, missing_ok=True)
        opt_in.write_text(text, encoding="utf-8")
        return sitegen.publish_files(content or self.content, self.repo, today=date(2026, 12, 28))

    def test_the_address_adds_its_own_files_and_one_line_per_page_and_nothing_else(self):
        files, own = self.with_address(), "https://www.avoshack.com/"
        old = {f"{path}/index.html" for path in ("hours", "about", "inventory", "gallery", "coming-soon")}
        self.assertEqual(files.keys() - self.files.keys(), old | {"sitemap.xml"})
        want = {"index.html": own, "hike/index.html": own + "hike/", "newsletter/index.html": own + "newsletter/"}
        for rel, before in self.files.items():  # so taking the file away again restores the site, and an older release rebuilds
            line = f'<link rel="canonical" href="{want[rel]}">'.encode() if rel in want else b""
            self.assertEqual((files[rel].replace(line, b"", 1), files[rel].count(b'rel="canonical"')), (before, bool(line)), rel)
        tree = ElementTree.fromstring(files["sitemap.xml"])
        self.assertCountEqual([loc.text for loc in tree.iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")], want.values())
        changed = [rel for rel in files if files[rel] != self.files.get(rel)]
        self.assertLessEqual(len(changed), 10)  # publish_live.PROOF_FILES: more would leave the release open until a person resolves it

    def test_every_old_path_leads_to_a_place_the_home_page_has(self):
        files = self.with_address()
        home = files["index.html"].decode("utf-8")
        for path in sitegen.OLD_PATHS:
            page = files[f"{path}/index.html"].decode("utf-8")
            with self.subTest(path=path):
                [target] = re.findall(r'<meta http-equiv="refresh" content="0; url=/(?:#([\w-]+))?">', page)
                self.assertIn(f'<a href="/{"#" + target if target else ""}">', page)  # for a browser that does not forward
                self.assertEqual(home.count(f'id="{target}"'), 1 if target else 0)
                self.assertNotIn("noindex", page)

    def test_a_page_the_shop_shows_wins_over_the_old_path(self):
        about = dict(shown=True, title="About us", intro="", paragraphs=["We sell good food."])
        files = self.with_address(replace(self.content, store={**self.content.store, "pageAbout": about}))
        self.assertIn(b"We sell good food.", files["about/index.html"])
        self.assertNotIn(b'http-equiv="refresh"', files["about/index.html"])
        self.assertIn(b"<loc>https://www.avoshack.com/about/</loc>", files["sitemap.xml"])

    def test_another_address_or_an_unclear_page_stops_the_build(self):
        for bad in ("", "https://avoshack.com", "https://theavocadoman.com", sitegen.ADDRESS + "/", sitegen.ADDRESS + "\n" + sitegen.ADDRESS):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "address file"):
                self.with_address(text=bad)
        template = self.repo / "hass/templates/index.html"
        kept = template.read_text(encoding="utf-8")
        self.addCleanup(template.write_text, kept, encoding="utf-8")
        template.write_text(kept.replace("</head>", '<link rel="canonical" href="https://elsewhere.example/">\n</head>'), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "cannot place the address in index.html"):
            self.with_address()

    def test_newsletter_keeps_the_anchors_the_letter_writer_uses(self):
        page = self.files["newsletter/index.html"].decode("utf-8")
        for mark in ('<article class="newsletter-letter" id="letter"', 'class="letter-body"', 'id="subscribe"'):
            self.assertEqual(page.count(mark), 1, mark)


if __name__ == "__main__":
    unittest.main()
