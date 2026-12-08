# Mark a product sold out, low, or back in stock

```json
{"name": "availability", "executor": "product_availability",
 "fields": {
  "product": {"type": "product", "required": true, "ask": "Which product do you mean?"},
  "available": {"type": "enum", "required": true, "choices": ["yes", "limited", "no"], "ask": "Is it in stock, low, or sold out?"}}}
```

When: the owner reports how much of a listed product is on the shelf. Examples: "we're out of figs", "blueberries sold out",
"strawberries are back", "only a few mangoes left".

How to fill: `product` is the id from `shop.products`. Set `available` to "no" for sold out, "limited" for low or only a
few left, and "yes" for back in stock.

Preview: the list of changes and `Reply yes <code>`. If the shelf has not been checked today, Hass first asks the usual
shelf-check question.
Apply: `product.set_availability`.
Readback: the item on the served site shows the new stock word.
Undo: `undo <code>`.
Status: "<name> shows as sold out on the website now."
