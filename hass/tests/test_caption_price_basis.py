"""An unsupported caption sale basis must not become an each or per-lb draft."""
import unittest

from hass.simple import route
from hass.skills import item_intake as intake


class CaptionPriceBasis(unittest.TestCase):
    def test_unsupported_explicit_sale_basis_leaves_no_automatic_price(self):
        for sale in (
            "SELL $9 PER KG", "sell $9/oz", "price $9 per dozen", "sell $9 per bag",
            "sell $9 a bundle", "sell $9 per liter", "sell $9 per litre", "sell $9 a kilo",
            "sell $9 per tote", "$9 per crate retail", "sell nine dollars per kg", "sell $9 KG",
            "sell $9 for the pair", "sell $9 per lb or per bag", "sell $9 per lb each",
            "sell $9 per 2 pounds", "sell $9 each or per bag", "sell $9 per kg instead",
        ):
            caption = f"Add pear syrup; {sale}; Small batch"
            with self.subTest(sale=sale):
                remainder, facts = intake.caption_answers(caption)
                self.assertEqual(facts, {})
                self.assertEqual(intake.without_unresolved_finance(remainder), "Add pear syrup; Small batch")
                self.assertEqual(intake.caption_answers(caption, require_consistent=True), (caption, None))
                self.assertEqual(route._typed_listing_numbers(caption, {}), {})

    def test_unsupported_sale_keeps_purchase_private_and_refuses_model_price(self):
        caption = "Add pear syrup; BOUGHT 6 AT $2 EACH AND SELL $9 PER KG; Small batch"
        purchase = {"qty": 6, "qty_unit": "each", "cost": "2.00"}
        numbers = {"price_cents": 900, "cost_cents": None, "quantity": None}
        for extracted in (None, numbers, {"photo_fields": numbers}):
            with self.subTest(extracted=extracted):
                remainder, facts = intake.caption_answers(caption, extracted)
                self.assertEqual(facts, purchase)
                self.assertEqual(intake.without_unresolved_finance(remainder), "Add pear syrup; Small batch")
        for unit, sold_by in (("each", "item"), ("lb", "pound")):
            with self.subTest(unit=unit):
                self.assertEqual(route._typed_listing_numbers(caption, {"price": "9.00", "unit": unit}), {})
                listing = {"intake": {"price": "9.00", "sold_by": sold_by}}
                self.assertEqual(route.check_listing(listing, caption, latest=caption), (route.CAPTION_CHECK, True))

    def test_implicit_sale_suffix_cannot_supply_a_default_price(self):
        for caption in ("Add pear syrup $9/KG; Small batch", "Add pear syrup; $9 per dozen; Small batch"):
            with self.subTest(caption=caption):
                self.assertEqual(intake.caption_answers(caption)[1], {})
                self.assertEqual(route._typed_listing_numbers(caption, {}), {})

    def test_supported_sale_and_purchase_bases_stay_separate(self):
        for suffix, unit in (("", "each"), (" EACH", "each"), (" per item", "each"), (" apiece", "each"),
                             (" a piece", "each"), (" per lb", "lb"), (" per pound", "lb"), ("/LB", "lb")):
            with self.subTest(suffix=suffix):
                caption = f"Add pear syrup; BOUGHT 6 AT $2 EACH; SELL $9{suffix}; Small batch"
                self.assertEqual(route._typed_listing_numbers(caption, {}),
                                 {"price": "9.00", "unit": unit, "cost": "2.00", "qty": 6})
                self.assertEqual(intake.caption_answers(caption)[0], "Add pear syrup; Small batch")
        self.assertEqual(route._typed_listing_numbers("Add pear syrup; paid $2 per lb; sell $9", {}),
                         {"price": "9.00", "unit": "each", "cost": "2.00"})
        self.assertEqual(route._purchase_facts("purchased 6 for $2 each"), {"qty": 6, "cost": "2.00"})

    def test_clear_price_corrections_keep_the_existing_draft_path(self):
        for caption, sold_by in (("Sell these for $5 each instead", "item"),
                                 ("Sell these for 5 each instead", "item"),
                                 ("Sell for $5 per pound instead", "pound")):
            with self.subTest(caption=caption):
                self.assertIsNotNone(intake.caption_answers(caption, require_consistent=True)[1])
                listing = {"intake": {"price": "5.00", "sold_by": sold_by}}
                self.assertIsNone(route.check_listing(listing, caption, latest=caption))

    def test_basket_literal_copy_and_conflict_safeguards(self):
        basket = "Add pear syrup; price $9 per basket"
        self.assertEqual(intake.caption_answers(basket), ("Add pear syrup", {"price": "9.00", "price_unit": "basket"}))
        self.assertEqual(route._typed_listing_numbers(basket, {}), {})
        for caption in ("description: sell $9 per kg", "add: 2 oz bags"):
            with self.subTest(caption=caption):
                self.assertEqual(intake.caption_answers(caption), (caption, {}))
        for caption in ("sell $9 or $10", "sell $9 each; sell $10 each", "sell $9 per kg; sell $9 each"):
            with self.subTest(caption=caption):
                self.assertNotIn("price", intake.caption_answers(caption)[1])
                self.assertEqual(route._typed_listing_numbers(caption, {}), {})
