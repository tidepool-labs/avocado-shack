"""Foods the website leaves out because they have no picture: what Hass says about them."""
import unittest
from unittest import mock

from hass.tests import test_simple_brain as simple

FOOD = "photo-product-011"


class FoodsWithoutPicture(unittest.TestCase):
    chat, say = simple.Simple.chat, simple.Simple.say

    def test_a_food_without_a_picture_is_not_called_visible(self):
        chat, brain = self.chat(simple.MILK, simple.act(playbook="change_price", product=FOOD, price="3.00"))
        with mock.patch("hass.sitegen.without_picture", return_value=({FOOD}, set())):
            self.say(chat, simple.TWO, simple.base.JAR)
            result, (line,) = self.say(
                chat, "I just bought 37 of these at a dollar each and will sell them at three dollars", simple.base.BAG)
        self.assertEqual(result, "simple-reply", line)
        self.assertIn("Sweet Hickory BBQ sauce has no picture yet, so the website does not show it", line)
        self.assertIn('"new photo for Sweet Hickory BBQ sauce"', line)
        marked = [p["id"] for p in brain.calls[-1][0]["shop"]["products"] if "not_on_website" in p]
        self.assertEqual(marked, [FOOD])

    def test_a_food_whose_picture_cannot_be_read_is_called_neither_visible_nor_hidden(self):
        chat, brain = self.chat(simple.MILK, simple.act(playbook="change_price", product=FOOD, price="3.00"))
        with mock.patch("hass.sitegen.without_picture", return_value=(set(), {FOOD})):
            self.assertEqual(self.say(chat, simple.TWO, simple.base.JAR)[0], "proposed")
            result, (line,) = self.say(
                chat, "I just bought 37 of these at a dollar each and will sell them at three dollars", simple.base.BAG)
        self.assertEqual(result, "simple-reply", line)
        self.assertIn("I can't tell right now whether the website shows Sweet Hickory BBQ sauce", line)
        self.assertNotIn("already on the site", line)
        rows = [p for p in brain.calls[-1][0]["shop"]["products"] if {"website_unknown", "not_on_website"} & p.keys()]
        self.assertEqual([(p["id"], "website_unknown" in p) for p in rows], [(FOOD, True)])


if __name__ == "__main__":
    unittest.main()
