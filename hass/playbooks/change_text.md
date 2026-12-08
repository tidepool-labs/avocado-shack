# Change a product's description (or name)

```json
{"name": "change_text", "executor": "product_text",
 "fields": {
  "product": {"type": "product", "required": true, "ask": "Which product should I change?"},
  "description": {"type": "text", "max": 300},
  "name": {"type": "text", "max": 60}}}
```

When: the owner wants a listed product's words changed. Examples: "change the figs description to say they are great with
cheese", "the mango description should mention they are juicy".
If the words are for the card that is still waiting for his yes, use `add_product` again with the new name or description.

How to fill: write the new `description` in the house style: 2-3 warm, casual sentences, with no prices and no health,
organic, origin or award claims. Fill `name` only if he asked for a new name.

Preview: the list of changes and `Reply yes <code>`.
Apply: `product.edit` (description only). The live website does not take a new name on a listed product yet. Hass says
so, and that is a known gap.
Readback: the served product page shows the new words.
Undo: `undo <code>`.
Status: "<name> has its new description on the website now."
