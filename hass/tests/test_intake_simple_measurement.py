"""Synthetic listing copy only: no photo read, editor, approval or apply."""
import unittest
from types import SimpleNamespace

from hass import voice
from hass.content_model import TEXT_LIMITS
from hass.skills import intake_simple as simple


def draft(owner="", label="", size="2 oz", confirmed=True, **details):
    return {
        "name": "Pear Mix", "description": owner,
        "intake": {"photo_confirmed": confirmed, "photo_details": {"size": size, "description": label, **details}},
    }


def proposed(slots):
    op, = simple.plan(slots, SimpleNamespace(makers={}))
    assert op["op"] == "product.add"
    return op["args"]["description"]


class IntakeMeasurements(unittest.TestCase):
    def test_keep_measurements_in_owner_and_label_copy(self):
        for instruction, size in (
            ("Mix into 12 oz water", "2 oz"),
            ("Dissolve in 250 ml water", "50 ml"),
            ("Mix with 1.2 oz milk", "2 oz"),
            ("1.2 oz", "2 oz"),
            ("Mix with .2 OZ milk", "2 oz"),
            ("Mix into 1/2 oz water", "2 oz"),
            ("Add 1 1/2 OZ water", "2 oz"),
            ("Mix with 1⁄2 oz milk", "2 oz"),
            ("Mix with ½ oz milk", "oz"),
            ("Use a 2 oz-equivalent scoop", "2 oz"),
            ("Pour into a 2 lbbox", "2 lb"),
            ("Mix with 2 oz water", "2 oz"),
            ("2 oz. water is enough", "2 oz"),
        ):
            for source in ("owner", "label"):
                with self.subTest(instruction=instruction, size=size, source=source):
                    expected = f"{instruction}. {size}."
                    row = draft(owner=expected if source == "owner" else "",
                                label=expected if source == "label" else "", size=size)
                    slots = simple.fill(row, [])
                    self.assertEqual(slots["description"], expected)
                    self.assertEqual(proposed(slots), expected)
                    for card_slots in (slots, {**draft(size=size), "description": expected}):
                        card = simple.preview(card_slots).splitlines()
                        self.assertIn("Description: " + voice.quote(instruction + "."), card)
                        self.assertIn("Size: " + voice.quote(size), card)

    def test_deduplicates_standalone_size_only(self):
        for size in ("2 oz", "1 lb", "4 fl. oz. (118 mL)"):
            with self.subTest(size=size):
                slots = simple.fill(draft(owner=f"{size.upper()}. Pear drink.",
                                          label=f"Chill first. {size}. Serve cold.", size=size), [])
                self.assertEqual(proposed(slots), f"Pear drink. Chill first. Serve cold. {size}.")
                card = simple.preview({**slots, "description": f"{size.upper()}. Pear drink. {size}. {size}."})
                self.assertEqual(card.casefold().count(size.casefold()), 1)
                self.assertIn("Description: " + voice.quote("Pear drink."), card)

    def test_photo_package_sentence_does_not_repeat_the_size(self):
        slots = simple.fill(draft(label="Glue comes in a tall, rectangular 2 oz container."), [])
        self.assertEqual(proposed(slots), "Glue comes in a tall, rectangular container. 2 oz.")
        for label in ("It comes in a 12 oz bottle.", "It comes in a 1 1/2 oz jar.",
                      "Pour into a 2 oz bottle."):
            with self.subTest(label=label):
                self.assertEqual(proposed(simple.fill(draft(label=label), [])), label + " 2 oz.")
        typed = "It comes in a 2 oz bottle."
        self.assertEqual(proposed(simple.fill(draft(owner=typed), [])), typed + " 2 oz.")

    def test_budget_keeps_whole_instruction_and_leaves_off_overflow(self):
        limit = TEXT_LIMITS["product"]["description"]
        instruction = "Mix into 12 oz water."
        owner = "x" * (limit - len(instruction) - 1) + " " + instruction
        slots = simple.fill(draft(owner=owner), [])
        self.assertEqual(proposed(slots), owner)
        self.assertEqual(slots["intake"]["left_off_label"], ["2 oz."])

    def test_photo_and_claim_rejections_stay_rejected(self):
        owner = "Mix into 12 oz water."
        row = draft(owner=owner, label="Chill first.", confirmed=False, features=["Tart"])
        slots = simple.fill(row, [])
        self.assertEqual(proposed(slots), owner)
        self.assertNotIn("Size:", simple.preview(slots))
        self.assertNotIn("Features:", simple.preview(slots))
        row = draft(owner=owner, printed_claims=["Cures colds"], features=["Tart"])
        row["intake"]["photo_claim_answers"] = {"0": False}
        slots = simple.fill(row, [])
        self.assertIn(owner, proposed(slots))
        self.assertNotIn("Cures colds", slots["description"])
        self.assertIn("Features: " + voice.quote("Tart"), simple.preview(slots))

    def test_protected_or_unsafe_copy_still_screened(self):
        slots = simple.fill(draft(owner="Mix into 12 oz water. Cures colds."), [])
        self.assertEqual(proposed(slots), "Mix into 12 oz water. 2 oz.")
        self.assertIn("Cures colds.", slots["intake"]["dropped_claims"])
        with self.assertRaisesRegex(ValueError, "wording"):
            proposed(simple.fill(draft(owner="Mix into <12 oz> water."), []))
