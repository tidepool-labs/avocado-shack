"""A decoded sidecar must have the expected shape before it can support a claim."""
import json
from pathlib import Path
import tempfile
import unittest

from hass import product_claims


class ReceiptShapeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sha = 'a' * 64
        self.claim = ['Fruit Jam']
        self.receipt = {'source': 'label', 'photo': self.sha, 'text': self.claim}
        self.path = self.root / 'labels' / (self.sha + '.json')
        self.path.parent.mkdir(mode=0o700)

    def resolve(self, receipt):
        self.path.write_text(json.dumps(receipt), encoding='utf-8')
        return product_claims.source(self.root, self.sha, self.claim)

    def test_non_object_receipt_is_missing(self):
        # Decoding succeeds, but non-objects cannot be queried for receipt fields.
        for receipt in (None, [], 'Fruit Jam'):
            with self.subTest(shape=type(receipt).__name__):
                self.assertIsNone(self.resolve(receipt))

    def test_wrong_shaped_text_is_missing(self):
        # Matching identity and membership alone do not validate the text field.
        for lines in (None, 'Fruit Jam', {'Fruit Jam': True}, ['Fruit Jam', 1]):
            with self.subTest(shape=type(lines).__name__):
                self.assertIsNone(self.resolve({**self.receipt, 'text': lines}))
        self.assertIsNone(self.resolve({'source': 'label', 'photo': self.sha}))

    def test_valid_receipt_returns_requested_label_line(self):
        self.assertEqual(self.resolve({**self.receipt, 'text': ['Fruit Jam', 'Extra line']}),
                         self.receipt)

    def test_a_later_read_worded_differently_keeps_both_reads(self):
        # AGE-1733: the base receipt is write-once, so a re-sent photo read as 'Fruit Jam Spread' had no evidence and its
        # card was refused. Each read is now kept (first bytes untouched); a line from no read is still refused.
        product_claims.remember(self.root, self.sha, {'name': 'Fruit Jam'})
        first = self.path.read_bytes()
        product_claims.remember(self.root, self.sha, {'name': 'Fruit Jam Spread', 'brand': 'Orchard'})
        product_claims.remember(self.root, self.sha, {'name': 'Fruit Jam Spread', 'brand': 'Orchard'})  # same read: no new file
        self.assertEqual(self.path.read_bytes(), first)
        self.assertEqual(len(list(self.path.parent.iterdir())), 2)
        read = lambda *lines: {'source': 'label', 'photo': self.sha, 'text': list(lines)}  # noqa: E731
        self.assertEqual(product_claims.source(self.root, self.sha, ['Fruit Jam']), read('Fruit Jam'))
        self.assertEqual(product_claims.source(self.root, self.sha, ['Fruit Jam Spread', 'Orchard']),
                         read('Fruit Jam Spread', 'Orchard'))
        self.assertIsNone(product_claims.source(self.root, self.sha, ['Fruit Jam', 'Orchard']))  # lines of two reads
        self.assertIsNone(product_claims.source(self.root, self.sha, ['Organic Fruit Jam']))
        self.assertIsNone(product_claims.source(self.root, 'b' * 64, ['Fruit Jam Spread']))  # another photo's read
