# Take a product off the website

```json
{"name": "remove_product", "executor": "product_hide",
 "fields": {
  "product": {"type": "product", "required": true, "ask": "Which product should I take off the website?"}}}
```

When: the owner wants a listed product gone from the website for good, or for now. Examples: "take the figs off the site",
"we don't carry Romaine lettuce anymore", "remove the watermelon listing".
Do NOT use this playbook when he only says it is sold out for today. That is `availability`.

How to fill: `product` is the `id` of the product in `shop.products` that he means. If two products could match, ask which
one, using their names. If nothing matches, ask.

Preview: the list of changes ("Hide <name> from the website") and `Reply yes <code>`.
Apply: `product.hide` (the record is kept, so it can come back).
Readback: the served catalog no longer shows the item.
Undo: `undo <code>` brings it back (history.revert).
Status: "<name> is off the website now." Or, if it is not off yet, say what is waiting.
