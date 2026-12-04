// Shared fixtures across all five visual directions. Review-only; no network or checkout.
const products = [
  {name:'Strawberries', image:'strawberries', price:'6.00', unit:'basket', state:'Available', note:'Eat the first one plain. Then decide whether the others need cream, yogurt, or simply another person at the table.'},
  {name:'Raspberries', image:'raspberries', price:'6.00', unit:'basket', state:'Sold out', note:'AG Berries · Based in Arroyo Grande'},
  {name:'Bunched carrots', image:'carrots', price:'4.00', unit:'bunch', state:'Available', note:'Ask us about the source in store.'}
];

const directions = [
  {id:'a', letter:'A', name:'Compact produce counter', idea:'Start at the counter: compact food rows, readable shelf prices, a photo on the item and a cart within reach.', heads:'Georgia + Arial', colors:['#F7F2E7','#1F4538','#8E3829'], speed:'First screen · price and unit', clarity:'Fast scan. Clear path to product detail.', character:'Real shelf crops and produce signs.', risk:'Lower UI effort. Standard product rows and cart page.', trade:'Less editorial room than B.'},
  {id:'b', letter:'B', name:'Photo-led farmstand', idea:'Lead with a real display. Put one featured crop into a large image and carry the same editorial treatment into the product page.', heads:'Georgia + Arial', colors:['#FAEFE1','#382E25','#824330'], speed:'First screen · featured item', clarity:'One strong image and action. Slower to compare.', character:'Immersive shelf photography.', risk:'Medium. Needs a regular supply of strong crops.', trade:'Fewer items fit above the fold.'},
  {id:'c', letter:'C', name:'Seasonal availability first', idea:'Group food by what can be bought now. Make a sold-out entry easy to find and keep unavailable items out of the purchase path.', heads:'Arial + Georgia', colors:['#EFF3E8','#29473A','#713B32'], speed:'First screen · availability', clarity:'Available group and explicit sold-out row.', character:'A seasonal chalkboard backed by real status.', risk:'Higher. Depends on reliable stock and update timestamps.', trade:'Fresh data becomes the design’s weakest link.'},
  {id:'d', letter:'D', name:'Price-first market list', idea:'Use a price-board layout for fast unit comparison. Give the photos their full space on the product page.', heads:'Arial + Georgia', colors:['#FFF8E5','#34301D','#744329'], speed:'First screen · most prices', clarity:'Aligned prices and units read quickly.', character:'Plainspoken market price board.', risk:'Lower UI effort. Units must be consistently normalized.', trade:'Least sense of the shop before the detail page.'},
  {id:'e', letter:'E', name:'Neighborhood grocer', idea:'Put the Morro Bay pickup spot and a real store photo beside familiar produce departments.', heads:'Georgia + Arial', colors:['#F3EEE3','#293F43','#7D442F'], speed:'First screen · where and how to shop', clarity:'Location comes early. Prices follow.', character:'Strongest storefront and neighborhood cues.', risk:'Medium. Department labels and pickup treatment need upkeep.', trade:'Fewer products appear near the top because the pickup panel comes first.'}
];

const pickup = 'Pickup at Avocado Shack';
const address = '2190 Main Street, Morro Bay';
const delivery = 'Delivery details pending';
const heading = 'Food at the Shack';
const intro = 'Seasonal food from our Morro Bay market.';
const img = (name,alt,css='') => `<img class="${css}" src="assets/${name}.jpg" alt="${alt}">`;
const price = p => `<span class="price">$${p.price}</span> <span class="unit">/ ${p.unit}</span>`;
const status = p => `<span class="status ${p.state==='Sold out'?'out':''}">${p.state}</span>`;
const quantity = () => '<span class="quantity" aria-label="Example quantity of one"><span>−</span><b>1</b><span>+</span></span>';
const demo = text => `<span class="action">${text}</span>`;
const store = () => `<div class="pickup"><b>${pickup}</b><span>${address}</span></div>`;
const mockTop = place => `<div class="mock-top"><span class="mock-wordmark">Avocado Shack</span><span class="basket">${place==='shop'?'Cart · 0':place==='product'?'Cart · 0':'Cart · 1'}</span></div>`;
const title = () => `<div class="shop-title"><h3>${heading}</h3><p>${intro}</p></div>`;
const row = (p, options={}) => `<div class="food ${p.state==='Sold out'?'sold':''}">
  ${options.noImage?'':img(p.image,`${p.name} display at Avocado Shack`,'tile-image')}
  <div class="food-copy"><b>${p.name}</b>${options.noStatus?'':status(p)}</div>
  <div class="food-price">${price(p)}</div><span class="row-arrow" aria-hidden="true">›</span></div>`;

