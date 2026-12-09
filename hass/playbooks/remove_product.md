# Take a product off the website

```json
{"name": "remove_product", "version": "1.1.0", "cues": "off|remov|delet|pull|take|drop|gone|carry|discontinu|listing|hide|stop", "executor": "product_hide",
 "tests": ["remove-product", "hp-rm-watermelon", "hp-rm-romaine", "cx-takeoff-site", "ud-undo-remove"],
 "fields": {
  "product": {"type": "product", "required": true, "ask": "Which product should I take off the website?"}}}
```

## Use when
- The owner wants a listed product gone from the website, for good or for now: "take the figs off the site", "we don't
  carry Romaine lettuce anymore", "remove the watermelon listing".

## Does NOT do
- Sold out for today, or back in stock: `availability`.
- Take an item off the till (register, Clover): `till_remove`.
- Take back the last change he made: `control` (undo).
- Many products at once ("take everything off"): never; ask which one.

## How to fill
`product` is the `id` of the product in `shop.products` that he means. If two products could match, ask which one, using
their names. If nothing matches, ask.

## Examples
1. "please take the figs off the website, we don't carry them anymore" -> product = the figs id.
2. "remove the watermelon listing" -> product = the watermelon id.
3. "figs r gone, pull em off the site" -> product = the figs id (informal but complete: no question).
4. "take it off the website" with nothing named or open -> ask_owner: which product?
5. "we're out of figs today" -> NOT this playbook: `availability`.

## Preview, apply, readback, undo, status
Preview: the list of changes ("Hide <name> from the website") and `Reply yes <code>`.
Apply: `product.hide` (the record is kept, so it can come back).
Readback: the served catalog no longer shows the item.
Undo: `undo <code>` brings it back (history.revert).
Status: "<name> is off the website now." Or, if it is not off yet, say what is waiting.

## Change log
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
