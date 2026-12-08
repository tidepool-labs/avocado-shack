# Add or remove a weekly special

```json
{"name": "special", "executor": "store_special",
 "fields": {
  "action": {"type": "enum", "required": true, "choices": ["add", "remove"]},
  "title": {"type": "text", "max": 60, "ask": "What is the special called?"},
  "deal": {"type": "deal", "max": 60, "ask": "What is the deal? For example: 3 for $5."},
  "start": {"type": "date"},
  "end": {"type": "date"},
  "product": {"type": "product"},
  "special": {"type": "special"}}}
```

When: the owner announces a deal. Examples: "Add a special: avocados 3 for $5 this week", "figs half price through Sunday",
"end the avocado special".
This is never a new product card, even when it names a price.

How to fill:
- `title` is the item, such as "Hass avocados".
- `deal` is the deal itself, in his words, such as "3 for $5".
- `end` is the last day (YYYY-MM-DD). "This week" means the coming Sunday. If he gave no end, use 7 days from today.
- `start` is today if he did not say.
- `product` is the matching id from `shop.products`, when there is one.
- To remove a special, set `action` to "remove" and set `special` to its id from `shop.specials`.

Preview: the list of changes. A special whose deal names a price (for example "3 for $5") cannot go on the website from
chat: by G's live rules, prices in website text are not published from chat. Hass shows the change and says so
plainly, and nothing is published. A special without a price ("free samples Saturday") gets `Reply yes <code>`.
Apply: `specials.add` or `specials.remove`.
Readback: the served specials section shows (or no longer shows) the deal.
Undo: `undo <code>`.
