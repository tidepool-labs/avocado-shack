// Run against an ordinary static render of the patched writer served on loopback.
// node storefront-designs/shelf/round4-controls-qa.cjs http://127.0.0.1:PORT/
const assert = require('node:assert/strict');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const base = new URL(process.argv[2]);
assert.ok(base.protocol === 'http:' && ['127.0.0.1', 'localhost'].includes(base.hostname) &&
  base.port && !base.username && !base.password && !base.search && !base.hash,
  'Pass an isolated loopback static preview with an explicit port');

async function firstScreens(browser) {
  for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
    const page = await browser.newPage({ viewport });
    try {
      await page.goto(base.href);
      await page.locator('.market.ready').waitFor();
      await page.evaluate(() => document.fonts.ready);
      for (const shelf of [false, true]) {
        if (shelf) {
          await page.locator('#market').evaluate(section => section.scrollIntoView({ block: 'start' }));
        }
        const layout = await page.locator('.market-tools').evaluate(bar => {
          const fields = [...bar.querySelectorAll(':scope > select, :scope > input, :scope > details > summary')];
          const tops = fields.map(field => Math.round(field.getBoundingClientRect().top));
          const names = [...document.querySelectorAll('#market .ware-name')].filter(name => {
            const box = name.getBoundingClientRect();
            return box.height && box.top >= 0 && box.bottom <= innerHeight;
          });
          return {
            tops, names: names.length, noOverflow: bar.scrollWidth === bar.clientWidth,
            gap: Math.round(document.querySelector('#market').getBoundingClientRect().top -
              document.querySelector('.market-header').getBoundingClientRect().bottom)
          };
        });
        assert.equal(layout.tops.length, 3, 'Shelf, search and kind controls share one bar');
        assert.equal(new Set(layout.tops).size, 1);
        assert.ok(layout.noOverflow && layout.names >= 2, JSON.stringify({ viewport, shelf, layout }));
        if (shelf) assert.ok(Math.abs(layout.gap) <= 2, JSON.stringify({ viewport, layout }));
      }
    } finally { await page.close(); }
  }
}

async function filtersAndReturn(browser) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  try {
    await page.goto(base.href);
    const disclosure = page.locator('.market-filters summary');
    const kind = page.getByLabel('Kind', { exact: true });
    const maker = page.getByLabel('Maker', { exact: true });
    const shelf = page.getByLabel('Choose a shelf');
    await disclosure.focus();
    await page.keyboard.press('Enter');
    await maker.selectOption('Joebella Coffee Roasters');
    const paths = () => page.locator('#results .ware a').evaluateAll(links => links.map(link => link.pathname).sort());
    const coffees = await paths();
    assert.ok(coffees.length > 0);
    assert.equal(new URL(page.url()).searchParams.get('maker'), 'Joebella Coffee Roasters');
    await page.keyboard.press('Escape');
    assert.equal(await maker.isVisible(), false);
    assert.ok(await disclosure.evaluate(element => element === document.activeElement));
    await page.getByRole('button', { name: 'Back to packaged goods' }).click();
    await page.getByLabel('Search both shelves').fill('Joebella');
    assert.deepEqual(await paths(), coffees);

    await shelf.selectOption('produce');
    await disclosure.click();
    await kind.selectOption('vegetables');
    assert.match(page.url(), /\?shelf=produce&kind=vegetables#market$/);
    await page.reload();
    assert.equal(await kind.inputValue(), 'vegetables');
    await page.goto(new URL('#produce-1', base).href);
    await page.waitForURL('**/?shelf=produce&kind=vegetables#market');
    const card = page.locator('.kind-results:visible .ware a').first();
    const href = await card.getAttribute('href');
    for (const returnByLink of [true, false]) {
      await card.scrollIntoViewIfNeeded();
      await card.click();
      await page.waitForURL('**' + href);
      if (returnByLink) await page.locator('.back').click();
      else await page.goBack();
      await page.waitForURL('**/?shelf=produce&kind=vegetables#return-photo-product-*');
      await page.waitForFunction(link => document.activeElement?.getAttribute('href') === link, href);
      const scrollError = await page.evaluate(() => Math.abs(
        scrollY - JSON.parse(sessionStorage.getItem('avocado-shelf-return')).top
      ));
      assert.ok(scrollError < 25, `Scroll changed by ${scrollError}px on return`);
      assert.equal(await kind.inputValue(), 'vegetables');
    }
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
}

async function staticShelves(browser) {
  const page = await browser.newPage({ javaScriptEnabled: false });
  try {
    await page.goto(new URL('?shelf=produce&kind=vegetables#market', base).href);
    for (const shelf of ['food', 'produce']) {
      const cards = page.locator(`[data-shelf-of=${shelf}] .ware`);
      assert.ok(await cards.first().isVisible());
      assert.equal(await cards.filter({ hasNot: page.locator('img') }).count(), 0);
    }
    await page.getByRole('link', { name: 'fresh produce', exact: true }).click();
    await page.waitForURL('**#shelf-produce');
  } finally { await page.close(); }
}

(async () => {
  const browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_PATH || undefined,
    ignoreDefaultArgs: ['--disable-back-forward-cache']
  });
  try {
    await firstScreens(browser);
    await filtersAndReturn(browser);
    await staticShelves(browser);
    console.log('Round-four controls, links, and scripts-off shelves passed');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
