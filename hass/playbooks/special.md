# Add or remove a weekly special

```json
{"name": "special", "version": "1.3.0", "cues": "special|deal|off|sale|discount|for [0-9]|[0-9] for|half|bogo|free|promo|price|week", "executor": "store_special",
 "tests": ["special-edit", "cx-special-not-product", "ms-special-no-deal"],
 "fields": {
  "action": {"type": "enum", "required": true, "choices": ["add", "remove", "clear"]},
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
- `end` is the last day (YYYY-MM-DD), inclusive in Pacific time. "This week" ends Sunday. Ask if absent.
- Copy one offer exactly. Keep "2 for 7" as "2 for 7". Ask for separate texts for multiple offers.
- `start` is today if he did not say.
- `product` is the matching id from `shop.products`, when there is one.
- To remove a special, set `action` to "remove" and set `special` to its id from `shop.specials`.
- “Clear expired deals” previews just the finished offers. If the list fills up, the next priced offer previews clearing those rows too.
- Link a picture only for a unique full product name. A generic offer can stand on its own.

## Examples
1. "Add a special: avocados 3 for $5 this week" -> add, title Hass avocados, deal "3 for $5", end = the coming Sunday.
2. "special this week: figs 2 for $5" -> add, title Figs, deal "2 for $5" (never a figs product card).
3. "add a special for avocados" (no deal) -> ask_owner: what is the deal?
4. "end the avocado special" -> remove, special = its id.
5. "figs are $6 now" -> NOT this playbook: `change_price`.

## Preview, apply, readback, undo, status
Preview the item, exact offer and last day. Only the owner's `yes <code>` posts it to the website.
Never change the till or a regular shelf price.
Apply: `specials.add` or `specials.remove`.
Readback: the served specials section shows (or no longer shows) the deal.
Undo: `undo <code>`.

## Change log
- 1.3.0 2026-12-28. Exact product names only. Preview one removal or a cleanup of expired offers.
- 1.2.0 2026-12-28: Read one owner-typed website price with an explicit last day.
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
