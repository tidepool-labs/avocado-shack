let limit=12,visibleCount=0,linkedItem='';
const counterSearch=$('#counter-search');
const marketSection=$('#market');
const grid=$('#catalog-grid');
const published=$('meta[name="club-service"]')?.getAttribute('content')==='none';
// Hass's private pictures of one listing. The public market is at the end of this file.
if(grid&&!published){
// The public gallery is for in-store browsing. Till links remain private.
// The three Cal Poly jars await barcode confirmation. Hold the butter until
// its jar illustration is replaced with the actual package.
const packagedShelves = new Set(['pantry', 'dairy', 'drinks', 'eggs', 'meat']);
const pendingPackages = new Set([
 'photo-product-008', 'photo-product-009', 'photo-product-010',
 'photo-product-012', 'photo-product-030',
]);
const gallery = published ? catalog.filter(p =>
 (packagedShelves.has(p.category) || p.id==='photo-product-018') && !pendingPackages.has(p.id)
) : catalog;
// Open the public shelves with a representative mix of preserves, pasta, chips and coffee.
const openingShelf = new Map([
 ['photo-product-002', 0],
 ['photo-product-082', 1],
 ['photo-product-018', 2],
 ['photo-product-087', 3],
]);
const shelfPosition = product => published ? (openingShelf.get(product.id) ?? openingShelf.size) : 0;
const emptyGallery = $('#gallery-empty');
const searchArea = $('.counter-find');
if(emptyGallery)emptyGallery.hidden=gallery.length>0;
if(searchArea)searchArea.hidden=gallery.length===0;
// AV1352-02: one status line for a shared ?item= link to a product that is no longer listed; kept separate from the complete food list.
grid.insertAdjacentHTML('beforebegin','<p class="micro" id="catalog-item-status" role="status" hidden></p>');
function maker(p){return producers[p.producerKey]}
function organic(p){return /\borganic\b/i.test(p.name)||['Ocean Ranch','Straus','Green Gold','Massa Organics'].includes(p.producerKey)}
// AV1352-01: only an installed owner photo (same shape as content_model.HOME_IMAGE_RE) is not an illustration; JS $ without the m flag is a true end.
const installedImage=s=>typeof s==='string'&&/^assets\/products\/photo-[0-9a-f]{16}\.(jpg|png)$/.test(s);
function photo(p){
 const alt=(p.imageAlt||p.name)+(installedImage(p.image)?'':' (illustration)');
 const loading=p.id===linkedItem?'fetchpriority="high"':'loading="lazy"';
 return `<img ${loading} width="800" height="800" src="${esc(p.image)}" alt="${esc(alt)}">`;
}
function origin(p){return p.supplier?`From ${p.supplier}`:maker(p)?`Based in ${maker(p).place}`:''}
function badges(p){const tags=(organic(p)?'<span>Organic</span>':'');return (tags?`<div class="food-badges">${tags}</div>`:'')+(!published&&p.availability?`<p class="product-meta availability">${esc(p.availability)}</p>`:'')}
function brand(p){return p.displayBrand||(p.brand==='Producer not identified'?'From the market':p.brand)}
// AV0222-10: a maker's story is optional. Story: story paragraph; no story but a link: place only; neither: no panel at all.
function makerStory(p){const m=maker(p);if(!m)return'';const story=typeof m.story==='string'&&m.story.trim()!=='',link=typeof m.url==='string'&&m.url!=='';if(!story&&!link)return'';
 return `<details class="maker-story"><summary>Meet the maker<span class="sr-only">: ${esc(m.name)}</span></summary><div class="maker-story-content">${story?`<p>${esc(m.story)}</p>`:`<p class="maker-place">Based in ${esc(m.place)}</p>`}${link?`<a href="${esc(m.url)}" target="_blank" rel="noopener">Visit ${esc(m.name)} <span aria-hidden="true">↗</span></a>`:''}</div></details>`}
// The maker's key and name are always on the card (screen-reader only), so a preview finds the card with or without the panel.
function card(p){
 const m=maker(p), selected=p.id===linkedItem;
 const caption=brand(p);
 const amount=!published&&p.sellingPrice?`<p class="product-meta product-price">$${esc(p.sellingPrice)}</p>`:'';
 const identity=`<div class="product-image">${photo(p)}</div><div class="food-identity"><h3${selected?' aria-level="1"':''}>${esc(p.name)}</h3><p class="product-meta${caption==='From the market' ? ' counter-generic' : ''}">${esc(caption)}</p>${amount}<p class="origin-label${!m&&!p.supplier ? ' counter-generic' : ''}">${esc(origin(p))}</p>${m?`<span class="sr-only maker-name">${esc(m.name)}</span>`:''}${badges(p)}</div>`;
 const params=new URLSearchParams({item:p.id});
 if(queryText())params.set('q',queryText());
 const top=selected?`<div class="food-card-top">${identity}</div>`:`<a class="food-card-top" href="/?${esc(params.toString())}" aria-label="${esc(p.name)}">${identity}<span class="counter-chevron" aria-hidden="true">›</span></a>`;
 return `<article${selected?' class="item-deep-link"':''} data-product-id="${esc(p.id)}" data-category="${esc(p.category)}"${m?` data-maker-key="${esc(p.producerKey)}"`:''}>${top}<div class="counter-product-copy"><p class="food-description">${esc(p.description)}</p>${makerStory(p)}${selected&&document.getElementById('visit')?'<a class="counter-cta" href="#visit">Plan a store visit</a>':''}</div></article>`;
}

// Card availability is computed from the recorded dates and the visitor’s Pacific day.
// FRESHNESS-BEGIN
const STALE_AFTER_DAYS=7,AVAILABILITY_WORDS={yes:'Available today',limited:'Limited',no:'Sold out'};
const DAY_NAMES=['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday'],MONTH_NAMES=['January','February','March','April','May','June','July','August','September','October','November','December'];
const PACIFIC_DAY=new Intl.DateTimeFormat('en-US',{timeZone:'America/Los_Angeles',year:'numeric',month:'2-digit',day:'2-digit'});
function pacificDay(now){const q={};for(const x of PACIFIC_DAY.formatToParts(now))q[x.type]=x.value;return `${q.year}-${q.month}-${q.day}`}
// UTC day number of a real YYYY-MM-DD date, else null (impossible dates such as 2026-02-30 are rejected).
function dayNumber(s){const m=/^(\d{4})-(\d{2})-(\d{2})$/.exec(typeof s==='string'?s:'');if(!m)return null;const y=+m[1],mo=+m[2],d=+m[3],t=new Date(Date.UTC(y,mo-1,d));return t.getUTCFullYear()===y&&t.getUTCMonth()===mo-1&&t.getUTCDate()===d?t.getTime()/864e5:null}
function dayText(s){const t=new Date(dayNumber(s)*864e5);return `${DAY_NAMES[t.getUTCDay()]}, ${MONTH_NAMES[t.getUTCMonth()]} ${t.getUTCDate()}`}
// Whole calendar days from the check to today, or null (missing, invalid or future date).
function checkAge(checked,today){const a=dayNumber(checked),t=dayNumber(today);return a===null||t===null||a>t?null:t-a}
function availabilityWord(state,on,checked,today){const age=checkAge(checked,today),o=dayNumber(on),t=dayNumber(today);
 if(age===null||o===null||o>t||typeof state!=='string'||!Object.hasOwn(AVAILABILITY_WORDS,state))return null;
 return o>=dayNumber(checked)&&t-o<=STALE_AFTER_DAYS?AVAILABILITY_WORDS[state]:`Last confirmed ${dayText(on)}`}
function refreshFreshness(now=new Date()){const today=pacificDay(now),checked=typeof catalogFreshness==='object'&&catalogFreshness?catalogFreshness.selectionCheckedOn:null;
 catalog.forEach(p=>{const w=availabilityWord(p.availabilityState,p.availabilityCheckedOn,checked,today);if(w===null)delete p.availability;else p.availability=w});
}
// FRESHNESS-END
// AV1622-06: a product Hass added shows New for its first NEW_BADGE_DAYS Pacific calendar days (addedOn, same day rule as above);
// a missing, invalid or future date shows nothing. Worked out each time a card is drawn, from the visitor's clock.
const NEW_BADGE_DAYS=14;
let renderNow=new Date(),pinNow=null;  // pinNow: the render day, set only while cards are drawn
const isNew=(p,now=new Date())=>{const a=dayNumber(p.addedOn),t=dayNumber(pacificDay(now));return a!==null&&t!==null&&t-a>=0&&t-a<NEW_BADGE_DAYS};
// AV1102-03: the words match sitegen.AVAILABILITY_WORDS (pinned by a test); "Last confirmed ..." is never current.
refreshFreshness();
// AV0222-09: New products come first by addedOn. After the opening shelf, keep catalog sequence.
// A new array each time; the day is renderNow's, so badges and sequence agree for one render.
function orderedProducts(now=renderNow){const d=gallery.map((p,i)=>({p,i,n:isNew(p,now)}));
 d.sort((x,y)=>{
  if(x.n!==y.n)return x.n?-1:1;
  if(x.n)return y.p.addedOn.localeCompare(x.p.addedOn)||x.i-y.i;
  return shelfPosition(x.p)-shelfPosition(y.p)||x.i-y.i;
 });return d.map(x=>x.p)}
// AV1104-02: cards whose current word is exactly Sold out go last; other positions stay stable (new array, nothing mutated).
const soldLast=l=>l.filter(p=>p.availability!=='Sold out').concat(l.filter(p=>p.availability==='Sold out'));
function drawCards(l){pinNow=renderNow;try{return l.map(card).join('')}finally{pinNow=null}}
function catalogProducts(){return soldLast(orderedProducts())}
function queryText(){return (counterSearch?.value||'').trim().slice(0,100)}
function fold(s){return String(s??'').normalize('NFD').replace(/\p{M}/gu,'').toLocaleLowerCase('en-US')}
function matchesCatalog(){
 const terms=fold(queryText()).split(/\s+/).filter(Boolean);
 return catalogProducts().filter(p=>{
  const m=maker(p);
  const words=fold([p.name,brand(p),p.category,p.supplier,m?.name,m?.place].join(' '));
  return terms.every(term=>words.includes(term));
 });
}
function renderCatalog(append=false){
 refreshFreshness();const t=new Date();if(!append||pacificDay(t)!==pacificDay(renderNow)){append=false;renderNow=t}
 const list=linkedItem?catalogProducts():matchesCatalog(),end=Math.min(limit,list.length);
 if(!append){$('#catalog-grid').innerHTML='';visibleCount=0}
 grid.insertAdjacentHTML('beforeend',drawCards(list.slice(visibleCount,end)));visibleCount=end;
 $('#catalog-count').textContent=gallery.length?`${list.length} selections · ${visibleCount} shown`:'';
 grid.hidden=gallery.length===0;
 $('#catalog-sentinel').textContent=visibleCount<list.length?'More good things as you scroll.':list.length?'':queryText()&&gallery.length?'No packaged goods match. Try another search.':'';
 $('#more-products').hidden=('IntersectionObserver' in window)||visibleCount>=list.length;
}
function loadMore(){if(linkedItem||visibleCount>=matchesCatalog().length)return;limit+=12;renderCatalog(true)}
$('#more-products').onclick=loadMore;
let scrollFrame=0, sectionNavigation=false, sectionTimer;
function checkScroll(){
 scrollFrame=0;
 const edge=$('#catalog-sentinel').getBoundingClientRect();
 // Loading products above a visitor who has moved on would shift their section.
 if(!linkedItem&&!sectionNavigation&&visibleCount<matchesCatalog().length&&edge.bottom>=0&&edge.top<innerHeight+600){loadMore();scrollFrame=requestAnimationFrame(checkScroll)}
}
function scheduleScroll(){if(!scrollFrame)scrollFrame=requestAnimationFrame(checkScroll)}
function resumeCatalog(){clearTimeout(sectionTimer);sectionNavigation=false;scheduleScroll()}
function waitForSectionScroll(){clearTimeout(sectionTimer);sectionTimer=setTimeout(resumeCatalog,250)}
function followSection(hash){
 const target=document.getElementById(hash.slice(1));
 if(target&&target!==$('#market')&&!$('#market').contains(target)){sectionNavigation=true;waitForSectionScroll()}
}
// Pause during anchor scrolling through the catalog, including direct hash links.
followSection(location.hash);
document.addEventListener('click',event=>{const link=event.target.closest('a[href^="#"]');if(link)followSection(link.getAttribute('href'))},true);
window.addEventListener('hashchange',()=>followSection(location.hash));
const u=new URLSearchParams(location.search);
if(counterSearch)counterSearch.value=(u.get('q')||'').slice(0,100);
// A valid shared item link loads enough of the complete catalog to show it.
const item=u.get('item'),eligibleItem=item&&[...item].length<=80;
const product=eligibleItem?gallery.find(p=>p.id===item):null;
if(product){
 document.body?.classList?.add('counter-item-view');
 linkedItem=item;
 marketSection?.classList?.add('counter-detail');
 const back=$('.counter-back');
 if(back){
  back.hidden=false;
  back.href=queryText()?'/?'+new URLSearchParams({q:queryText()})+'#market':'/#market';
 }
 if(location.hash==='#market')history.replaceState(null,'',location.pathname+location.search);

 const i=catalogProducts().findIndex(p=>p.id===item);
 limit=Math.max(12,Math.ceil((i+1)/12)*12);
}
let fix=false;
if(!product&&eligibleItem){document.body?.classList?.add('counter-item-view');const s=$('#catalog-item-status');s.textContent='This item isn’t in the online gallery right now.';s.hidden=false}
// Retired filters never hide products when someone opens an older shared link.
for(const key of ['view','from'])if(u.has(key)){u.delete(key);fix=true}
if(fix){const q=u.toString();history.replaceState(null,'',location.pathname+(q?'?'+q:'')+location.hash)}
renderCatalog();
counterSearch?.addEventListener?.('input',()=>{
 limit=12;
 const q=new URLSearchParams(location.search);
 q.delete('item');
 if(queryText())q.set('q',queryText());else q.delete('q');
 const note=$('#catalog-item-status');if(note)note.hidden=true;
 history.replaceState(null,'',location.pathname+(q.size?'?'+q:'')+location.hash);
 renderCatalog();scheduleScroll();
});
// Start shared items at the photo and move keyboard focus to the product name.
function showLinked(){
 const el=[...document.querySelectorAll('#catalog-grid article')].find(a=>a.dataset.productId===linkedItem);
 if(!el)return;
 const title=el.querySelector('h3');
 if(title){title.setAttribute('tabindex','-1');title.focus({preventScroll:true});}
}
if(linkedItem)showLinked();
else if(eligibleItem){
 const status=$('#catalog-item-status');
 if(status){status.setAttribute('tabindex','-1');status.focus({preventScroll:true});}
}
if('IntersectionObserver' in window){
 const observer=new IntersectionObserver(entries=>{if(entries.some(e=>e.isIntersecting))scheduleScroll()},{rootMargin:'600px 0px'});
 observer.observe($('#catalog-sentinel'));
 window.addEventListener('scroll',()=>{if(sectionNavigation)waitForSectionScroll();else scheduleScroll()},{passive:true});
 window.addEventListener('resize',scheduleScroll);
}

}

