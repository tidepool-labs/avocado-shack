# Change a product's price

```json
{"name": "change_price", "executor": "price_change",
 "fields": {
  "product": {"type": "product", "required": true, "ask": "Which product's price should change?"},
  "price": {"type": "money", "required": true, "ask": "What should the new price be?"},
  "unit": {"type": "enum", "choices": ["each", "lb"]}}}
```

When: the owner wants a different selling price on a product that is ALREADY LISTED on the website. Examples: "figs are now
$6", "drop the honey to 8".
If the price is for the card that is still waiting for his yes (`open_request.waiting_card`), use `add_product` again with the
new price instead.
If he means the till price ("change the price on the till/Clover"), use `till_price_change`.

Preview: the list of changes and `Reply yes <code>`.
Apply: there is no live website step yet for changing the price of a product that is already listed. Hass says so plainly
and changes nothing. That is a known gap, and the till price is the till playbook.
Undo: `undo <code>`.
Status: say what was changed, or that nothing was changed and why.
