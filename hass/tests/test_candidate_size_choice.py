"""A size reply must name a whole pack measurement in a real product question."""
import unittest

from hass.skills import kinds, openreq
from hass.skills.model import Slot
from hass.tests.test_skills_reports import content, prod

PRODUCT = Slot("product", "product_ref", True)


def choices(catalogue):
    found = kinds.product_ref(catalogue, "Berry")
    return found, {"ids": list(found.ids), "names": list(found.candidates)}


class CandidateSizeChoiceTests(unittest.TestCase):
    def test_whole_decimal_and_fraction_sizes_in_lookup_and_reply(self):
        for size, misses in (("12 oz", ("2 oz", "2 oz Jam")),
                             ("1.5 kg", ("5 kg", "1 kg", "5.1 kg")),
                             ("1/2 lb", ("2 lb", "1 lb", "2/1 lb")),
                             ("1 1/2 lb", ("1/2 lb", "2 lb")),
                             ("1½ lb", ("1/2 lb", "11/2 lb"))):
            with self.subTest(size=size):
                catalogue = content([prod(f"Berry {size} Jam", pid="large"),
                                     prod("Berry 9 oz Jam", pid="other")])
                question, ask = choices(catalogue)
                self.assertEqual(question.status, "several")
                self.assertTrue(question.reply.startswith("Which one do you mean:"))
                for miss in misses:
                    with self.subTest(miss=miss):
                        direct = kinds.product_ref(catalogue, miss)
                        self.assertEqual(direct.status, "none")
                        self.assertIsNone(direct.value)
                        self.assertEqual(openreq.cheap_answer(PRODUCT, miss, ask=ask, content=catalogue), (False, None))
                for exact, pid in ((size, "large"), ("9 oz", "other")):
                    self.assertEqual(kinds.product_ref(catalogue, exact).value, pid)
                    self.assertEqual(openreq.cheap_answer(PRODUCT, exact, ask=ask, content=catalogue), (True, pid))
                for text, pid in ((f"the {size} one", "large"), ("first", "large"), ("2", "other")):
                    self.assertEqual(openreq.cheap_answer(PRODUCT, text, ask=ask, content=catalogue), (True, pid))

    def test_exact_decimal_sibling_wins_even_when_both_have_the_same_digits(self):
        catalogue = content([prod("Berry 1.5 kg Jam", pid="small"), prod("Berry 5.1 kg Jam", pid="large")])
        _, ask = choices(catalogue)
        for size, pid in (("1.5 kg", "small"), ("5.1 kg", "large")):
            self.assertEqual(kinds.product_ref(catalogue, f"{size} Jam").value, pid)
            self.assertEqual(openreq.cheap_answer(PRODUCT, f"the {size} one", ask=ask, content=catalogue), (True, pid))

    def test_size_fallback_cannot_choose_a_pack_not_offered(self):
        catalogue = content([prod("Berry 12 oz Jam", pid="large"), prod("Berry 9 oz Jam", pid="other"),
                             prod("Plum 2 oz Jam", pid="plum")])
        _, ask = choices(catalogue)
        self.assertEqual(kinds.product_ref(catalogue, "2 oz").value, "plum")
        self.assertEqual(openreq.cheap_answer(PRODUCT, "2 oz", content=catalogue), (True, "plum"))
        self.assertEqual(openreq.cheap_answer(PRODUCT, "2 oz", ask=ask, content=catalogue), (False, None))
        self.assertEqual(openreq.cheap_answer(PRODUCT, "2 oz", ask={"ids": ask["ids"]}, content=catalogue), (False, None))

    def test_name_search_aliases_and_ineligible_products_keep_their_rules(self):
        catalogue = content([prod("Berry 12 oz Jam", pid="large"), prod("Berry 9 oz Jam", pid="other"),
                             prod("Plum 2 oz Jam", status="held", pid="held"),
                             prod("Plum 3 oz Jam", status="hidden", pid="hidden")])
        self.assertEqual(kinds.product_ref(catalogue, "Berr").ids, ("large", "other"))
        for size, status in (("2 oz", "held"), ("3 oz", "hidden")):
            self.assertEqual(kinds.product_ref(catalogue, size).status, status)
        self.assertEqual(kinds.product_ref(catalogue, "3 oz", include_hidden=True).value, "hidden")
        _, ask = choices(catalogue)
        aliases = {"old 2 oz": ("product", "large"), "my 1 oz": ("product", "held")}
        self.assertEqual(kinds.product_ref(catalogue, "old 2 oz", aliases).value, "large")
        self.assertEqual(kinds.product_ref(catalogue, "my 1 oz", aliases).status, "held")
        self.assertEqual(openreq.cheap_answer(PRODUCT, "old 2 oz", ask=ask, content=catalogue, aliases=aliases),
                         (True, "large"))
        self.assertEqual(openreq.cheap_answer(PRODUCT, "my 1 oz", ask=ask, content=catalogue, aliases=aliases),
                         (False, None))
