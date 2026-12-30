const assert = require('node:assert/strict');
const test = require('node:test');
const {pacificDay, select} = require('./display.js');

function catalog() {
  const products = {};
  const weeks = Array.from({length: 4}, (_, week) => {
    const ids = Array.from({length: 8}, (_, place) => {
      const id = `${week}-${place}`;
      products[id] = {id, maker: 'maker-' + (place % 2), kind: 'kind-' + (place % 3)};
      return id;
    });
    return {home: ids, shelf: ids, homePhone: ids.slice(0, 2), shelfPhone: ids.slice(0, 4)};
  });
  return {products, weeks, specials: []};
}

test('the Pacific date rolls at midnight in both seasons', () => {
  const day = time => pacificDay(new Date(time));
  assert.equal(day('2027-01-04T07:59:59Z'), '2027-01-03');
  assert.equal(day('2027-01-04T08:00:00Z'), '2027-01-04');
  assert.equal(day('2027-07-05T06:59:59Z'), '2027-07-04');
  assert.equal(day('2027-07-05T07:00:00Z'), '2027-07-05');
});

test('both displays follow the fixed order, with no repeats in four weeks', () => {
  const data = catalog();
  const days = ['2026-12-28', '2027-01-04', '2027-01-11', '2027-01-18', '2027-01-25'];
  for (const view of ['home', 'shelf']) {
    const displays = days.map(day => select(data, day, view).cards);
    const ids = displays.slice(0, 4).flat().map(card => card.id);
    assert.equal(new Set(ids).size, ids.length);
    for (const cards of displays) {
      assert.equal(cards.length, view === 'home' ? 4 : 7);
      assert.ok(new Set(cards.map(card => card.kind)).size >= 2);
      assert.ok(new Set(cards.map(card => card.maker)).size >= 2);
    }
    assert.deepEqual(displays[0], displays[4]);
    assert.deepEqual(displays[0], select(data, '2027-01-03', view).cards);
  }
});

test('offer stays verbatim through its last Pacific day and yields its slot automatically', () => {
  const data = catalog();
  const deal = '2 for $7.50  · mix & match';
  data.specials.push({product: '1-1', title: 'A special', deal, start: '2026-12-29', end: '2027-01-03'});
  const read = day => select(data, day, 'home').cards;
  assert.equal(read('2026-12-28')[0].id, '0-0');
  for (const day of ['2026-12-29', '2027-01-03']) {
    assert.equal(read(day)[0].id, '1-1');
    assert.deepEqual(read(day)[0].deals, [deal]);
    assert.equal(read(day).filter(card => card.primary).length, 2);
  }
  assert.equal(read('2027-01-04').length, 4);
  assert.ok(read('2027-01-04').every(card => card.id !== '1-1' && !card.deals.length));
});

test('an offline picture is removed and a same-week reserve fills its place', () => {
  const data = catalog();
  data.specials = [{product: '0-0', title: 'Withdrawn', deal: '$2', start: '2026-12-29', end: '2026-12-29'}];
  delete data.products['0-0'];
  const state = select(data, '2026-12-29', 'home');
  assert.deepEqual(state.cards.map(card => card.id), ['0-1', '0-2', '0-3', '0-4']);
  assert.equal(state.notes.length, 0);
});

test('separate reserves can supply a second maker and a second kind', () => {
  const data = catalog();
  const {products} = data;
  for (let i = 0; i < 8; ++i) Object.assign(products[`0-${i}`], {maker: 'A', kind: 'oil'});
  products['0-5'].maker = 'B';
  products['0-6'].kind = 'pasta';
  const state = select(data, '2026-12-29', 'home');
  assert.deepEqual(state.cards.map(card => card.id), ['0-0', '0-1', '0-5', '0-6']);
});

test('a store announcement remains readable without creating a pictureless listing', () => {
  const data = catalog();
  const note = {product: null, title: 'Shop-wide offer', deal: '$2 off', start: '2026-12-29', end: '2026-12-29'};
  data.specials = [note];
  const state = select(data, '2026-12-29', 'shelf');
  assert.deepEqual(state.notes, [note]);
  assert.ok(state.cards.every(card => !card.deals.length));
});

test('an offer linked to an unreviewed picture cannot fall through as a note', () => {
  const data = catalog();
  data.specials = [{product: 'online-unreviewed', pictured: true, title: 'Unavailable for display',
    deal: '$2 off', start: '2026-12-29', end: '2026-12-29'}];
  const state = select(data, '2026-12-29', 'home');
  assert.deepEqual(state.notes, []);
  assert.ok(state.cards.every(card => !card.deals.length));
});
