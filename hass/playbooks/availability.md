# Mark a product sold out, low, or back in stock

```json
{"name": "availability", "version": "1.1.0", "cues": "out|sold|back|stock|left|few|low|gone|none|more|availab|empty|restock|plenty|short", "executor": "product_availability",
 "tests": ["sold-out", "hp-av-strawberries-back", "hp-av-mango-low", "cx-soldout-not-remove"],
 "fields": {
  "product": {"type": "product", "required": true, "ask": "Which product do you mean?"},
  "available": {"type": "enum", "required": true, "choices": ["yes", "limited", "no"], "ask": "Is it in stock, low, or sold out?"}}}
```

## Use when
- The owner reports how much of a listed product is on the shelf: "we're out of figs", "blueberries sold out",
  "strawberries are back", "only a few mangoes left".

## Does NOT do
- Take the product off the website for good ("we don't carry it anymore"): `remove_product`.
- Change the count on the till (Clover): `till_item_add`.
- Answer "how many do we have?": `till_read`.

## How to fill
`product` is the id from `shop.products`. Set `available` to "no" for sold out, "limited" for low or only a few left, and
"yes" for back in stock.

## Examples
1. "we're all out of blueberries today" -> product = blueberries, available = no.
2. "strawberries are back in stock" -> available = yes.
3. "only a few mangoes left" -> available = limited.
4. "we're sold out" with nothing named or open -> ask_owner: which product?
5. "we stopped carrying figs" -> NOT this playbook: `remove_product`.

## Preview, apply, readback, undo, status
Preview: the list of changes and `Reply yes <code>`. If the shelf has not been checked today, Hass first asks the usual
shelf-check question.
Apply: `product.set_availability`.
Readback: the item on the served site shows the new stock word.
Undo: `undo <code>`.
Status: "<name> shows as sold out on the website now."

## Change log
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
