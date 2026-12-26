"""Read-only till answers must not invent how an incomplete price rings up."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import Mock

from hass import voice
from hass.clover.mapper import parse_item
from hass.clover.reads import Snapshot
from hass.simple import till_look

NOW = datetime(2026, 12, 26, 19, tzinfo=timezone.utc)
NO_AMOUNT = "I can't confirm the price because the till is missing the amount"
NO_UNIT = "I can't confirm how it rings up because the till is missing the unit"


def pear(name="Pears", item_id="FAKE1", /, **fields):
    return parse_item(dict(id=item_id, name=name, **fields))


def desk_for(*items, at=NOW):
    snapshot = Snapshot(items, at)
    return Mock(_snapshot=Mock(return_value=(snapshot, True)), one_now=Mock(return_value=(snapshot, True)))


def answer(desk, name="Pears", question="price"):
    return voice.plain(till_look.answer(desk, question, name, [], NOW))


class TillPriceAnswer(unittest.TestCase):
    def test_incomplete_single_price_does_not_guess(self):
        for fields, expected in (
            (dict(priceType="PER_UNIT", price=420), NO_UNIT),
            (dict(priceType="PER_UNIT", price=420, unitName="   "), NO_UNIT),
            (dict(priceType="FIXED"), NO_AMOUNT),
            (dict(priceType="PER_UNIT", unitName="lb"), NO_AMOUNT),
        ):
            with self.subTest(fields=fields):
                desk = desk_for(pear(**fields))
                self.assertEqual(answer(desk), f"Pears: {expected}.")
                desk.one_now.assert_called_once()

    def test_complete_prices_keep_their_basis_even_for_cached_fixed_items(self):
        for item, expected in (
            (replace(pear(priceType="FIXED", price=420), selling_known=False), "$4.20 each on the till"),
            (pear(priceType="PER_UNIT", price=420, unitName="lb"), "$4.20 per lb on the till"),
            (pear(priceType="VARIABLE"), "no fixed price, it is typed at the register"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(answer(desk_for(item)), f"Pears: {expected}.")

    def test_multiple_matches_keep_labels_and_do_not_guess_missing_prices(self):
        desk = desk_for(
            pear("Red Pears", "FAKE1", priceType="PER_UNIT", price=420, hidden=True),
            pear("Gold Pears", "FAKE2", priceType="FIXED", hidden=True),
            pear("Green Pears", "FAKE3", priceType="FIXED", price=300, hidden=True),
            at=NOW - timedelta(hours=2),
        )
        reply = answer(desk)
        self.assertIn(
            f"Gold Pears: {NO_AMOUNT} (hidden on the till); Green Pears: $3.00 each on the till (hidden on the till); "
            f"Red Pears: {NO_UNIT} (hidden on the till).",
            reply,
        )
        self.assertIn("(till count as of ", reply)
        desk.one_now.assert_not_called()

    def test_refreshed_item_keeps_name_warning_and_stock_reply(self):
        saved = pear(priceType="FIXED", price=420)
        refreshed = pear("Red Pears", priceType="PER_UNIT", price=420, itemStock={"quantity": 7})
        desk = desk_for(saved)
        desk.one_now.return_value = (Snapshot((refreshed,), NOW), True)
        prefix = "The till changed that item: it is now Red Pears, no SKU. Red Pears: "
        self.assertEqual(answer(desk), prefix + NO_UNIT + ".")
        self.assertEqual(answer(desk, question="how_many"), prefix + "7 in the till.")
