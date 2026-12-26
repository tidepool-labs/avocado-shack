"""Direct source-evidence checks using synthetic owner text and hosts."""

import unittest
from unittest.mock import patch

from hass import claims

BRAND = "Pebble Lantern Mill"
DENIED_PHRASE = "not pebble lantern mill"
DENIED_WORDS = "not pebble; never lantern; without mill"


class FullyDeniedSourceTests(unittest.TestCase):
    def assertBrandUnbacked(self, owner):
        self.assertTrue(claims._source_hit("brand", BRAND, owner),
                        "a fully denied brand must be unbacked")

    def test_fully_denied_brand_is_unbacked(self):
        for owner in (DENIED_PHRASE, DENIED_WORDS):
            with self.subTest(owner=owner):
                self.assertBrandUnbacked(owner)

    def test_one_affirmed_brand_word_is_enough(self):
        for owner in ("use pebble lantern mill", "not pebble; never lantern; use mill"):
            with self.subTest(owner=owner):
                self.assertFalse(claims._source_hit("brand", BRAND, owner))

    def test_denial_assertion_catches_a_match_that_ignores_negation(self):
        # Leave the real source predicate in place; simulate treating any word match as affirmed.
        with patch.object(claims, "_affirmed", side_effect=lambda rx, owner: bool(rx.search(owner))):
            with self.assertRaisesRegex(AssertionError, "fully denied brand must be unbacked"):
                self.assertBrandUnbacked(DENIED_WORDS)

    def test_blank_url_has_no_evidence_even_with_unrelated_text(self):
        # unstated() skips blank field values; pin the predicate's behavior directly.
        for url in ("", "  "):
            with self.subTest(url=url):
                self.assertTrue(claims._source_hit("url", url, "update the label"))

    def test_url_requires_a_matching_host_not_a_lookalike(self):
        url = "https://www.pebble-lantern.example/about"
        self.assertFalse(claims._source_hit("url", url, "site: pebble-lantern.example/contact"))
        self.assertTrue(claims._source_hit("url", url, "site: pebble-lantern.example.invalid/contact"))
