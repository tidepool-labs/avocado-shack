// Read-only storefront audit. Run with Playwright and axe-core in Node's module path.
const { chromium } = require('playwright');
const axe = require('axe-core');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

const base = 'https://theavocadoman.com';
const target = '/?item=photo-product-001';
const out = path.resolve(process.env.AUDIT_OUT || path.join(__dirname, '../evidence'));
fs.mkdirSync(out, {recursive: true});
const selectors = ['body','.announcement','header','.brand','nav a','.hero h1','.hero p','.hero img','#market h2','#catalog-count','.product-meta','.product-price','.origin-label','.food-description','.food-badges span','article h3','.product-image','article summary','#catalog-item-status','footer a','button'];
const pages = [];
const sha = bytes => crypto.createHash('sha256').update(bytes).digest('hex');

async function evidence(page, name) {
  await page.screenshot({path: path.join(out, name + '.png'), animations: 'disabled'});
}

async function measurements(page) {
  return page.evaluate(selectors => {
    const round = x => Math.round(x * 10) / 10;
    const metrics = {};
    for (const selector of selectors) {
      const e = document.querySelector(selector);
      if (!e) continue;
      const s = getComputedStyle(e);
      const box = e.getBoundingClientRect();
      metrics[selector] = {
        text: e.matches('body,header') ? undefined : e.textContent.trim().slice(0,110),
        top: round(box.top + scrollY), width: round(box.width), height: round(box.height),
        font: s.fontFamily, size: s.fontSize, weight: s.fontWeight, line: s.lineHeight, tracking: s.letterSpacing,
        ink: s.color, bg: s.backgroundColor, border: s.borderColor, radius: s.borderRadius,
        padding: s.padding, margin: s.margin, gap: s.gap, outline: s.outline
      };
    }
    return {
      width: innerWidth, height: innerHeight, scrollY: round(scrollY), overflow: document.documentElement.scrollWidth > innerWidth,
      catalogTop: round(document.querySelector('#market').getBoundingClientRect().top + scrollY),
      firstCardTop: round(document.querySelector('#catalog-grid article').getBoundingClientRect().top + scrollY),
      count: document.querySelectorAll('#catalog-grid article').length,
      fixedOrSticky: [...document.querySelectorAll('*')].filter(e => ['fixed','sticky'].includes(getComputedStyle(e).position) && e.getBoundingClientRect().width && getComputedStyle(e).display !== 'none').map(e => ({tag:e.tagName, class:e.className?.baseVal ?? e.className, position:getComputedStyle(e).position})),
      metrics
    };
  }, selectors);
}

