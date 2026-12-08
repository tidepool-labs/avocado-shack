# Add an item to the till (Clover)

```json
{"name": "till_item_add", "executor": "till",
 "fields": {
  "kind": {"type": "enum", "required": true, "choices": ["new", "received", "set"]},
  "item": {"type": "text", "required": true, "max": 80, "ask": "Which item on the till?"},
  "price": {"type": "money"},
  "count": {"type": "int"},
  "category": {"type": "enum", "choices": ["fruit", "vegetables", "dairy", "eggs", "meat", "pantry", "drinks", "bread", "flowers", "general"]},
  "hidden": {"type": "bool"}}}
```

When: the owner wants the till (Clover) itself changed, with no website card. Examples: "add 20 avocados to clover", "we
received 12 Sunshine olive oil", "set the honey count to 7", "new till item: Sunshine olive oil, 12.50, pantry".
A photo with a selling price is `add_product` (set `till_too` there).

How to fill: `kind` is "new" for a new till item (a hidden one when `hidden` is true), "received" for stock that came in,
and "set" for a counted number. `count` is the number of items.

Preview: the till's own change card with its code. Till changes go out only inside an open, attended till session, within
the daily caps.
Apply: the existing till desk (`hass/clover/chat.py`).
Readback: the till item is read back after the write.
Undo: `undo <till code>`.
Status: when till writes are not connected, Hass says so plainly ("I can read the till but I can't change it yet.") and
nothing is changed.
