# Ask the till (read only)

```json
{"name": "till_read", "executor": "till_read",
 "fields": {
  "item": {"type": "text", "max": 80},
  "product": {"type": "product"},
  "question": {"type": "enum", "required": true, "choices": ["how_many", "in_stock", "low"]}}}
```

When: the owner asks what the till (Clover) says. Examples: "how many shop towels do we have on the till?", "is honey in
stock?", "what's running low?", "how many in stock?" (about the product being talked about), "can you look in clover?".

How to fill: `question` is "how_many" for a count, "in_stock" for a yes or no, and "low" for the low-stock list. `item` is the
item name as he said it, or the name of the product being talked about. When he means a product that is on the website
(the open request's product, or one in `shop.products`), also put its id in `product`: the till often names it
differently, so the shop searches the till with both.

Apply: a read of the till's saved copy. Nothing is changed.
Status: the answer, in one or two lines: the till item(s) found with their counts, or what was searched and that nothing
matched, with the next step (tell me the name the till uses).