(async () => {
  const browser = await chromium.launch({headless:true});
  const meta = {date:new Date().toISOString(), browser:browser.version(), playwright:require('playwright/package.json').version, axe:axe.version, base, direct:target, environment:'Headless Chromium on macOS. Phone widths use mobile/touch emulation, DPR 1. No real handset.', pages};
  const req = await browser.newContext();
  meta.responses = {};
  for (const route of ['/', '/style.css', '/shop.js', '/catalog-products.js','/cart','/checkout']) {
    const response = await req.request.get(base + route);
    meta.responses[route] = {status:response.status(), sha256:sha(await response.body()), etag:response.headers().etag ?? null};
  }
  for (const [width,height] of [[360,800],[390,844],[430,932],[1440,900]]) {
    const p = await browser.newPage({viewport:{width,height},isMobile:width<500,hasTouch:width<500,deviceScaleFactor:1});
    const errors = [];
    p.on('pageerror', e => errors.push(e.message));
    const result = {width,height,errors};
    pages.push(result);
    await p.goto(base, {waitUntil:'networkidle'});
    await evidence(p, `${width}-home`);
    result.home = await measurements(p);
    result.focus = [];
    for (let i=0; i<8; i++) {
      await p.keyboard.press('Tab');
      result.focus.push(await p.evaluate(() => {
        const e = document.activeElement, b=e.getBoundingClientRect(), s=getComputedStyle(e);
        return {text:e.textContent.trim().slice(0,80), outline:s.outline, offset:s.outlineOffset, visible:b.bottom>0 && b.top<innerHeight, obscured:!e.contains(document.elementFromPoint(b.x+b.width/2, Math.max(0,b.y+b.height/2)))};
      }));
      if (i===2) await evidence(p,`${width}-focus`);
    }
    await p.getByRole('navigation',{name:'Main'}).getByRole('link',{name:'The Food',exact:true}).click();
    await p.waitForTimeout(650);
    await evidence(p,`${width}-catalog`);
    result.foodNav = {url:p.url(), ...(await measurements(p))};
    await p.goto(base+target,{waitUntil:'networkidle'});
    await p.waitForTimeout(650);
    await evidence(p,`${width}-item`);
    result.product = {url:p.url(),...(await measurements(p)),...await p.evaluate(() => {
      const e=document.querySelector('article.item-deep-link');
      return {focused:document.activeElement===e, productText:e?.innerText, images:[...e?.querySelectorAll('img')??[]].map(img=>({src:img.getAttribute('src'),alt:img.alt,complete:img.complete&&img.naturalWidth>0})), purchaseControls:[...document.querySelectorAll('a,button,input')].filter(x=>/add to (cart|basket)|checkout|^cart$/i.test((x.innerText||x.getAttribute('aria-label')||'').trim())).length, visitText:document.querySelector('#visit')?.innerText};
    })};
    await p.evaluate(axe.source);
    const axeRun = () => p.evaluate(async()=>{const r=await axe.run({runOnly:{type:'tag',values:['wcag2a','wcag2aa','wcag21a','wcag21aa','wcag22aa']}});return {violations:r.violations.map(({id,impact,description,nodes})=>({id,impact,description,nodes:nodes.map(n=>({target:n.target,summary:n.failureSummary}))})), incomplete:r.incomplete.map(x=>({id:x.id,nodes:x.nodes.length})), passes:r.passes.length};});
    result.axeProduct=await axeRun();
    await p.goto(base,{waitUntil:'networkidle'});
    await p.evaluate(axe.source);
    result.axeHome=await axeRun();
    if (width===390) {
      // Text-only resize simulation. Keep the viewport and non-text geometry intact.
      await p.evaluate(() => {
        const sizes=[...document.querySelectorAll('body, body *')].map(e => [e,parseFloat(getComputedStyle(e).fontSize),parseFloat(getComputedStyle(e).lineHeight)]);
        for(const [e,size,line] of sizes) if(e instanceof HTMLElement && Number.isFinite(size)){
          e.style.setProperty('font-size',size*2+'px','important');
          if(Number.isFinite(line))e.style.setProperty('line-height',line*2+'px','important');
        }
      });
      await evidence(p,'390-text-200');
      result.text200=await measurements(p);
      result.text200Extent=await p.evaluate(()=>({screen:innerWidth,doc:document.documentElement.scrollWidth,over:[...document.querySelectorAll('header a,.brand,.hero h1,nav,#market h2')].map(e=>({text:e.textContent.trim().slice(0,60),scroll:e.scrollWidth,client:e.clientWidth}))}));
      await p.goto(base+'/?item=design-audit-unlisted',{waitUntil:'networkidle'});
      await p.waitForTimeout(650);
      await evidence(p,'390-item-missing');
      result.missing=await p.locator('#catalog-item-status').innerText();
      await p.goto(base+'/checkout',{waitUntil:'networkidle'});
      await evidence(p,'390-checkout-404');
    }
    await p.close();
  }
  await browser.close();
  fs.writeFileSync(path.join(out,'measurements.json'),JSON.stringify(meta,null,2)+'\n');
})().catch(e=>{console.error(e);process.exit(1);});
