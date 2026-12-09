# Add an item to the till (Clover)

```json
{"name": "till_item_add", "version": "1.1.0", "cues": "till|clover|register|inventory|pos|stock|count|receiv|got|item", "executor": "till",
 "tests": ["till-write-ask", "cx-till-not-product", "inventory-add-photo"],
 "fields": {
  "kind": {"type": "enum", "required": true, "choices": ["new", "received", "set"]},
  "item": {"type": "text", "required": true, "max": 80, "ask": "Which item on the till?"},
  "price": {"type": "money"},
  "count": {"type": "int"},
  "category": {"type": "enum", "choices": ["fruit", "vegetables", "dairy", "eggs", "meat", "pantry", "drinks", "bread", "flowers", "general"]},
  "hidden": {"type": "bool"}}}
```

## Use when
- The owner wants the till (Clover) itself changed, with no website card: "add 20 avocados to clover", "we received 12
  Sunshine olive oil", "set the honey count to 7", "new till item: Sunshine olive oil, 12.50, pantry".

## Does NOT do
- A photo with a selling price, even when he says "inventory" or "Clover": `add_product` (with its till_too field set).
- A till price change: `till_price_change`.
- Take an item off the till: `till_remove`.
- Answer "how many do we have?": `till_read`.

## How to fill
`kind` is "new" for a new till item (a hidden one when `hidden` is true), "received" for stock that came in, and "set"
for a counted number. `count` is the number of items.

## Examples
1. "add 20 avocados to clover" -> kind received, item avocados, count 20.
2. "we received 12 Sunshine olive oil" -> kind received, count 12.
3. "set the honey count to 7" -> kind set, count 7.
4. "new till item: Sunshine olive oil, 12.50, pantry" -> kind new, price 12.50, category pantry.
5. Photo + "put this on the website for $5" -> NOT this playbook: `add_product`.

## Preview, apply, readback, undo, status
Preview: the till's own change card with its code. Till changes go out only inside an open, attended till session, within
the daily caps.
Apply: the existing till desk (`hass/clover/chat.py`).
Readback: the till item is read back after the write.
Undo: `undo <till code>`.
Status: when till writes are not connected, Hass says so plainly ("I can read the till but I can't change it yet.") and
nothing is changed.

## Change log
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
