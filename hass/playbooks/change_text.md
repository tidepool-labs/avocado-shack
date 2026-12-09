# Change a product's description (or name)

```json
{"name": "change_text", "version": "1.1.0", "cues": "descri|text|say|word|mention|name|call|blurb|tell", "executor": "product_text",
 "tests": ["hp-text-figs", "cx-text-not-notice"],
 "fields": {
  "product": {"type": "product", "required": true, "ask": "Which product should I change?"},
  "description": {"type": "text", "max": 300},
  "name": {"type": "text", "max": 60}}}
```

## Use when
- The owner wants a listed product's words changed: "change the figs description to say they are great with cheese",
  "the mango description should mention they are juicy".

## Does NOT do
- Words for the card still waiting for his yes: `add_product` again with the new name or description.
- A message at the top of the website: `notice`.
- Words on the home page or an info page: `page_text`.

## How to fill
Write the new `description` in the house style: 2-3 warm, casual sentences, with no prices and no health, organic,
origin or award claims. Fill `name` only if he asked for a new name.

## Examples
1. "change the figs description to say they're great with cheese" -> product = figs, a new 2-3 sentence description.
2. "the mango description should mention they are juicy" -> product = mango.
3. "change the description" with nothing named -> ask_owner: which product?
4. "post a notice: fresh figs are in" -> NOT this playbook: `notice`.

## Preview, apply, readback, undo, status
Preview: the list of changes and `Reply yes <code>`.
Apply: `product.edit` (description only). The live website does not take a new name on a listed product yet. Hass says
so, and that is a known gap.
Readback: the served product page shows the new words.
Undo: `undo <code>`.
Status: "<name> has its new description on the website now."

## Change log
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
