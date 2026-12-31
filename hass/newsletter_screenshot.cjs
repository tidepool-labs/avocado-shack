// Only the private newsletter preview server. No script execution, remote assets or form submission.
'use strict';
const viewports = {phone: {width: 390, height: 844}, desktop: {width: 1280, height: 900}};
const {PREVIEW_URL, TARGET, VIEWPORT, OUT, PLAYWRIGHT_MODULE, CHROMIUM_PATH} = process.env;
const target = JSON.parse(TARGET);
const url = new URL(PREVIEW_URL);
if (url.protocol !== 'http:' || url.hostname !== '127.0.0.1' || url.origin !== PREVIEW_URL ||
    target.kind !== 'store' || target.page !== 'newsletter/index.html' ||
    !Object.hasOwn(viewports, VIEWPORT) || !Array.isArray(target.dates)) {
  throw new Error('Invalid newsletter preview');
}

async function capture() {
  const {chromium} = require(PLAYWRIGHT_MODULE || 'playwright');
  const browser = await chromium.launch({headless: true, executablePath: CHROMIUM_PATH || undefined});
  try {
    const page = await browser.newPage({viewport: viewports[VIEWPORT], serviceWorkers: 'block', javaScriptEnabled: false});
    const checks = {noPosts: true, noPageErrors: true};
    page.on('pageerror', () => { checks.noPageErrors = false; });
    await page.route('**/*', route => {
      const request = route.request();
      if (!['GET', 'HEAD'].includes(request.method())) {
        checks.noPosts = false;
        return route.abort();
      }
      return new URL(request.url()).origin === url.origin ? route.continue() : route.abort();
    });
    const reply = await page.goto(url.origin + '/newsletter/index.html', {waitUntil: 'networkidle'});
    checks.pageLoaded = reply?.status() === 200 && await page.locator('main h1').isVisible();
    const articles = page.locator('article[data-letter]');
    const dates = await articles.evaluateAll(items => items.map(el => el.dataset.letter));
    checks.letterDates = JSON.stringify(dates) === JSON.stringify(target.dates);
    const latest = page.locator('article#letter');
    checks.letterShown = await latest.isVisible();
    if (target.letter) {
      const words = await latest.locator('.letter-body > p, .letter-body > h3, .letter-body li').allTextContents();
      const approved = target.mail ? target.letter.paragraphs.map(word => word.replace(/^(?:## |- |[1-9][0-9]?\. )/, '')) : target.letter.paragraphs;
      checks.letterWords = JSON.stringify(words) === JSON.stringify(approved);
      checks.letterDay = await latest.locator('time').getAttribute('datetime') === target.letter.date;
      checks.originalLetter = await page.locator('article#original-letter').isVisible();
    }
    checks.noOverflow = await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1);
    if (target.mail && checks.letterShown) {
      await page.setContent(target.mail, {waitUntil: 'domcontentloaded'});
      checks.mailSubject = await page.locator('h1').textContent() === target.letter.subject;
      checks.mailFooter = await page.getByRole('link', {name: 'Unsubscribe'}).count() === 1;
      checks.mailFits = await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1);
      await page.locator('body > table').screenshot({path: OUT});
    } else if (checks.letterShown) await latest.screenshot({path: OUT});
    console.log(JSON.stringify({checks}));
  } finally {
    await browser.close();
  }
}
capture().catch(() => { console.error('Newsletter screenshot failed'); process.exitCode = 1; });
