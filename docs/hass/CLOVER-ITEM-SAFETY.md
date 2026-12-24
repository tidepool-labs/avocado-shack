# Clover item safety: research rules vs Hass code (AGE-2237)

Source: `reports/pilot/hass/research/CLOVER-ITEM-SAFETY.md` (Duet, 2026-12-08), sections 3 (undo design) and 8 (safest
delete). One row per rule. "Before" is the code on main at e7287bdd; "Now" is this change. Line numbers are at this change.

| # | Rule (research) | Before | Now |
|---|---|---|---|
| 3.1a | Send only the fields being changed; Clover's sample body also sets `defaultTaxRates` and `isRevenue` | Builders already sent one field each (`drafts.py` set_price/set_sku/set_hidden), the create sent name/price/priceType/sku/hidden (`mapper.py:211`), but nothing stopped a wider body | `client.check_write` (`client.py:269`) refuses any item body key outside `ITEM_WRITE_FIELDS` (`client.py:266`): no revenue, id, stock or time field ever leaves, and `cost` and `defaultTaxRates` each only alone in its own call; the dry-run client uses the same check |
| 3.1b | Server-set fields (`id`, `modifiedTime`, `deleted`, `stockCount`, `itemStock`) are never written back | Not written, not guarded | Refused by the same check; a stock write may carry only `quantity` |
| 3.1c | No ETag / version check: re-read before every write and compare | Done: `apply.py` re-reads the single item and refuses a stale draft (`drafts.is_stale`, `drafts.py:81`, base = item and stock `modifiedTime`) | Unchanged |
| 3.1d | A link call with one id missing removes ALL links on the other side | `/category_items` allowed with any body (a test even sent `{"elements": []}`) | Refused unless every element names both a category id and an item id; the `?delete=true` form is allowed with exactly one such link, for the undo of a category Hass filled in and for the second step of a move (AGE-7674); it can't clear a category or an item's other categories |
| 3.1e | Category moves are two calls, not atomic | Hass only adds one link at create time | Unchanged (no move flow exists) |
| 3.2 | Per-change undo: price, name, hidden, available, sku by writing back saved values; refuse over newer values | price, count, sku, hidden, create (hide) had undo and refused newer values | Take off (hidden + available + autoManage) added with exact undo (`drafts.py:369`); delete has no undo and says so before the yes |
| 3.2 | Stock undo is only partial (sales in between) | Count undo writes the journalled value back only while the till still shows the value the draft set | Unchanged |
| 5.2 | Confirm with the single-item GET, not the list call (it can lag) | Done for every change of an existing item (`apply.py:155`); a create is found by its verified id | Delete is confirmed by the single-item GET answering not-found or `deleted: true` (`apply.py:216`); anything else is `uncertain`, never resent. A delete cut off mid-call (sender killed, STOP or close) is read back once by the next attended sender (`ApplyEngine.settle_deletes`, run by `sender.serve`) |
| 5.3 | No Clover audit log: keep our own journal (approval, before, request, response, read-back, time) | `<state>/clover/journal.sqlite3`: the draft (before, after, exact requests), an `intent` row before the call, the read-back result after | Delete journals the full item as read at the draft (name, SKU, price, type, unit, categories, count, hidden, available, autoManage) as `before` |
| 6 | 16 req/s and 5 concurrent per token; on 429 wait `Retry-After`, then back off | Reads: one request in flight, paced 0.25 s, 429/5xx retried with `Retry-After` (1-30 s) else 1, 2, 4 s (`client.py:226`) | Unchanged. Writes stay one attempt by design: each approved call is admitted once (`admission.Admission.check`), so a 429 on a write is read back and settles `failed`/`uncertain`; the owner asks again. A blind write retry is never sent |
| 6 | Inventory writes have no idempotency key; a retried create can duplicate | A create checks the SKU list right before the call and never resends | Unchanged |
| 6 | Tokens can't exclude delete | The shared key may only add the hidden TESTITEM, once | It may also delete exactly that TESTITEM, once (`admission.py:302`, own marker `singleKeyTestitemDelete`) |
| 8.1 | Read and save the full snapshot first | Draft read of the item | Take off journals the three flags it changes; delete journals the full item |
| 8.2 | Show the owner exactly what changes; get approval | Every till change is a coded draft with `yes <code>` | Same |
| 8.3 | Soft delete = one POST with only `hidden: true, available: false`; save and turn off `autoManage` | "Hide" only set `hidden` (register only; still for sale online and could be switched back by stock) | `take X off the till` / `remove X from the till`: one POST with only the changed ones of hidden=true, available=false, autoManage=false (`drafts.py:353`); a hidden item that is still for sale is found by its exact name or SKU too, and two items with that name get a which-one question |
| 8.4 | Read back and confirm the fields and `modifiedTime` moved | Read-back compares every `after` field | `available` and `autoManage` are now part of the compared values |
| 8.5 | Tell the owner to switch off Show online (API can't) | Not said | The take-off draft says it |
| 8.6 | Undo = write back saved hidden, available, autoManage | n/a | `undo <code>`: writes back exactly the saved values, refuses if any changed since |
| 8.7 | Hard DELETE only when Hass created it, never on an order, the owner says permanent, snapshot saved, single-item DELETE, never bulk, never a one-id link call | No delete at all | `delete X from the till permanently`: only an item a Hass create added hidden (journal), still hidden, never shown by any Hass change since (so it can't have been rung up: hidden items are not on the register); otherwise Hass offers the take-off. One `DELETE /items/{id}`, no body |

Known limits (follow-ups, not blockers):
- "Never on an order" is checked by proxy (added hidden by Hass and never shown by Hass since). Hass's key cannot read orders, by design. A
  person who shows the item in the Clover dashboard and hides it again is not seen.
- Show online and online-ordering descriptions are not in the API; the take-off preview tells the owner.
- Research open questions 1-14 (partial update guarantee, what a delete does to stock and links, whether GET returns deleted items) need
  the first real attended run: the TESTITEM delete is that run (`delete TESTITEM from the till permanently` + `yes <code>` in an attended
  till session).
