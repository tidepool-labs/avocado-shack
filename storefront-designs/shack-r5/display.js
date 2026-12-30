/* The preview manifest is derived from the writer's pictured, online catalog. */
(function () {
  const monday = Date.UTC(2026, 11, 28);
  const dayMs = 24 * 60 * 60 * 1000;
  const weekMs = 7 * dayMs;
  const clock = new Intl.DateTimeFormat('en-US', {
    timeZone: 'America/Los_Angeles', year: 'numeric', month: '2-digit', day: '2-digit'
  });

  function pacificDay(now) {
    const parts = Object.fromEntries(clock.formatToParts(now).map(({type, value}) => [type, value]));
    return [parts.year, parts.month, parts.day].join('-');
  }

  function mixed(cards) {
    return new Set(cards.map(card => card.maker)).size >= 2
      && new Set(cards.map(card => card.kind)).size >= 2;
  }

  function fill(regular, specials, capacity) {
    const chosen = regular.slice(0, capacity);
    if (!chosen.length || mixed([...specials, ...chosen])) return chosen;
    const reserves = regular.slice(capacity);
    // Keep as much of the fixed sequence as possible. Two reserves may be
    // needed when a new maker and a new kind come from different foods.
    const kept = chosen.slice(0, -1);
    const one = reserves.find(card => mixed([...specials, ...kept, card]));
    if (one) return [...kept, one];
    if (chosen.length >= 2) {
      const earlier = chosen.slice(0, -2);
      for (const [index, first] of reserves.entries()) {
        const second = reserves.slice(index + 1).find(card => mixed([...specials, ...earlier, first, card]));
        if (second) return [...earlier, first, second];
      }
    }
    return chosen;
  }

  function select(manifest, day, view) {
    const week = Math.floor((Date.parse(day + 'T00:00:00Z') - monday) / weekMs);
    const index = ((week % manifest.weeks.length) + manifest.weeks.length) % manifest.weeks.length;
    const group = manifest.weeks[index];
    const products = manifest.products;
    const rows = new Map();
    const notes = [];
    const specialWindowStart = new Date(monday + (week - 3) * weekMs).toISOString().slice(0, 10);
    const specialWindowEnd = new Date(monday + (week + 4) * weekMs - dayMs).toISOString().slice(0, 10);
    const heldForSpecials = new Set();
    for (const special of manifest.specials) {
      if (special.product && special.start <= specialWindowEnd && special.end >= specialWindowStart)
        heldForSpecials.add(special.product);
      if (special.start > day || special.end < day) continue;
      if (special.product && products[special.product]) {
        const card = rows.get(special.product) || {...products[special.product], deals: [], primary: true};
        card.deals.push(special.deal);
        rows.set(special.product, card);
      } else if (!special.product) {
        notes.push(special);
      }
    }

    const target = view === 'home' ? 4 : 7;
    const mobileCount = view === 'home' ? 2 : 4;
    const specialCards = [...rows.values()];
    const regular = group[view].filter(id => products[id] && !heldForSpecials.has(id)).map(id => products[id]);
    const capacity = Math.max(0, target - specialCards.length);
    const chosen = fill(regular, specialCards, capacity);
    const phoneOrder = group[view + 'Phone'];
    const preferred = phoneOrder.map(id => chosen.find(card => card.id === id)).filter(Boolean);
    const mobile = new Set([...preferred, ...chosen]
      .filter((card, i, cards) => cards.indexOf(card) === i)
      .slice(0, Math.max(0, mobileCount - specialCards.length)).map(card => card.id));
    return {cards: [...specialCards, ...chosen.map(card => ({...card, primary: mobile.has(card.id), deals: []}))], notes};
  }

  if (typeof module !== 'undefined') {
    module.exports = {pacificDay, select};
    return;
  }
  const display = document.querySelector('[data-shack-display]');
  if (!display) return;
  const list = display.querySelector('.display-cards');
  const notes = display.querySelector('.display-notes');
  const template = display.querySelector('template');
  let manifest, rendered, day, pending;

  function render() {
    const today = pacificDay(new Date());
    if (!manifest || day === today) return;
    day = today;
    const state = select(manifest, today, display.dataset.shackDisplay);
    const signature = JSON.stringify(state);
    if (signature === rendered) return;
    rendered = signature;
    const focus = list.contains(document.activeElement) && document.activeElement.closest('[data-display-food]')?.dataset.displayFood;
    list.replaceChildren(...state.cards.map((card, index) => {
      const item = template.content.firstElementChild.cloneNode(true);
      item.dataset.displayFood = card.id;
      item.dataset.size = card.size;
      item.toggleAttribute('data-extra', !card.primary);
      const link = item.querySelector('a');
      link.href = card.href;
      const image = item.querySelector('img');
      image.width = card.width;
      image.height = card.height;
      image.sizes = '(max-width: 46rem) 45vw, (max-width: 64rem) 23vw, 280px';
      image.srcset = card.small + ' ' + card.smallWidth + 'w, ' + card.image + ' ' + card.width + 'w';
      image.src = card.small;
      image.fetchPriority = index < 2 ? 'high' : 'auto';
      item.querySelector('.display-name').textContent = card.name;
      item.querySelector('.display-maker').textContent = card.credit;
      const deal = item.querySelector('.display-deal');
      if (card.deals.length) {
        deal.hidden = false;
        deal.append(...card.deals.map(words => {
          const text = document.createElement('span');
          text.textContent = words;
          return text;
        }));
      }
      return item;
    }));
    list.hidden = !state.cards.length;
    if (focus) {
      const link = [...list.querySelectorAll('a')].find(a => a.closest('li').dataset.displayFood === focus);
      (link || display.querySelector('h2')).focus({preventScroll: true});
    }
    notes.replaceChildren(...state.notes.map(special => {
      const item = document.createElement('li');
      const title = document.createElement('strong');
      title.textContent = special.title;
      item.append('This week’s special · ', title, ' · ', special.deal);
      return item;
    }));
    notes.hidden = !state.notes.length;
  }

  async function refresh() {
    if (pending || document.hidden) return;
    pending = true;
    try {
      const response = await fetch(display.dataset.manifest, {cache: 'no-cache'});
      if (!response.ok) return;
      const next = await response.json();
      if (!next.products || next.weeks?.length !== 4 || !Array.isArray(next.specials)) return;
      manifest = next;
      day = null;
      render();
    } catch {
      // The server-rendered cards stay in place when the feed is unavailable.
    } finally {
      pending = false;
    }
  }

  refresh();
  setInterval(render, 1000);
  setInterval(refresh, 5000);
  addEventListener('pageshow', refresh);
  addEventListener('online', refresh);
  document.addEventListener('visibilitychange', refresh);
})();
