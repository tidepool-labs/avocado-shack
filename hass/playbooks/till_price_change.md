# Change a price on the till (Clover)

```json
{"name": "till_price_change", "version": "1.1.0", "cues": "till|clover|register|pos|price", "executor": "till",
 "tests": ["till-price-ask", "cx-price-till"],
 "fields": {
  "kind": {"type": "enum", "required": true, "choices": ["price"]},
  "item": {"type": "text", "required": true, "max": 80, "ask": "Which item on the till?"},
  "price": {"type": "money", "required": true, "ask": "What should the till price be?"}}}
```

## Use when
- The owner wants the price changed at the register: "change the price of honey to 9 on the till", "clover price for
  figs should be 6".

## Does NOT do
- The website price of a listed product: `change_price`.
- A new till item: `till_item_add`.

## How to fill
Set `kind` to "price". `item` is the till item's name as he said it.

## Examples
1. "change the price of honey on clover to 9" -> item honey, price 9.00.
2. "clover price for figs should be 6" -> item figs, price 6.00.
3. "change the honey price on the till" (no price) -> ask_owner: what should the till price be?
4. "figs are $6 now" (no till word) -> NOT this playbook: `change_price`.

## Preview, apply, readback, undo, status
Preview: the till's change card with its code. The change goes out only inside an attended till session.
Apply: the existing till desk.
Readback: the till price is read back after the write.
Undo: `undo <till code>`.
Status: when till writes are not connected, Hass says so and nothing is changed.

## Change log
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