// The public market: two shelves, search and makers over the lists sitegen.py wrote. A listing without a checked picture is words only.
if(grid&&published)(()=>{
 const input=$('#counter-search'),maker=$('#maker-filter'),more=$('#more-products');
 const tabs=[...document.querySelectorAll('[data-shelf]')],count=$('#catalog-count'),tail=$('#catalog-sentinel');
 const u=new URLSearchParams(location.search),requested=u.get('item')?.slice(0,100);
 const item=[...catalog,...produceList].find(p=>p.id===requested);
 const label=p=>p.displayBrand||(p.brand!=='Producer not identified'&&p.brand)||'From the market';
 const named=p=>label(p)!=='From the market' ? label(p) : '';
 const origin=p=>p.supplier?'From '+p.supplier:producers[p.producerKey]?.place?'Based in '+producers[p.producerKey].place:'';
 const fold=x=>String(x||'').normalize('NFD').replace(/\p{M}/gu,'').toLocaleLowerCase('en-US').replace(/[’']/g,'').replace(/[^\p{L}\p{N}]+/gu,' ').trim();
 let shelf=produceList.includes(item)||(!item&&u.get('shelf')==='produce')?'produce':'food';
 let rendered=0,matching=[],navigating=false,stopTimer,frame=0;
 const source=()=>shelf==='produce'?produceList:catalog;
 const query=()=>input.value.trim().slice(0,100);
 input.value=(u.get('q')||'').slice(0,100);
 function configure(){
  const names=Array.from(new Set(source().map(named).filter(Boolean))).sort((a,b)=>a.localeCompare(b));
  maker.replaceChildren(new Option('All makers',''),...names.map(n=>new Option(n,n)));
  for(const btn of tabs)btn.setAttribute('aria-pressed',String(shelf===btn.dataset.shelf));
  $('#season').hidden=shelf!=='produce';
  $('.maker-field').hidden=names.length===0;
 }
 configure();
 if([...maker.options].some(o=>o.value===u.get('maker')))maker.value=u.get('maker');
 const params=()=>{
   const q=new URLSearchParams();
   if(shelf==='produce')q.set('shelf',shelf);
   if(maker.value)q.set('maker',maker.value);
   if(query())q.set('q',query());
   return q;
 };
 const href=(q,hash='')=>'/'+(q.size?'?'+q.toString():'')+hash;
 function link(p,selected){
    const q=params();
    q.set('item',p.id);
    const img=p.image?'<div class="product-image"><img width="800" height="800" src="'+esc(p.image)+'" alt="'+esc(p.imageAlt)+'" '+(selected?'fetchpriority="high"':'loading="lazy"')+'></div>':'';
    const m=producers[p.producerKey],brand=named(p),place=origin(p);
    const title='<h3'+(selected?' aria-level="1" tabindex="-1"':'')+'>'+esc(p.name)+'</h3>';
    const subtitle=(brand?'<p class="product-meta">'+esc(brand)+'</p>':'')+(place?'<p class="origin-label">'+esc(place)+'</p>':'');
    const photo=img+'<div class="food-identity">'+title+subtitle+'</div>';
    const top=selected?'<div class="food-card-top">'+photo+'</div>':'<a href="'+esc(href(q))+'" class="food-card-top">'+photo+'<span class="counter-chevron" aria-hidden="true">›</span></a>';
    const bio=m&&(m.url||m.story)?'<details class="maker-story"><summary>Meet the maker<span class="sr-only"> '+esc(m.name)+'</span></summary><div class="maker-story-content">'+(m.story?'<p>'+esc(m.story)+'</p>':'')+(m.url?'<a href="'+esc(m.url)+'" target="_blank" rel="noopener">Visit '+esc(m.name)+' ↗</a>':'')+'</div></details>':'';
    const detail=selected?'<div class="counter-product-copy"><p class="food-description">'+esc(p.description)+'</p>'+(shelf==='produce'?'<p class="season-note">'+esc($('#season').textContent)+'</p>':'')+bio+'<a class="counter-cta" href="#visit">Plan a store visit</a></div>':'';
    return '<article data-product-id="'+esc(p.id)+'" data-category="'+esc(p.category)+'" class="'+(selected?'item-deep-link ':'')+(p.image?'with-picture':'without-picture')+'">'+top+detail+'</article>';
 }
 const note=document.createElement('p');
 note.id='catalog-item-status';
 note.setAttribute('role','status');
 note.hidden=true;
 grid.before(note);
 const controls=[$('.counter-find'),$('.shelf-choices')];
 // The shelf's picture follows the first four products, only while the whole shelf is open.
 const pictures=[...document.querySelectorAll('[data-shelf-photo]')];
 function picture(){
   const img=pictures.find(i=>i.dataset.shelfPhoto===shelf),fourth=grid.children[3];
   if(img&&fourth&&!query()&&!maker.value){img.hidden=false;fourth.after(img)}
 }
 function add(){
   const group=matching.slice(rendered,rendered+12);
   if(group.length)grid.insertAdjacentHTML('beforeend',group.map(p=>link(p,false)).join(''));
   rendered+=group.length;
   count.textContent=matching.length+' selections · '+rendered+' shown';
   more.hidden=rendered===matching.length;
   tail.textContent=matching.length?'':'No matches here. Try another name or change shelves.';
 }
 function draw(changeURL=false){
   if(changeURL){
     history.replaceState(null,'',href(params(),location.hash));
     note.hidden=true;
   }
   $('#maker-reset').hidden=!maker.value;
   $('#maker-reset').textContent=maker.value?'Clear maker · '+maker.value+' ×':'';
   const terms=fold(query()).split(/\s+/).filter(Boolean);
   matching=source().filter(p=>{
     if(maker.value&&maker.value!==named(p))return false;
     const m=producers[p.producerKey];
     const words=fold([p.name,named(p),p.id==='photo-product-018'?'chips':p.category,p.supplier,m?.name,m?.place].join(' '));
     return terms.every(t=>words.includes(t));
   });
   grid.classList.toggle('single-photo',matching.length>1&&matching[0].image!=null&&!matching[1].image);
   grid.replaceChildren();rendered=0;add();picture();schedule();
 }
 function schedule(){
   if(!frame)frame=requestAnimationFrame(()=>{
      frame=0;
      const edge=tail.getBoundingClientRect();
      if(!navigating&&rendered<matching.length&&edge.bottom>=0&&edge.top<innerHeight+370){add();schedule()}
   });
 }
 if(item){
   const back=$('.counter-back');
   back.hidden=false;
   back.href=href(params(),'#market');
   back.textContent=shelf==='produce'?'Back to fresh produce':'Back to the food';
   document.body.classList.add('counter-item-view');
   $('#market').classList.add('counter-detail');
   grid.innerHTML=link(item,true);
   document.title=item.name+' · Avocado Shack';
   if(location.hash==='#market')history.replaceState(null,'',location.pathname+location.search);
   $('.item-deep-link h3').focus({preventScroll:true});
   if(!location.hash)window.scrollTo({top:0,behavior:'instant'});
   return;
 }
 if(!requested)$('nav a[href="/#market"]').setAttribute('href','#market');
 for(const c of controls)c.hidden=false;
 for(const tab of tabs)tab.addEventListener('click',()=>{
    if(shelf===tab.dataset.shelf)return;
    shelf=tab.dataset.shelf;configure();draw(true);
 });
 input.addEventListener('input',()=>draw(true));
 maker.addEventListener('change',()=>draw(true));
 $('#maker-reset').addEventListener('click',()=>{maker.value='';draw(true);maker.focus()});
 more.addEventListener('click',()=>{const next=rendered;add();grid.querySelectorAll('article')[next]?.querySelector('a')?.focus()});
 function pause(){
   navigating=true;
   clearTimeout(stopTimer);
   stopTimer=setTimeout(()=>{navigating=false;schedule()},450);
 }
 const exit=h=>['#store-details','#visit'].includes(h);
 if(exit(location.hash))pause();
 document.addEventListener('click',e=>{const h=e.target.closest('a')?.hash;if(exit(h))pause()},true);
 window.addEventListener('hashchange',()=>{if(exit(location.hash))pause()});
 window.addEventListener('scroll',()=>{if(navigating)pause();else schedule()},{passive:true});
 window.addEventListener('resize',schedule);
 if(requested){
    document.body.classList.add('counter-item-view');
    note.textContent='This item isn’t in the online gallery right now.';
    note.hidden=false;
    note.tabIndex=-1;
    note.focus({preventScroll:true});
 }
 draw();
 if(location.hash&&['#market','#store-details','#visit'].includes(location.hash)){
   requestAnimationFrame(()=>document.getElementById(location.hash.slice(1))?.scrollIntoView({behavior:'instant'}));
 }
})();
