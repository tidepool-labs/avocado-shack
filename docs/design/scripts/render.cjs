// Print the editable board and guides from their own browser layouts.
const { chromium } = require('playwright');
const { resolve } = require('node:path');
const { pathToFileURL } = require('node:url');
const root = resolve(__dirname,'..');
(async()=>{
  const browser=await chromium.launch();
  const p=await browser.newPage({viewport:{width:1280,height:960}});
  for(const [src,out] of [['board.html','review.pdf'],['brand.html','brand-guide.pdf'],['brand.html','brand-one-page.pdf']]){
    await p.goto(pathToFileURL(resolve(root,src)).href);
    await p.locator('img').evaluateAll(async list=>Promise.all(list.map(img=>img.decode())));
    if(out==='brand-one-page.pdf') await p.evaluate(()=>{
      document.querySelectorAll('.brand-page:not(.quick)').forEach(e=>e.remove());
      document.querySelector('.quick').classList.remove('print-sheet');
    });
    await p.pdf({path:resolve(root,out),printBackground:true,preferCSSPageSize:true,tagged:true,outline:true});
  }
  await p.setViewportSize({width:390,height:844});
  await p.goto(pathToFileURL(resolve(root,'board.html')).href);
  const report=await p.evaluate(()=>({
    phones:document.querySelectorAll('.wire.mobile').length,
    desktop:document.querySelectorAll('.wire.desktop').length,
    largePhotoOnTop:[...document.querySelectorAll('.wire.mobile.product')].every(e=>{
      const photo=e.querySelector('.product-photo').getBoundingClientRect();
      const name=e.querySelector('h3').getBoundingClientRect();
      return photo.height>=180 && photo.bottom<=name.top;
    }),
    overflow:document.documentElement.scrollWidth>innerWidth
  }));
  if(report.phones!==15||report.desktop!==10||!report.largePhotoOnTop||report.overflow)throw Error(JSON.stringify(report));
  console.log(JSON.stringify(report));
  await browser.close();
})().catch(e=>{console.error(e);process.exit(1)});