function shop(d) {
  const [first,...rest]=products;
  if(d.id==='a') return `${title()}<div class="a-banner">${store()}${img('store','Interior of Avocado Shack')}</div><div class="a-rows">${products.map(p=>row(p)).join('')}</div>`;
  if(d.id==='b') return `${title()}<div class="b-feature">${row(first)}</div><div class="b-rest">${rest.map(p=>row(p)).join('')}</div>${store()}`;
  if(d.id==='c') return `${title()}${store()}<div class="c-groups"><div><h4>Available</h4>${products.filter(p=>p.state==='Available').map(p=>row(p,{noStatus:true})).join('')}</div><div><h4>Sold out</h4>${products.filter(p=>p.state==='Sold out').map(p=>row(p,{noStatus:true})).join('')}</div></div>`;
  if(d.id==='d') return `${title()}<div class="d-table"><div class="d-labels"><span>Produce</span><span>Price / unit</span></div>${products.map(p=>row(p,{noImage:true})).join('')}</div>${store()}`;
  return `<div class="e-counter">${img('store','Interior of Avocado Shack')}${store()}</div>${title()}<div class="e-aisles"><div><h4>Fruit</h4>${products.slice(0,2).map(p=>row(p)).join('')}</div><div><h4>Vegetables</h4>${row(products[2])}</div></div>`;
}
function product(d) {
  const p=products[0];
  const info=`<div class="product-info"><h3>${p.name}</h3><div class="price-line">${price(p)}${status(p)}</div>`;
  const note=`<p class="product-note">${p.note}</p>`;
  const fulfill=`<div class="fulfill">${store()}<small>${delivery}</small></div>`;
  const add=`<div class="add-row">${quantity()}${demo('Add to cart')}</div>`;
  const order={a:fulfill+add+note,b:note+fulfill+add,c:fulfill+add+note,d:add+fulfill+note,e:fulfill+note+add}[d.id];
  return `<span class="back">‹ Food at the Shack</span><div class="product-layout">${img(p.image,'Strawberries displayed at Avocado Shack','product-photo')}${info}${order}</div></div>`;
}
function cart(d) {
  const p=products[0];
  const item=`<div class="cart-item">${img(p.image,'Strawberries')}<div><b>${p.name}</b><span>${price(p)}</span></div>${quantity()}</div>`;
  const summary=`<div class="cart-summary"><div><b>Subtotal</b><b>$6.00</b></div><small>Any fees shown before payment.</small></div>`;
  const fulfill=`<div class="fulfill">${store()}<small>Pickup time at checkout</small><small>${delivery}</small></div>`;
  const inner={a:item+fulfill+summary,b:item+summary+fulfill,c:fulfill+item+summary,d:item+summary+fulfill,e:fulfill+item+summary}[d.id];
  return `<span class="back">‹ Continue shopping</span><h3>Your cart</h3><div class="cart-layout">${inner}</div><div class="checkout">${demo('Continue to checkout')}</div>`;
}
const screens={shop,product,cart};
const strip=d=>`<div class="strip"><span>${d.heads}</span>${d.colors.map(c=>`<span class="swatch" style="--swatch:${c}">${c}</span>`).join('')}</div>`;
const frame=(d,kind,size)=>`<div class="wire ${d.id} ${size} ${kind}" style="--paper:${d.colors[0]};--ink:${d.colors[1]};--accent:${d.colors[2]}">${mockTop(kind)}<div class="screen">${screens[kind](d)}</div></div>`;
const directionsNav = directions.map(d=>`<a href="#${d.id}">${d.letter}. ${d.name}</a>`).join('');
document.querySelector('#mobile').innerHTML=`<div class="section-head"><p class="eyebrow">01 · Phone first</p><h2>Five mobile directions</h2><p>Designed at a 390 px reference width. Screens show the first view and its continuation. Controls are visual examples.</p><nav aria-label="Directions">${directionsNav}</nav></div>`+
  directions.map(d=>`<section class="direction" id="${d.id}"><header><h2>${d.letter} · ${d.name}</h2><p>${d.idea}</p>${strip(d)}</header><div class="phone-grid">${Object.keys(screens).map((k,i)=>`<article class="print-sheet phone-sheet"><p class="eyebrow inline-test">${d.letter} · ${d.name} · ${i+1}/3</p><h3 class="screen-label">${k}</h3>${frame(d,k,'mobile')}<p class="fixture">Concept · Example prices, stock and fulfillment</p></article>`).join('')}</div></section>`).join('');
document.querySelector('#desktop').innerHTML=`<div class="section-head"><p class="eyebrow">02 · Larger screens</p><h2>Desktop adaptations</h2><p>Each layout reflows at desktop with more room for comparison. Scroll the preview sideways on a phone.</p></div>`+
  directions.map(d=>`<section class="desktop-set print-sheet"><h2>${d.letter} · ${d.name}</h2>${strip(d)}${['shop','product'].map(k=>`<article class="desktop-shot"><h3 class="screen-label">${k}</h3><div class="desktop-window">${frame(d,k,'desktop')}</div></article>`).join('')}</section>`).join('');
document.querySelector('#compare').innerHTML=`<section class="print-sheet compare"><p class="eyebrow">03 · Choose a direction</p><h2>The tradeoffs</h2><p>Speed estimates refer to when information appears in the wireframes. They are design judgments, without measured shopping times.</p><dl>${directions.map(d=>`<div><dt>${d.letter} · ${d.name}</dt><dd><b>First useful answer</b> ${d.speed}<br><b>Shopping clarity</b> ${d.clarity}<br><b>Character</b> ${d.character}<br><b>Implementation</b> ${d.risk}<br><b>Tradeoff</b> ${d.trade}</dd></div>`).join('')}</dl></section>`;
