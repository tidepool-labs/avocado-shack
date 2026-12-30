"""Run the private preview's eligibility and rotation contracts in ordinary CI."""

import importlib.util
import io
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest

from PIL import Image
from hass import shack_r5, shelf


SOURCE = Path(__file__).resolve().parents[1] / "storefront-designs/shack-r5"
SPEC = importlib.util.spec_from_file_location("shack_r5", SOURCE / "build.py")
r5 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(r5)


class ShackDisplayTests(unittest.TestCase):
    def test_preview_rotation(self):
        result = subprocess.run(["node", "--test", str(SOURCE / "display.test.cjs")],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_undo_feed_clears_both_open_display_views(self):
        result = subprocess.run(['node', str(SOURCE / 'display-undo.cjs')], input=shack_r5.cleared_display(),
                                capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode())

    def test_manifest_uses_the_same_photo_gate_for_products_and_linked_offers(self):
        image = Image.new("RGBA", (600, 600))
        image.paste("#123456", (150, 50, 450, 550))
        payload = io.BytesIO()
        image.save(payload, format="WEBP", lossless=True)
        product = dict(id="photo-product-013", name="Original hot sauce", brand="Cayucos",
                       category="pantry", producerKey="Cayucos")
        other = {**product, "id": "photo-product-019", "name": "Unreviewed juice"}
        deal = dict(id="offer", product=product["id"], order=0, title="Hot sauce",
                    deal="2 for $7.50", start="2026-12-29", end="2027-01-03")
        unreviewed = {**deal, "id": "unreviewed", "product": other["id"], "title": "Unreviewed juice"}
        content = SimpleNamespace(active_products=lambda: [product, other],
                                  store={"specials": [deal, unreviewed]})
        sitegen = SimpleNamespace(_visible_makers=lambda _: {"Cayucos": {"place": "Cayucos, California"}})
        approved = "cbd9c3c8009a9050"
        picture = f"assets/shelf/{approved}-960.webp"

        def build(digest, cutout):
            wares = [{"id": item["id"], "at": f"/food/{item['id']}/",
                      "picture": f"assets/shelf/{digest}-480.webp"} for item in [product, other]]
            published = {"wares.js": ("const wares=" + json.dumps(wares)).encode()}
            published.update({item["at"][1:] + "index.html": b"detail" for item in wares})
            if cutout:
                published[picture] = cutout
            return r5.manifest(content, published, {}, shelf, sitegen)

        good = build(approved, payload.getvalue())
        self.assertEqual(set(good["products"]), {product["id"]})
        self.assertEqual([entry["product"] for entry in good["specials"]], [product["id"]])
        self.assertEqual(good["specials"][0]["deal"], deal["deal"])
        static = r5.static_cards(good, "home", shelf.esc)
        self.assertIn(product["name"], static)
        self.assertNotIn(deal["deal"], static)
        self.assertNotIn(unreviewed["title"], static)

        for digest, cutout in ((approved, None), ("0000000000000000", payload.getvalue())):
            with self.subTest(digest=digest, cutout=bool(cutout)):
                blocked = build(digest, cutout)
                self.assertEqual(blocked["products"], {})
                self.assertEqual(blocked["specials"], [])


if __name__ == "__main__":
    unittest.main()
