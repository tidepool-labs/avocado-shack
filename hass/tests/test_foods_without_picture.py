"""Foods the website leaves out because they have no picture: what Hass says about them."""
import unittest
from unittest import mock

from hass.tests import test_simple_brain as simple

FOOD = "photo-product-011"


class FoodsWithoutPicture(unittest.TestCase):
    chat, say = simple.Simple.chat, simple.Simple.say

    def test_a_food_without_a_picture_is_not_called_visible(self):
        chat, brain = self.chat(simple.MILK, simple.act(playbook="change_price", product=FOOD, price="3.00"))
        with mock.patch("hass.sitegen.off_shelf", return_value={FOOD: "picture"}):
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
        with mock.patch("hass.sitegen.off_shelf", return_value={FOOD: "unknown"}):
            self.assertEqual(self.say(chat, simple.TWO, simple.base.JAR)[0], "proposed")
            result, (line,) = self.say(
                chat, "I just bought 37 of these at a dollar each and will sell them at three dollars", simple.base.BAG)
        self.assertEqual(result, "simple-reply", line)
        self.assertIn("I can't tell right now whether the website shows Sweet Hickory BBQ sauce", line)
        self.assertNotIn("already on the site", line)
        rows = [p for p in brain.calls[-1][0]["shop"]["products"] if {"website_unknown", "not_on_website"} & p.keys()]
        self.assertEqual([(p["id"], "website_unknown" in p) for p in rows], [(FOOD, True)])

    def test_a_food_the_shop_page_does_not_list_is_not_called_visible(self):
        chat, brain = self.chat(simple.MILK, simple.act(playbook="change_price", product=FOOD, price="3.00"))
        with mock.patch("hass.sitegen.off_shelf", return_value={FOOD: "shelf"}):
            self.say(chat, simple.TWO, simple.base.JAR)
            result, (line,) = self.say(
                chat, "I just bought 37 of these at a dollar each and will sell them at three dollars", simple.base.BAG)
        self.assertEqual(result, "simple-reply", line)
        self.assertIn("The website does not list Sweet Hickory BBQ sauce right now", line)
        marked = {p["id"]: p["not_on_website"] for p in brain.calls[-1][0]["shop"]["products"] if "not_on_website" in p}
        self.assertEqual(marked, {FOOD: "the shop page does not list it"})


if __name__ == "__main__":
    unittest.main()
