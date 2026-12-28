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

from hass import publish_live, sitegen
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
                    '{"opening": [], "produceOpening": [], "heldPictures": [], "shopPhotos": [], "withdrawHeld": "yes"}'):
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

    def test_active_deal_sits_between_the_welcome_and_the_shelves(self):
        self.assertNotIn("weekly-specials", self.files["index.html"].decode())
        places = [self.deal.index(mark) for mark in ('class="welcome-hero"', 'class="weekly-specials"', 'id="market"')]
        self.assertEqual(places, sorted(places))

    def test_the_card_layout_is_released_not_pending(self):
        # A pending layout makes the live writer refuse every product change (publish_live._pending_counter).
        self.assertEqual(sitegen.counter_card_layout(self.repo / "storefront-mockup"), {})

    def test_newsletter_keeps_the_anchors_the_letter_writer_uses(self):
        page = self.files["newsletter/index.html"].decode("utf-8")
        for mark in ('<article class="newsletter-letter" id="letter"', 'class="letter-body"', 'id="subscribe"'):
            self.assertEqual(page.count(mark), 1, mark)

    def test_one_file_opens_the_forms_and_without_it_the_pages_are_as_approved(self):
        switch = self.repo / "hass/templates" / sitegen.CLUB
        self.addCleanup(switch.unlink, missing_ok=True)

        def build(text):
            switch.write_text(text, encoding="utf-8")
            return sitegen.publish_files(self.content, self.repo, today=date(2026, 12, 28))

        for rel in PAGES:
            self.assertNotIn("club-news", self.files[rel].decode())
            self.assertNotIn("club-hikes", self.files[rel].decode())
        def text(*forms):
            return json.dumps({"service": sitegen.CLUB_SERVICE, "forms": forms})

        opened = build(text("news", "hikes"))
        self.assertEqual({rel for rel in opened if re.search(rb"<form\b", opened[rel]) and rel.endswith(".html")}, {"newsletter/index.html", "hike/index.html"})
        for rel, form in (("newsletter/index.html", "community-newsletter"), ("hike/index.html", "hike-updates")):
            page = opened[rel].decode()
            with self.subTest(rel=rel):
                self.assertEqual([page.count(x) for x in (f'<form id="{form}">', f"connect-src 'self' {sitegen.CLUB_SERVICE};", f'<meta name="club-service" content="{sitegen.CLUB_SERVICE}">', "/community.js?v=", sitegen.NO_CLUB_SERVICE_MARKER)], [1, 1, 1, 1, 0])
        self.assertIn('href="#newsletter"', opened["newsletter/index.html"].decode())   # the form is below a long letter
        self.assertNotIn('href="#newsletter"', self.files["newsletter/index.html"].decode())
        self.assertEqual(({rel for rel in PAGES if sitegen._CLUB_OPEN.encode() in opened[rel]}, {rel for rel in PAGES if b"club-open" in self.files[rel]}), (set(PAGES), set()))
        self.assertEqual({rel for rel in opened if opened[rel] != self.files.get(rel)}, set(PAGES))   # the pages only
        # Hass's own screen: an address in these pages would stop every release, also with the forms closed.
        self.assertEqual(publish_live.baseline_privacy(self.files, self.files, ""), [])
        self.assertEqual(publish_live.privacy(opened, self.files, ""), [])
        self.assertEqual(publish_live.baseline_privacy({rel: data for rel, data in opened.items() if rel != sitegen.NEWSLETTER_PAGE}, {}, ""), [])
        hikes = self.repo / "hass/templates/hike/index.html"
        kept = hikes.read_bytes()
        hikes.write_bytes(kept.replace(b"<!-- club-hikes -->\n", b""))
        for forms in (("hikes",), ("news", "hikes")):
            with self.assertRaisesRegex(ValueError, "no place"):   # a form that was asked for and isn't there is a mistake
                build(text(*forms))
        hikes.write_bytes(kept)
        # The hiking club doesn't wait for the letter: its page opens alone, and the newsletter page stays byte for byte, also one without our markers.
        alone = build(text("hikes"))
        self.assertEqual((alone["newsletter/index.html"], alone["hike/index.html"]), (self.files["newsletter/index.html"], opened["hike/index.html"]))
        self.assertEqual({rel for rel in PAGES if sitegen._CLUB_OPEN.encode() in alone[rel]}, set(PAGES) - {"newsletter/index.html"})
        self.assertEqual(publish_live.baseline_privacy(alone, self.files, ""), [])
        letter = self.repo / "hass/templates/newsletter/index.html"
        kept = letter.read_bytes()
        letter.write_bytes(re.sub(rb"<!-- club-\w+ -->\n", b"", kept))
        self.assertEqual(build(text("hikes")), alone)
        letter.write_bytes(kept)
        self.assertEqual(build(text("news"))["hike/index.html"], self.files["hike/index.html"])
        # Nobody may be asked for an address without the words that say what is kept, and no other address may get it.
        for bad in ("{}", "[]", '{"service": "https://club.avoshack.com"}', text(), text("top"), text("news", "news"), text("hikes").replace(".com", ".com.evil.example"), text("hikes").replace("{", '{"x": 1, ', 1), "{"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                build(bad)
        script = self.repo / "storefront-mockup/script.js"
        self.addCleanup(script.write_bytes, script.read_bytes())
        script.write_bytes(script.read_bytes().replace(b'meta[name="club-open"]', b""))
        with self.assertRaisesRegex(ValueError, "privacy words"):
            build(text("hikes"))

    def test_the_privacy_words_and_the_club_service_name_the_same_terms(self):
        words, worker = (DESIGN / "storefront-mockup/script.js").read_text("utf-8"), (REPO_ROOT / "deploy/club-worker/worker.mjs").read_text("utf-8")
        dialog = (DESIGN / "storefront-mockup/community.js").read_text("utf-8")
        asked, hike = re.search(r"KEEP = \{ asked: (\d+), hike: (\d+) \}", worker).groups()
        self.assertIn(f"If you never confirm, we delete it after {asked} days.", words)
        self.assertNotIn("everything deleted, use the link", words)   # no link deletes both the news and a place
        self.assertNotIn("LATEST", worker)   # no second, longer term beside these two
        self.assertIn(f"{hike} days after the hike", words)
        self.assertIn(f"{hike} days after the hike", dialog)
        shops = json.loads(re.search(r'"SHOPS": (\[.*?\])', (REPO_ROOT / "deploy/club-worker/wrangler.jsonc").read_text("utf-8"))[1])
        self.assertIn(publish_live.URL, shops)   # the page Hass publishes may use the forms


if __name__ == "__main__":
    unittest.main()
