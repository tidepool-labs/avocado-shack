// Only the private, server-rendered offer preview. Never run page scripts or follow catalog links.
'use strict';
const {PREVIEW_URL, VIEWPORT, TARGET, OUT, CHROMIUM_PATH, PLAYWRIGHT_MODULE} = process.env;
const screens = {phone: {width: 390, height: 844}, desktop: {width: 1280, height: 900}};
const url = new URL(PREVIEW_URL);
const target = JSON.parse(TARGET);
if (url.protocol !== 'http:' || url.hostname !== '127.0.0.1' || url.origin !== PREVIEW_URL ||
    !Object.hasOwn(screens, VIEWPORT) || target.kind !== 'store' || target.page ||
    !Array.isArray(target.specialDays) || !Array.isArray(target.specials) ||
    target.specialDays.length !== target.specials.length) {
  throw new Error('Invalid weekly preview');
}

async function capture() {
  const {chromium} = require(PLAYWRIGHT_MODULE || 'playwright');
  const browser = await chromium.launch({headless: true, executablePath: CHROMIUM_PATH || undefined});
  try {
    const checks = {noPageErrors: true, noPosts: true};
    const page = await browser.newPage({viewport: screens[VIEWPORT], serviceWorkers: 'block', javaScriptEnabled: false});
    page.on('pageerror', () => { checks.noPageErrors = false; });
    await page.route('**/*', route => {
      const request = route.request();
      if (!['GET', 'HEAD'].includes(request.method())) {
        checks.noPosts = false;
        return route.abort();
      }
      return new URL(request.url()).origin === url.origin ? route.continue() : route.abort();
    });
    const response = await page.goto(url.origin + '/', {waitUntil: 'networkidle'});
    checks.pageLoaded = response?.status() === 200 && await page.locator('main h1').first().isVisible();
    checks.noHorizontalOverflow = await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);
    const section = page.locator('main > .weekly-specials');
    const rows = section.locator('li');
    const read = await rows.evaluateAll(items => items.map(item => {
      const value = selector => item.querySelector(selector)?.textContent?.trim();
      const time = item.querySelector('.special-end time');
      const visible = key => {
        const el = item.querySelector(key);
        return !!el?.getClientRects().length && getComputedStyle(el).visibility === 'visible';
      };
      return {title: value('h3'), deal: value('.special-deal'), date: time?.dateTime, through: item.dataset.end,
              label: value('.special-end time'), visible: ['h3', '.special-deal', '.special-end time'].every(visible)};
    }));
    const ws = value => String(value).trim().replace(/\s+/g, ' ');
    const matches = read.length === target.specials.length;
    checks.specialsShown = matches && (read.length ?
      await section.count() === 1 && await section.locator('h2').isVisible() &&
      read.every((row, i) => row.visible && ws(row.title) === ws(target.specials[i].title) &&
                            ws(row.deal) === ws(target.specials[i].deal)) :
      await page.locator('.weekly-specials').count() === 0);
    const fmt = new Intl.DateTimeFormat('en-US', {timeZone: 'UTC', month: 'long', day: 'numeric'});
    checks.specialDates = matches && read.every((row, i) => row.date === target.specialDays[i] &&
      row.through === row.date && row.label === fmt.format(new Date(row.date + 'T12:00:00Z')));
    checks.specialPictures = await section.locator('.special-image').evaluateAll(async images => {
      for (const img of images) {
        try { await img.decode(); } catch { return false; }
        if (!img.naturalWidth || !img.getClientRects().length) return false;
      }
      return true;
    });
    if (await section.count() === 1 && await section.isVisible()) {
      await section.screenshot({path: OUT});
    } else {
      await page.screenshot({path: OUT});
    }
    console.log(JSON.stringify({checks}));
  } finally {
    await browser.close();
  }
}
capture().catch(() => { console.error('Weekly preview failed'); process.exitCode = 1; });
