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
            "sell $9 per pound or per bag please", "sell $9 per lb plus a bag", "sell $9 a jar today",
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

    def test_unparsed_purchase_basis_does_not_conflict_with_clear_sale(self):
        for purchase, price in (("my cost is $20 a case", "5"), ("they cost me $20 a case", "5"),
                                ("we pay $20 a case", "5"), ("got 3 cases for $20 a case", "5"),
                                ("got them for $12 a dozen", "2"), ("got them for $20 per pound", "5"),
                                ("my cost: $20 a case", "5"), ("we're paying $20 a case", "5"),
                                ("they were $20 a case from the farm", "5"), ("quoted $20 a case", "5"),
                                ("we paid about $20 a case", "5"), ("our cost is about $20 a case", "5"),
                                ("our purchase price was $20 a case", "5")):
            for sale in (f"sell ${price} each", f"${price} each"):
                for clauses in ((purchase, sale), (sale, purchase)):
                    caption = "; ".join(("Add pear syrup", *clauses))
                    with self.subTest(clauses=clauses):
                        remainder, facts = intake.caption_answers(caption, require_consistent=True)
                        self.assertEqual(facts, {"price": f"{price}.00", "sold_by": "item"})
                        self.assertEqual(intake.without_unresolved_finance(remainder), "Add pear syrup")
                        listing = {"intake": {"price": f"{price}.00", "sold_by": "item"}}
                        expected = (route.PRICE_CHECK, True) if "about" in purchase else None
                        self.assertEqual(route.check_listing(listing, caption, latest=caption), expected)
                        self.assertEqual(route._typed_listing_numbers(caption.replace(" each", " per kg"), {}), {})

    def test_contextual_purchase_keeps_other_clear_sale_forms(self):
        for sale, unit in (("five dollars each", "item"), ("$5 a pound", "pound"), ("$5", "item"),
                           ("our price $5 each", "item"), ("the price is $5 each", "item"),
                           ("pear syrup $5 each", "item")):
            for clauses in (("we're paying $20 a case", sale), (sale, "my cost: $20 a case")):
                caption = "; ".join(clauses)
                with self.subTest(clauses=clauses):
                    listing = {"intake": {"price": "5.00", "sold_by": unit}}
                    self.assertIsNone(route.check_listing(listing, caption, latest=caption))
                    # Even if the reader mistakes the private rate for the sale,
                    # the amount in the separate, clear sale clause wins.
                    numbers = {"price_cents": 2000, "cost_cents": None, "quantity": None}
                    for extracted in (numbers, {"photo_fields": numbers}):
                        remainder, facts = intake.caption_answers(caption, extracted)
                        self.assertEqual(facts.get("price"), "5.00")
                        self.assertEqual(facts.get("sold_by", "item"), unit)
                        self.assertNotIn("$20", intake.without_unresolved_finance(remainder))

    def test_regular_photo_keeps_reader_and_label_preview_path(self):
        caption = "pear syrup $5"
        numbers = {"price_cents": 500, "cost_cents": None, "quantity": None}
        self.assertEqual(intake.caption_answers(caption, {"photo_fields": None}), (caption, {}))
        self.assertEqual(intake.caption_answers(caption, {"photo_fields": numbers}), ("", {"price": "5.00"}))
        self.assertEqual(route._typed_listing_numbers(caption, {}), {"price": "5.00", "unit": "each"})

    def test_contextual_rate_cannot_supply_a_sale_price(self):
        caption = "Add pear syrup; they were $20 a case from the farm"
        numbers = {"price_cents": 2000, "cost_cents": None, "quantity": None}
        self.assertNotIn("price", intake.caption_answers(caption, numbers)[1])
        self.assertEqual(intake.caption_answers(caption, require_consistent=True), (caption, None))
        self.assertEqual(route._typed_listing_numbers(caption, {}), {})
        for rate in ("$9 per crate retail", "sell $9 per kg", "$9 per dozen", "my price was $20 a case",
                     "our asking price is $9 per dozen", "the price is $9 per dozen",
                     "asking $9 per dozen", "charging $9 a dozen"):
            for sales in ((rate, "sell $5 each"), ("sell $5 each", rate)):
                with self.subTest(sales=sales):
                    mixed = "; ".join(("Add pear syrup", *sales))
                    self.assertEqual(intake.caption_answers(mixed, require_consistent=True), (mixed, None))
                    listing = {"intake": {"price": "5.00", "sold_by": "item"}}
                    self.assertEqual(route.check_listing(listing, mixed, latest=mixed), (route.CAPTION_CHECK, True))

    def test_supported_basis_can_precede_ordinary_words(self):
        for phrase in ("per pound please", "a pound today", "/lb this morning"):
            caption = f"Add pears; sell $5 {phrase}; Orchard pears"
            with self.subTest(phrase=phrase):
                self.assertEqual(route._typed_listing_numbers(caption, {}), {"price": "5.00", "unit": "lb"})
                self.assertEqual(route._typed_listing_numbers(caption, {"unit": "each"}), {})
                self.assertEqual(intake.caption_answers(caption)[0], "Add pears; Orchard pears")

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
