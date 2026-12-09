# Change a product's price

```json
{"name": "change_price", "version": "1.1.0", "cues": "[0-9]|price|cost|dollar|buck|cheap|raise|lower|drop|charge|half|one|two|three|four|five|six|seven|eight|nine|ten", "executor": "price_change",
 "tests": ["listed-price", "cx-price-listed-mango"],
 "fields": {
  "product": {"type": "product", "required": true, "ask": "Which product's price should change?"},
  "price": {"type": "money", "required": true, "ask": "What should the new price be?"},
  "unit": {"type": "enum", "choices": ["each", "lb"]}}}
```

## Use when
- The owner wants a different selling price on a product that is ALREADY LISTED on the website: "figs are now $6",
  "drop the honey to 8".

## Does NOT do
- A price for the card still waiting for his yes (`open_request.waiting_card`): `add_product` again with the new price.
- The till price ("change the price on the till/Clover"): `till_price_change`.
- A new product with a photo: `add_product`.
- A deal ("3 for $5", "half price this week"): `special`.

## How to fill
`product` is the id from `shop.products`. `price` is the new selling price as a plain amount ("6.00").

## Examples
1. "figs are $6 a basket now" -> product = figs, price 6.00.
2. "mangoes are 3 each now" -> product = mango, price 3.00, unit each.
3. "change the price" with nothing named -> ask_owner: which product, and the new price.
4. "change the honey price on clover to 9" -> NOT this playbook: `till_price_change`.

## Preview, apply, readback, undo, status
Preview: the list of changes and `Reply yes <code>`.
Apply: there is no live website step yet for changing the price of a product that is already listed. Hass says so plainly
and changes nothing. That is a known gap, and the till price is the till playbook.
Undo: `undo <code>`.
Status: say what was changed, or that nothing was changed and why.

## Change log
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
