"""The writer's item template alone opts into the public shelf build."""

import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from datetime import date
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
        self.write(self.templates / shelf.ITEM, b'<html><head><meta charset="utf-8"><title>[[item.title]]</title>'
                   b'</head><body>[[item.stage]]<h1>[[item.title]]</h1>{{store.addressLine}}</body></html>')
        for rel in sitegen.SHELF_ASSETS:
            self.write(self.site / rel, b"shelf fixture")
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
