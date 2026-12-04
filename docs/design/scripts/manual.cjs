// Additional read-only checks for scrolling, focus, and a stale product link.
const {chromium}=require('playwright');
const fs=require('node:fs');
const path=require('node:path');
const base='https://theavocadoman.com';
const out=path.resolve(process.env.AUDIT_OUT || path.join(__dirname,'../evidence'));
(async()=>{
  const browser=await chromium.launch();
  const page=await browser.newPage({viewport:{width:390,height:844},isMobile:true,hasTouch:true});
  await page.goto(base,{waitUntil:'networkidle'});
  const focus=[];
  for(let i=0;i<8;i++){
    await page.keyboard.press('Tab');
    await page.waitForTimeout(500);
    focus.push(await page.evaluate(()=>{
      const e=document.activeElement;
      const b=e.getBoundingClientRect();
      const hit=document.elementFromPoint(b.left+b.width/2,b.top+b.height/2);
      return {name:e.innerText?.trim().slice(0,80),top:Math.round(b.top),height:Math.round(b.height),visible:b.bottom>0&&b.top<innerHeight,centerHit:e.contains(hit),outline:getComputedStyle(e).outline};
    }));
    if(i===6)await page.screenshot({path:path.join(out,'390-maker-focus.png')});
  }
  await page.getByRole('navigation',{name:'Main'}).getByRole('link',{name:'The Food',exact:true}).click();
  await page.getByRole('heading',{name:'Raspberries',exact:true}).scrollIntoViewIfNeeded();
  await page.screenshot({path:path.join(out,'390-find-berries.png')});
  const visibleMaker=await page.locator('[data-product-id="photo-product-057"]').innerText();
  for(let i=0;i<20;i++){
    await page.locator('#catalog-grid article').last().scrollIntoViewIfNeeded();
    await page.waitForTimeout(175);
  }
  const catalog=await page.evaluate(()=>{
    const cards=[...document.querySelectorAll('#catalog-grid article')];
    return {count:cards.length,unique:new Set(cards.map(e=>e.dataset.productId)).size,price:document.querySelectorAll('.product-price').length,stock:document.querySelectorAll('.availability').length};
  });
  await page.goto(base+'/?item=design-audit-unlisted',{waitUntil:'networkidle'});
  const errorOnLanding=await page.locator('#catalog-item-status').evaluate(e=>{const b=e.getBoundingClientRect();return b.bottom>0&&b.top<innerHeight;});
  await page.locator('#catalog-item-status').scrollIntoViewIfNeeded();
  await page.screenshot({path:path.join(out,'390-item-missing-scrolled.png')});
  const result={focus,visibleMaker,catalog,errorOnLanding};
  fs.writeFileSync(path.join(out,'manual.json'),JSON.stringify(result,null,2)+'\n');
  console.log(JSON.stringify(result));
  await browser.close();
})().catch(e=>{console.error(e);process.exit(1);});
