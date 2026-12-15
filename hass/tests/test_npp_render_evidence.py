"""S8 DOM evidence is tied to the exact card image; S7 only exempts renderer chrome."""
import shutil
import struct
import tempfile
import unittest
from pathlib import Path

from hass import preview, sitegen
from hass.content_model import load_and_validate, shop_today
from hass.npp.validate import captured_dom, dom_problem
from hass.tests import test_preview


def _assert_retired_label(label, role):
    # A retired label is extra copy, even when it comes from its former UI element.
    nodes = ['Jam', '$7.00 each', 'Plum jam.']
    def check(fragment, price_index=1):
        return dom_problem([*nodes, fragment], price_index, '7.00 each', 'Jam',
                           allowed={'Jam', 'Plum jam.'}, required=['Jam', 'Plum jam.'])
    assert check({'text': label, 'role': role}) == 'card-copy'
    assert check({'text': label, 'role': None}) == 'card-copy'
    assert check({'text': label, 'role': '.food-description'}) == 'card-copy'
    assert check({'text': label, 'role': role}, price_index=2) == 'card-price'


def _assert_source_bound_maker_count_and_claim():
    # The count may equal a private quantity here, but not in any listing text.
    args = dict(price_index=1, price='7.00 each', name='Jam', allowed={'Jam'},
                maker='Oak Farm', maker_count=12, private={12})
    nodes = ['Jam', '$7.00 each', {'text': 'Visit Oak Farm ↗', 'role': '.maker-story-content > a'},
             {'text': 'See all 12 from Oak Farm', 'role': '.maker-story-content > button.text-link[data-from]'}]
    assert dom_problem(nodes, **args) is None
    assert dom_problem(nodes, **(args | {'maker_count': 13})) == 'card-copy'
    assert dom_problem(nodes, **(args | {'maker': 'Elm Farm'})) == 'card-copy'
    assert dom_problem([*nodes, 'See all 12 from Oak Farm'], **args) == 'card-number'
    badge = {'text': 'Organic', 'role': '.food-badges > span'}
    assert dom_problem([*nodes, badge], **args) == 'card-copy'
    assert dom_problem([*nodes, badge], **args, organic=True) is None
    assert dom_problem([*nodes, {'text': 'Sold out', 'role': '.availability'}], **args) == 'card-copy'


class TestFixedUI(unittest.TestCase):
    def test_fixed_label_is_not_a_listing_copy_allowlist(self):
        for label, role in [('Link to this', ':scope > .card-link'), ('New', '.food-badges > span')]:
            with self.subTest(label=label):
                _assert_retired_label(label, role)

    def test_maker_count_exemption_and_organic_claim_are_source_bound(self):
        _assert_source_bound_maker_count_and_claim()


