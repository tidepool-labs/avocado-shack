/* Exercise the actual polling and DOM updates using the writer's undo feed. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(__dirname, 'display.js'), 'utf8');
const reverted = JSON.parse(fs.readFileSync(0, 'utf8'));
const fixtureDate = '2026-12-29T20:00:00Z';
const food = {id: 'test-food', name: 'Test food', credit: 'Test maker', maker: 'Maker', kind: 'pantry', size: 'small',
  href: '/food/item/', small: '/test-small.webp', image: '/test.webp', width: 500, height: 400, smallWidth: 250};
const special = {start: '2026-12-29', end: '2026-12-29', product: food.id, title: 'Featured', deal: 'Test featured deal'};
const note = {...special, product: null, title: 'Shop announcement', deal: 'Test shop note'};
const group = {home: [food.id], homePhone: [food.id], shelf: [food.id], shelfPhone: [food.id]};
const populated = {products: {[food.id]: food}, specials: [special, note], weeks: [group, group, group, group]};

class Node {
  constructor(children = {}) {
    this.children = [];
    this.selectors = children;
    this.dataset = {};
    this.hidden = true;
  }
  contains() { return false; }
  querySelector(selector) { return this.selectors[selector]; }
  replaceChildren(...children) { this.children = children; }
  append(...children) { this.children.push(...children); }
  toggleAttribute() {}
}

class Clock extends Date {
  constructor(...args) { super(...(args.length ? args : [fixtureDate])); }
}

function card() {
  return new Node({'a': new Node(), 'img': new Node(), '.display-name': new Node(), '.display-maker': new Node(),
    '.display-deal': new Node()});
}

async function verify(view) {
  const list = new Node(), notes = new Node(), template = {content: {firstElementChild: {cloneNode: card}}};
  const display = new Node({'.display-cards': list, '.display-notes': notes, template});
  display.dataset.shackDisplay = view;
  display.dataset.manifest = '/display.json';
  const watches = new Map();
  let feed = populated, requests = 0;
  const document = {querySelector: () => display, hidden: false, createElement: () => new Node(), addEventListener() {}};
  vm.runInNewContext(script, {
    Date: Clock,
    document,
    async fetch(url) {
      assert.equal(url, '/display.json');
      requests++;
      return {ok: true, json: async () => feed};
    },
    setInterval(callback, delay) { watches.set(delay, callback); },
    addEventListener() {},
  });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests, 1);
  assert.equal(list.children.length, 1, view);
  assert.equal(list.children[0].querySelector('.display-deal').children[0].textContent, special.deal, view);
  assert.equal(notes.children[0].children.at(-1), note.deal, view);
  assert.equal(list.hidden, false, view);
  assert.equal(notes.hidden, false, view);

  feed = reverted;
  await watches.get(5000)();
  assert.equal(requests, 2);
  assert.equal(list.children.length, 0, view);
  assert.equal(notes.children.length, 0, view);
  assert.equal(list.hidden, true, view);
  assert.equal(notes.hidden, true, view);
}

Promise.all([verify('home'), verify('shelf')]).catch(error => {
  console.error(error);
  process.exitCode = 1;
});
