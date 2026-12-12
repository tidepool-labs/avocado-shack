# Take an item off the till, or delete it for good (Clover)

```json
{"name": "till_remove", "version": "1.2.0", "cues": "till|clover|register|pos|inventory", "executor": "till",
 "tests": ["till-take-off-ask", "till-delete-permanent-ask", "till-delete-not-permanent"],
 "fields": {
  "kind": {"type": "enum", "required": true, "choices": ["take_off", "delete"]},
  "item": {"type": "text", "required": true, "max": 80, "ask": "Which item on the till?"}}}
```

## Use when
- The owner wants an item gone from the till (the register, Clover) itself: "take the TESTITEM off the till", "remove
  the figs from clover", "we stopped selling kombucha, take it off the register", "delete TESTITEM from the till
  permanently".

## Does NOT do
- Take a product off the WEBSITE: `remove_product`.
- Sold out for today: `availability`.
- Set a till count to 0: `till_item_add`.

## How to fill
`item` is the till item's name or SKU as the owner said it. Use "take_off" for a reversible removal. Use "delete"
only for a direct request naming this item, the till and permanent deletion together in the latest message.
If the destination is unclear, ask one question about the website or the till. Keep the item for the answer.
Do not offer permanent deletion as a choice. The answer "the till" means "take_off".

## Examples
1. "take the TESTITEM off the till please" -> take_off, item TESTITEM.
2. "delete TESTITEM from clover permanently" -> delete.
3. "delete the TESTITEM from clover" (no "permanently") -> take_off.
4. "we stopped selling kombucha, take it off the register" -> take_off, item kombucha.
5. "take the figs off the website" -> NOT this playbook: `remove_product`.
6. "remove trial tea" then "the till" in response to the website or till question -> take_off, item trial tea.

## Preview, apply, readback, undo, status
Preview: the till's change card with its code. Take off shows the register and for-sale state now and after (hidden, not for
sale anywhere, and the count no longer switches it back on), says nothing is deleted, and reminds him about the Show online
switch in the Clover dashboard. Delete says Clover can't undo it.
Apply: the existing till desk, one Clover call with only the changed fields (take off), or one single-item delete (delete).
The till desk only considers permanent removal of an item Hass added hidden and has no record of showing.
The owner must check it has never been sold. Till changes require an open, attended session and stay within daily caps.
Readback: take off reads the item back (hidden, not for sale); delete reads that one item back and expects "no such item".
Undo: `undo <till code>` puts a taken-off item back exactly as it was. A delete has no undo; Hass keeps a copy of the item.
Status: when till writes are not connected, Hass says so plainly ("I can read the till but I can't change it yet.") and
nothing is changed.

## Change log
- 1.2.0 2026-12-11: Ask one question for an unclear destination and keep the answer reversible.
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2237).
