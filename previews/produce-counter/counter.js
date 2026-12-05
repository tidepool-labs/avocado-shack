const market = document.getElementById('market');
const detail = document.getElementById('product');
const list = document.getElementById('food-list');
const search = document.getElementById('find-food');
const statusLine = document.getElementById('results');
const more = document.getElementById('more');
const url = new URL(location.href);
const query = url.searchParams;
const requested = query.get('item');
const batchSize = 24;
let shown = batchSize;

function element(tag, cssClass, text) {
  const node = document.createElement(tag);
  if (cssClass) node.className = cssClass;
  if (text) node.textContent = text;
  return node;
}

function makerFor(food) {
  return Object.hasOwn(producers, food.producerKey) ? producers[food.producerKey] : null;
}

function makerLine(food) {
  const maker = makerFor(food);
  if (maker) return maker.place ? `${maker.name} · Based in ${maker.place}` : maker.name;
  return food.displayBrand === 'From the market' ? '' : food.displayBrand || '';
}

function galleryImage(food, hero = false) {
  const frame = element('div', hero ? 'gallery-image product-photo' : 'gallery-image thumb');
  const img = document.createElement('img');
  const ownerPhoto = /^assets\/products\/photo-[0-9a-f]{16}\.(jpg|png)$/.test(food.image);
  img.alt = hero ? `${food.imageAlt || food.name}${ownerPhoto ? '' : ' (illustration)'}` : '';
  img.width = 800;
  img.height = 800;
  if (hero) img.fetchPriority = 'high';
  else img.loading = 'lazy';
  img.decoding = 'async';
  img.src = `/${food.image}`;
  frame.append(img);
  return frame;
}

function shopLink(food) {
  const params = new URLSearchParams({item: food.id});
  if (search.value.trim()) params.set('q', search.value.trim());
  return `/?${params}`;
}

function foodRow(food) {
  const item = element('li', 'food-row');
  const link = element('a', 'food-link');
  link.href = shopLink(food);
  const info = element('div', 'food-info');
  const name = element('h2', '', food.name);
  const source = makerLine(food);
  info.append(name);
  if (source) info.append(element('p', 'quiet', source));
  const arrow = element('span', 'arrow', '›');
  arrow.setAttribute('aria-hidden', 'true');
  link.append(galleryImage(food), info, arrow);
  item.append(link);
  return item;
}

function findFoods() {
  const terms = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  return catalog.filter(food => {
    const maker = makerFor(food);
    const words = [food.name, food.displayBrand, food.category, maker?.name, maker?.place].join(' ').toLowerCase();
    return terms.every(term => words.includes(term));
  });
}

function renderList(focusNew = false) {
  const matches = findFoods();
  const firstNew = focusNew ? list.children.length : 0;
  if (!focusNew) list.replaceChildren();
  list.append(...matches.slice(firstNew, shown).map(foodRow));
  const label = matches.length === 1 ? 'food' : 'foods';
  statusLine.textContent = matches.length ? `${matches.length} ${label} · ${Math.min(shown, matches.length)} shown` : 'No foods match. Try a different name or maker.';
  more.hidden = shown >= matches.length;
  if (focusNew) list.children[firstNew]?.querySelector('a')?.focus();
}

function backLink() {
  const q = search.value.trim();
  return q ? `/?${new URLSearchParams({q})}#market` : '/#market';
}

function renderProduct(food) {
  market.hidden = true;
  detail.hidden = false;
  const back = element('a', 'back', '‹ Back to the food');
  back.href = backLink();
  const title = element('h1', 'product-title', food?.name || 'That food isn’t listed right now.');
  title.tabIndex = -1;
  title.id = 'product-title';
  detail.setAttribute('aria-labelledby', title.id);
  detail.append(back);
  if (!food) {
    detail.append(title, element('p', '', 'The selection changes with the season. Browse the food to see what’s listed.'));
  } else {
    const layout = element('div', 'product-layout');
    const copy = element('div', 'product-copy');
    const source = makerLine(food);
    copy.append(title);
    if (source) copy.append(element('p', 'product-source', source));
    copy.append(element('p', 'product-note', food.description));
    const grower = makerFor(food);
    if (grower?.story) {
      const story = document.createElement('details');
      story.append(element('summary', '', `Meet the maker · ${grower.name}`), element('p', '', grower.story));
      copy.append(story);
    }
    const visit = element('a', 'button', 'Plan a store visit');
    visit.href = '#visit';
    copy.append(visit);
    layout.append(galleryImage(food, true), copy);
    detail.append(layout);
  }
  document.title = `${food?.name || 'Food at the Shack'} · Avocado Shack`;
  // Retain URL compatibility without jumping past the photo when loading an old shared link.
  if (location.hash === '#market') {
    history.replaceState(null, '', location.pathname + location.search);
  }
  title.focus({preventScroll: true});
}

search.value = (query.get('q') || '').slice(0, 100);
if (requested === null) {
  renderList();
  search.addEventListener('input', () => {
    shown = batchSize;
    if (search.value.trim()) query.set('q', search.value.trim());
    else query.delete('q');
    history.replaceState(null, '', `/${url.search}${location.hash}`);
    renderList();
  });
  more.addEventListener('click', () => {
    shown += batchSize;
    renderList(true);
  });
} else {
  renderProduct(catalog.find(food => food.id === requested));
}
