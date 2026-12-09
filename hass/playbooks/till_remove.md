# Take an item off the till, or delete it for good (Clover)

```json
{"name": "till_remove", "executor": "till",
 "fields": {
  "kind": {"type": "enum", "required": true, "choices": ["take_off", "delete"]},
  "item": {"type": "text", "required": true, "max": 80, "ask": "Which item on the till?"}}}
```

When: the owner wants an item gone from the till (the register, Clover) itself. Examples: "take the TESTITEM off the till",
"remove the figs from clover", "we stopped selling kombucha, take it off the register", "delete TESTITEM from the till
permanently". Taking a product off the WEBSITE is `remove_product`; sold out for today is `availability` or `till_item_add`
with a count of 0.

How to fill: `item` is the till item's name (or its SKU) as he said it. `kind` is "take_off" unless he clearly asks for a
permanent delete ("delete ... permanently", "for good", "forever"); then it is "delete". When unsure, use "take_off": it
can be undone, a delete cannot.

Preview: the till's change card with its code. Take off shows the register and for-sale state now and after (hidden, not for
sale anywhere, and the count no longer switches it back on), says nothing is deleted, and reminds him about the Show online
switch in the Clover dashboard. Delete says Clover can't undo it.
Apply: the existing till desk, one Clover call with only the changed fields (take off), or one single-item delete (delete).
The till desk deletes only an item Hass itself added hidden and never showed since, so it is on no sale; anything else gets
the take-off offer instead. Till changes go out only inside an open, attended till session, within the daily caps.
Readback: take off reads the item back (hidden, not for sale); delete reads that one item back and expects "no such item".
Undo: `undo <till code>` puts a taken-off item back exactly as it was. A delete has no undo; Hass keeps a copy of the item.
Status: when till writes are not connected, Hass says so plainly ("I can read the till but I can't change it yet.") and
nothing is changed.