@unittest.skipUnless(preview.Previewer('.').env.get('PLAYWRIGHT_MODULE'), 'Playwright not installed')
class TestBrowserEvidence(test_preview.BrowserCase):
    def test_counter_title_focus_admits_only_the_exact_selected_item(self):
        # The compact counter focuses the product name, not the article. A visible
        # but unfocused item (or a title different from the draft) must still fail.
        browser = preview.Previewer(self.repo.wt)
        target = dict(kind='product', id='fixture', name='Fixture Jam', status='active',
                      description='Plum jam.', price='$7.00', itemPage=True, cardOnly=True)
        # This writer still hides placeholders only on gallery links. Its selected
        # item should drop generic text and New without losing Organic or the price.
        site = self.repo.wt / 'storefront-mockup'
        css = '.counter-home #catalog-grid a.food-card-top .counter-generic { display: none; }'
        js = """const p={},pinNow=null,organic=()=>true,isNew=()=>true;
          const tags=(organic(p)?'<span>Organic</span>':'')+(isNew(p,pinNow||undefined)?'<span>New</span>':'');
          document.querySelector('.food-badges').innerHTML=tags;
          document.querySelector('.counter-generic').textContent='Ask us about the source in store.';"""
        (site / 'shop.js').write_text(js)
        (site / 'style.css').write_text(css)
        page = '''<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="style.css">
          <body class="counter-home"><section id="market" class="counter-detail">
          <button id="back">Back</button><div id="catalog-grid">
            <article class="item-deep-link" data-product-id="fixture">
              <div class="food-identity"><h3 tabindex="-1">Fixture Jam</h3></div>
              <p class="counter-generic"></p><div class="food-badges"></div>
              <p class="product-price">$7.00</p><p class="food-description">Plum jam.</p>
              <img alt="Jar" src="assets/products/photo-product-001.webp">
            </article></div></section><script src="shop.js"></script><script>
              // The compact counter removes the legacy #market fragment before it focuses.
              history.replaceState(null, '', location.pathname + location.search);
              document.querySelector(FOCUS).focus({preventScroll: true});
            </script>'''
        out = self.repo.state / 'screenshots' / 'counter.png'

        def capture(selector, expected):
            html = page.replace('FOCUS', repr(selector)).encode()
            return browser.capture({'storefront-mockup/index.html': html}, expected, out)

        accepted = capture('h3', target)
        self.assertTrue(accepted['ok'], accepted)
        self.assertEqual([f['text'] for f in accepted['cardEvidence']['fragments']],
                         ['Fixture Jam', 'Organic', '$7.00', 'Plum jam.'])
        content = load_and_validate(self.repo.wt / 'hass' / 'content', site)
        # The sandbox links its assets. The release builder requires ordinary files.
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(site, Path(tmp) / site.name)
            candidate = sitegen.publish_files(content, Path(tmp), template_dir=self.repo.wt / 'hass/templates')
            old = sitegen.publish_files(content, Path(tmp), template_dir=self.repo.wt / 'hass/templates', preserve_counter=True)
            self.assertEqual((old['shop.js'], old['style.css']), (js.encode(), css.encode()))
            self.assertEqual({f for f in old if candidate[f] != old[f]}, {'style.css', 'shop.js'})
        with tempfile.TemporaryDirectory() as tmp:
            shown = browser._copy_site(Path(tmp), {})
            for asset in ('shop.js', 'style.css'):
                self.assertEqual((shown / asset).read_bytes(), candidate[asset], asset)
        self.assertIn(b'<span>Organic</span>', candidate['shop.js'])
        self.assertNotIn(b'<span>New</span>', candidate['shop.js'])
        self.assertIn(b'#catalog-grid .counter-generic { display: none; }', candidate['style.css'])
        self.assertEqual((site / 'shop.js').read_text(), js)
        self.assertEqual((site / 'style.css').read_text(), css)
        self.assertEqual(struct.unpack('>I', out.read_bytes()[16:20]), (390,))
        for selector, expected in (('#back', target), ('h3', target | {'name': 'Other Jam'})):
            with self.subTest(selector=selector, name=expected['name']):
                rejected = capture(selector, expected)
                self.assertFalse(rejected['ok'], rejected)
                self.assertIs(rejected['checks']['itemPage'], False)

    def test_real_card_fragments_and_price_belong_to_this_png(self):
        # An older capture of the very same product must not validate a different image.
        wt = self.repo.wt
        content = load_and_validate(wt / 'hass' / 'content', wt / 'storefront-mockup')
        item = next(p for p in content.products if p['id'] == 'photo-product-001')
        today = shop_today()
        browser = preview.Previewer(wt, dict(preview.Previewer(wt).env), viewports=('phone',))

        def capture(amount, item_page):
            item.update(sellingPrice=amount, addedOn=today.isoformat())
            files = sitegen.render(content, wt / 'hass' / 'templates', today=today)
            target = preview.target_for({'collection': 'products', 'key': item['id'], 'after': item})
            result = browser.capture(files, target | {'cardOnly': True, **({'itemPage': True} if item_page else {})},
                                     self.repo.state / 'screenshots' / 'evidence.png')
            assert result['ok'], result
            png = Path(result['png']).read_bytes()
            if item_page:
                assert result['checks']['itemPage'] is True
                assert struct.unpack('>I', png[16:20]) == (390,)
            return result['cardEvidence'], png

        for item_page in (False, True):
            with self.subTest(item_page=item_page):
                first, first_png = capture('7.00 each', item_page)
                _, later_png = capture('8.00 each', item_page)
                nodes, index, _ = captured_dom(first, first_png, item['id'])
                assert nodes is not None and index is not None
                assert nodes[index] == {'text': '$7.00 each', 'role': None}
                assert not {'Link to this', 'New', 'Ask us about the source in store.'}.intersection(
                    n['text'] for n in nodes)
                assert any(n['text'] == item['name'] for n in nodes)
                assert captured_dom(first, later_png, item['id']) == (None, None, None)
