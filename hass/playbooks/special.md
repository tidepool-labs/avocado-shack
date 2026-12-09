# Add or remove a weekly special

```json
{"name": "special", "version": "1.1.0", "cues": "special|deal|off|sale|discount|for [0-9]|[0-9] for|half|bogo|free|promo|price|week", "executor": "store_special",
 "tests": ["special-edit", "cx-special-not-product", "ms-special-no-deal"],
 "fields": {
  "action": {"type": "enum", "required": true, "choices": ["add", "remove"]},
  "title": {"type": "text", "max": 60, "ask": "What is the special called?"},
  "deal": {"type": "deal", "max": 60, "ask": "What is the deal? For example: 3 for $5."},
  "start": {"type": "date"},
  "end": {"type": "date"},
  "product": {"type": "product"},
  "special": {"type": "special"}}}
```

## Use when
- The owner announces a deal: "Add a special: avocados 3 for $5 this week", "figs half price through Sunday", "end the
  avocado special".

## Does NOT do
- A new product card, even when the special names a price: never `add_product`.
- A plain price change on a listed product: `change_price`.
- A message with no deal (a closure, news): `notice`.

## How to fill
- `title` is the item, such as "Hass avocados".
- `deal` is the deal itself, in his words, such as "3 for $5".
- `end` is the last day (YYYY-MM-DD). "This week" means the coming Sunday. If he gave no end, use 7 days from today.
- `start` is today if he did not say.
- `product` is the matching id from `shop.products`, when there is one.
- To remove a special, set `action` to "remove" and set `special` to its id from `shop.specials`.

## Examples
1. "Add a special: avocados 3 for $5 this week" -> add, title Hass avocados, deal "3 for $5", end = the coming Sunday.
2. "special this week: figs 2 for $5" -> add, title Figs, deal "2 for $5" (never a figs product card).
3. "add a special for avocados" (no deal) -> ask_owner: what is the deal?
4. "end the avocado special" -> remove, special = its id.
5. "figs are $6 now" -> NOT this playbook: `change_price`.

## Preview, apply, readback, undo, status
Preview: the list of changes. A special whose deal names a price (for example "3 for $5") cannot go on the website from
chat: by G's live rules, prices in website text are not published from chat. Hass shows the change and says so
plainly, and nothing is published. A special without a price ("free samples Saturday") gets `Reply yes <code>`.
Apply: `specials.add` or `specials.remove`.
Readback: the served specials section shows (or no longer shows) the deal.
Undo: `undo <code>`.

## Change log
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
