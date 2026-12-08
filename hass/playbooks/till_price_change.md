# Change a price on the till (Clover)

```json
{"name": "till_price_change", "executor": "till",
 "fields": {
  "kind": {"type": "enum", "required": true, "choices": ["price"]},
  "item": {"type": "text", "required": true, "max": 80, "ask": "Which item on the till?"},
  "price": {"type": "money", "required": true, "ask": "What should the till price be?"}}}
```

When: the owner wants the price changed at the register. Examples: "change the price of honey to 9 on the till", "clover
price for figs should be 6".

How to fill: set `kind` to "price". `item` is the till item's name as he said it.

Preview: the till's change card with its code. The change goes out only inside an attended till session.
Apply: the existing till desk.
Readback: the till price is read back after the write.
Undo: `undo <till code>`.
Status: when till writes are not connected, Hass says so and nothing is changed.
