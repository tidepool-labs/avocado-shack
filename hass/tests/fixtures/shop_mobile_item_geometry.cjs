// Render the actual storefront files without a listening server or external requests.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE);
const root = path.resolve(process.argv[2]);
const origin = 'http://shop-fixture.invalid';
const item = 'photo-product-018';
const mime = {'.html': 'text/html', '.css': 'text/css', '.js': 'application/javascript',
  '.png': 'image/png', '.jpg': 'image/jpeg', '.webp': 'image/webp', '.svg': 'image/svg+xml'};

(async () => {
  const browser = await chromium.launch(process.env.CHROMIUM_PATH ? {executablePath: process.env.CHROMIUM_PATH} : {});
  try {
    const context = await browser.newContext({serviceWorkers: 'block'});
    await context.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.origin !== origin || route.request().method() !== 'GET') return route.abort();
      const file = path.resolve(root, '.' + (url.pathname === '/' ? '/index.html' : url.pathname));
      if (!file.startsWith(root + path.sep) || !fs.existsSync(file) || !fs.statSync(file).isFile())
        return route.fulfill({status: 404, body: ''});
      return route.fulfill({path: file, contentType: mime[path.extname(file)] || 'application/octet-stream'});
    });
    const page = await context.newPage();
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    async function measure(width, deep) {
      await page.setViewportSize({width, height: 844});
      const response = await page.goto(origin + (deep ? `/?item=${item}` : '/'));
      assert.equal(response.status(), 200);
      if (deep) await page.waitForFunction(id => document.activeElement?.dataset.productId === id, item);
      const card = page.locator(`article[data-product-id="${item}"]`);
      await card.scrollIntoViewIfNeeded();
      await card.locator('.product-image img').evaluate(image => image.decode());
      return card.evaluate(element => {
        const photo = element.querySelector('.product-image img').getBoundingClientRect();
        const title = element.querySelector('h3').getBoundingClientRect();
        const box = element.getBoundingClientRect();
        return {above: photo.bottom <= title.top + 1, full: Math.abs(photo.width - box.width) <= 1,
          marked: element.classList.contains('item-deep-link'), photoWidth: photo.width,
          photoHeight: photo.height, titleWidth: title.width};
      });
    }
    for (const width of [390, 360]) {
      const grid = await measure(width, false);
      const detail = await measure(width, true);
      assert.ok(!grid.marked && !grid.above && !grid.full, `ordinary ${width}px card must remain compact`);
      assert.ok(detail.marked && detail.above && detail.full, `linked ${width}px card must feature a full-width photo above its title`);
    }
    const {marked: ordinary, ...grid} = await measure(900, false);
    const {marked: selected, ...detail} = await measure(900, true);
    assert.ok(!ordinary && selected);
    assert.equal(detail.above, grid.above);
    assert.equal(detail.full, grid.full);
    // The linked product can land in a different grid column; allow fractional CSS-pixel rounding.
    for (const key of ['photoWidth', 'photoHeight', 'titleWidth'])
      assert.ok(Math.abs(detail[key] - grid[key]) <= 1, `desktop ${key} must not change on a product link`);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
