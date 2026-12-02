"""The product lookup shares one HTTP budget and admits only matching evidence."""
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

from hass.npp import packaging_research as lookup, research, research_hermes
from hass.tests.npp.run_npp import VirtualClock


class ProductEvidenceTests(TestCase):
    def test_robots_and_redirect_consume_the_same_request_cap(self):
        # A fresh budget per host/page would read the last result, despite a redirect up front.
        clock = VirtualClock()
        calls = []
        links = ['https://walmart.com/honey', 'https://sunnyhive.example/honey', 'https://other.example/honey']

        def http(url, headers, seconds):
            calls.append(url)
            site = urlsplit(url)
            if site.path == '/robots.txt':
                return 200, 'text/plain', b'User-agent: *\nAllow: /\n'
            if site.hostname == 'html.duckduckgo.com':
                return 200, 'text/html', ''.join(f'<a class="result__a" href="{x}">Honey</a>' for x in links).encode()
            if url == links[1]:
                return 302, 'text/html', b'', '/new'
            return 200, 'text/html', b'<h1>Honey</h1>'

        web = research_hermes.Web(get=http, sleep=clock.advance, clock=clock.monotonic)
        pages = web.product_pages('Sunny Hive Honey', 'Sunny Hive', lookup.RETAILERS, 8)
        self.assertEqual(calls[2:], ['https://sunnyhive.example/robots.txt', links[1],
                                      'https://sunnyhive.example/new', 'https://walmart.com/robots.txt'])
        self.assertEqual(len(calls), 6)
        self.assertEqual([page.url for page in pages], ['https://sunnyhive.example/new'])

    def test_official_match_wins_but_wrong_item_and_ambiguous_size_do_not_pass(self):
        # Matching only the brand, or choosing the first of two pack variants, yields a misleading note.
        def page(host, item, *sizes):
            lines = ''.join(f'<p>Net weight: {value}</p>' for value in sizes)
            return research.parse_page(f'https://{host}/honey', '2026-12-02',
                                       f'<head><title>Sunny Hive</title></head><main><h1>{item}</h1><p>Sunny Hive {item}</p>{lines}</main>'
                                       '<footer>Copyright 2026 Sunny Hive</footer>')

        wrong = page('sunnyhive.example', 'Maple Syrup', '30 oz')
        official = page('sunnyhive.example', 'Honey', '12 oz')
        retailer = research.parse_page('https://walmart.com/honey', '2026-12-02',
                                       '<h1>Honey</h1><p>Sunny Hive Honey</p><p>Net weight: 16 oz</p>')
        ambiguous = page('sunnyhive.example', 'Honey', '12 oz', '16 oz')
        for pages, expected in (([retailer, wrong, official], {'size': {'value': '12 oz', 'source': official.url}}),
                                ([wrong], {}), ([retailer, ambiguous], {})):
            with self.subTest(pages=pages), patch.object(research_hermes.Web, 'product_pages', return_value=pages):
                self.assertEqual(lookup.lookup(('Sunny Hive', 'Honey'), 8), expected)

    def test_pack_text_boundaries_refuse_serving_sizes_and_conflicting_net_sizes(self):
        # Net contents must not come from serving directions, sticker text, or a different pack.
        for reading in ('Net weight 112 oz', 'Honey 12 oz', 'Serving size 12 oz',
                        'Net wt 12 oz Net wt 16 oz', 'Net wt 12 oz/serving', 'Net wt 12 ozs'):
            with self.subTest(reading=reading):
                self.assertIsNone(lookup.size_on_pack('12 oz', reading))
        self.assertEqual(lookup.size_on_pack('12 oz', 'Net Wt. 12 OZ'), '12 oz')
        self.assertIsNone(lookup.proposed_size({'size': {'value': '12 oz', 'source': 'fixture'}}, '16 oz'))

    def test_label_maker_requires_exact_confirmed_visible_catalog_match(self):
        # A model read alone, one word in common, or stale evidence after an item edit cannot pick a maker.
        label = ('Sunny Hive', 'Honey')
        makers = {'sunny': {'name': 'Sunny Hive', 'url': 'https://approved.example'}}
        self.assertEqual(lookup.maker_on_pack(label, 'Honey', 'Sunny Hive Honey', 'new honey', makers),
                         ('sunny', 'Sunny Hive'))
        for item, ocr, owner, catalog in (
                ('Honey', 'Sunny Hive', '', makers),
                ('Honey', 'Sunny Hive Farms Honey', '', {'farms': {'name': 'Sunny Hive Farms'}}),
                ('Honey', 'Other Hive Honey', '', makers),
                ('Honey', 'Sunny Hive Honey', 'not Sunny Hive', makers),
                ('Honey', 'Sunny Hive Honey', '', {'sunny': {**makers['sunny'], 'hidden': True}}),
                ('Honey', 'Sunny Hive Honey', '', {'sunny': makers['sunny'], 'twin': makers['sunny']}),
                ('Maple Syrup', 'Sunny Hive Honey', '', makers)):
            with self.subTest(item=item, ocr=ocr, owner=owner, catalog=catalog):
                self.assertIsNone(lookup.maker_on_pack(label, item, ocr, owner, catalog))
