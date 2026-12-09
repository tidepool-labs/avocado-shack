# Ask the till (read only)

```json
{"name": "till_read", "version": "1.1.0", "executor": "till_read",
 "tests": ["till-count-ask", "till-missing-item", "pasta-stock-after-photos"],
 "fields": {
  "item": {"type": "text", "max": 80},
  "product": {"type": "product"},
  "question": {"type": "enum", "required": true, "choices": ["how_many", "in_stock", "low"]}}}
```

## Use when
- The owner asks what the till (Clover) says: "how many shop towels do we have on the till?", "is honey in stock?",
  "what's running low?", "how many in stock?" (about the product being talked about), "can you look in clover?".

## Does NOT do
- Change a count on the till: `till_item_add`.
- Mark a product sold out on the website: `availability`.

## How to fill
`question` is "how_many" for a count, "in_stock" for a yes or no, and "low" for the low-stock list. `item` is the item
name as he said it, or the name of the product being talked about. When he means a product that is on the website (the
open request's product, or one in `shop.products`), also put its id in `product`: the till often names it differently,
so the shop searches the till with both.

## Examples
1. "how many shop towels do we have on the till?" -> how_many, item shop towels.
2. Photos of a listed pasta, then "How many in stock?" -> how_many, item + product = that pasta.
3. "what's running low?" -> low.
4. "is honey in stock?" -> in_stock, item honey.
5. "we're out of honey" -> NOT this playbook: `availability`.

## Preview, apply, readback, undo, status
Apply: a read of the till's saved copy. Nothing is changed, so there is no preview and no undo.
Status: the answer, in one or two lines: the till item(s) found with their counts, or what was searched and that nothing
matched, with the next step (tell me the name the till uses).

## Change log
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
