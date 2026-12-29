# Take a product off the website

```json
{"name": "remove_product", "version": "1.2.1", "cues": "off|remov|delet|pull|take|drop|gone|carry|discontinu|listing|hide|stop", "executor": "product_hide",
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
If the owner just says "delete" or "remove" with an item and the destination is unclear, ask once whether they mean
the website or the till. "Listing" is the website, like "site": "remove the figs listing" is complete, so don't ask
where. If the owner names the till, register or Clover as the destination, use `till_remove` even when the owner says
"listing". If they name both destinations, ask which one they mean. If they answer "the website", keep the same item
and quote the original removal request as evidence. A website removal is always a reversible hide.

## Examples
1. "please take the figs off the website, we don't carry them anymore" -> product = the figs id.
2. "remove the watermelon listing" -> product = the watermelon id ("listing" says where: no question).
3. "figs r gone, pull em off the site" -> product = the figs id (informal but complete: no question).
4. "take it off the website" with nothing named or open -> ask_owner: which product?
5. "we're out of figs today" -> NOT this playbook: `availability`.
6. "remove trial tea" (no "listing", "site" or "website") without a clear match -> ask_owner: "Do you mean the website or the till?"

## Preview, apply, readback, undo, status
Preview: the list of changes ("Hide <name> from the website") and `Reply yes <code>`.
Apply: `product.hide` (the record is kept, so it can come back).
Readback: the served catalog no longer shows the item.
Undo: `undo <code>` brings it back (history.revert).
Status: "<name> is off the website now." Or, if it is not off yet, say what is waiting.

## Change log
- 1.2.1 2026-12-28: "Listing" normally means the website. Honor any explicit till destination.
- 1.2.0 2026-12-11: Clarify where a removal belongs before suggesting a change.
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
