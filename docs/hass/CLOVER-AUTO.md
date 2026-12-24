# New items and changes into Clover, in batches

Status: kind A (barcode and SKU), new items (kind B), hiding (kind C), names (kind N), categories (kind G), moving one item (kind M), new categories (kind K) and counts (kind D) are built and off; the other kinds are a design. Nothing here writes to Clover until the owner approves this exact process and the write go-live in CLOVER.md is done. [CLOVER.md](CLOVER.md) stays the rule book; where this page asks for something it does not allow today, the section "What would have to change" says so.

## The idea

Hass prepares, a person says yes, the till changes, Hass reads it back. Today that is one change per yes. For a folder of a few hundred photos that is too slow, so this adds one thing: **a batch**. A batch is a list of changes of one kind, shown in full on one private page, approved with one code, and undone with one code.

What can run by itself, because it changes nothing on the till: reading Clover every hour, reading barcodes from photos, matching, preparing batches, checking results, and the report of what does not fit.

What always waits for a person: every write to Clover.

## The path of one product

1. **Photo in.** The barcode is read from the photo; the label gives brand, name and size.
2. **Match.** Barcode first, against the till's barcode field. Then brand, name and size, which only ever *suggests*. The verdict is one of: `linked`, `ask` (two or more candidates, or the label and the till disagree), `not on the till`.
3. **`linked`:** the website item is joined to the till item in the private link table. No till change.
4. **`ask`:** goes on the choice page with the photo and every candidate. Nothing else happens until someone picks.
5. **`not on the till`:** a row in the next "new items" batch, with no price. A person types the price.

## The five kinds of batch

| Kind | What it changes | Where the value comes from | Undo |
|---|---|---|---|
| A. Barcode and SKU | `code` where it is empty; `sku` where it is empty | barcode: read from the photo twice, with a valid check digit; SKU: Hass's own scheme | put back the empty value, only if nobody changed it since |
| B. New items | a new item, **hidden**, with name, price and SKU. Its barcode follows in a kind A list made from the result, because a barcode never travels with a price, and its category in a kind G list | name and size from the label; **price typed by a person** | hide it again if it was shown (never delete) |
| C. Hide | `hidden` only, and only from showing to hidden; showing an item stays its own yes | a person's list | show it again |
| N. Names | `name` only; never a name another till item has | a person's list, or `rename X to Y on the till` | the old name |
| G. Categories | an item's category, only when the till says in full that it has none (an answer without its categories is no proof; they are compared by id, not by name); the category must exist on the till, and still have the name the owner approved when the item goes in (G, M and L: Clover links by id) | a person's list, or `put X in Y on the till` | take the item out of that one category again; the item and the category stay |
| M. Move | one item from its one category to another, by text only: `put X in Y on the till` when it is in one already. Two steps, first in, then out; a stop in between leaves it in both. Gate 7 says when it can end in none | a person's words | the same two steps back, or only the first one's |
| K. New categories | an empty category, by name; never a second one with a name the till has | a person's list | none: Hass never deletes a category. An empty one changes no item, and a person can delete it in Clover |
| R. Category name | another name for one category, by text only: `rename category X to Y on the till`. Its items stay in it: Clover links them by id. Never a name another category has. Any change of a category between the two looks stops it, its order or deleted mark too; which items are in it is not read, a rename can't change that | a person's words | the old name back, when it still has ours |
| L. Label | one label (Clover's API: tag) on one item or off it, by text only: `label X as Y on the till`, `take the label Y off X on the till`. Only a label the till has; its other labels stay. Refused when the till does not say in full which it has | a person's words | the reverse, when its labels are still ours |
| T. Tax | the till's usual tax on one item, or none, by text only: `charge tax on X on the till`, `charge no tax on X on the till`. Refused for an item with a tax rate of its own, or when the till does not say it in full. Which goods are taxed is the owner's decision; Hass suggests nothing | a person's words | the setting from before, when it is still ours |
| O. Choices | one set of choices the till has (Clover: modifier group, for example Slicing: whole or sliced) on one item or off it, by text only: `add the choices Y to X on the till`, `take the choices Y off X on the till`. The preview lists every choice with its price and how many the cashier has to pick. If any of that is different at the last look, nothing is sent. The item's other sets stay. Hass doesn't make a set, change one or type a price in one. Refused when the till does not say it in full | a person's words | the reverse, when the item's sets are still ours |
| D. Counts | the stock count, and nothing on the website | a person's shelf count with the moment he counted, never a guess from a photo. An item sold or counted after that moment is refused on the list, and skipped and named if it happens before its row is sent | the old count, unless the count changed since; none for an item the till did not count before |
| E. Prices | `price` | **typed by a person**, never read from a photo or a website | the old price, unless it was changed since |

Order of introduction: A, then B, then C. E stays one change per yes until the first three have run cleanly for a month. D may be a list from the start (captain's ruling of
2026-12-23): a row sold since it was counted is refused or skipped, and an undo puts the old count back.

## Rules every batch follows

- **One kind per batch, at most 25 rows.** Barcodes and prices never travel together.
- **The page shows every row**: photo, name on the till, value now, value after. A row that is unsure is not on the page; it is on the choice page.
- **The yes covers exactly that page.** The code is made from the full content. One changed row means a new page and a new code. A code works once and expires at the end of the session.
- **Rows can be struck out before the yes.** The rest gets a new code.
- **Each row is checked again just before it is sent.** If the till item changed since the page was made, that row is skipped and reported; the others go on.
- **Each row is read back.** A row is done only when Clover shows exactly the approved value. Clover's reads can lag a moment, so a read-back that does not match is read again after 1 and 3 seconds; the write is never repeated.
- **The first wrong or unclear read-back stops the batch.** Nothing is resent. The report says which rows are done, which are not and which are unclear.
- **The daily cap still counts rows**, not batches.
- **Nothing is ever deleted.** Clover's delete is permanent; hiding is not.

## Safety gates

1. The write session is opened by the operator, for a set number of minutes, and closes by itself. The existing STOP and FENCE markers end it at once.
2. The write key is a separate key from the read key, and only the sender loads it.
3. Allowed fields per kind are fixed in code: a batch of kind A cannot carry a price.
4. A barcode is written only if no other till item has it. A barcode that is already on two till items is a question for a person.
5. A new item is refused if the till has an item with the same barcode, or the same name, hidden ones included.
6. The private state is backed up before the session, and the restore is proven first.
7. One sender at a time: a batch is admitted once, under the same lock that covers its checks and its writes, so two workers can never send the same batch or give two items one barcode. Someone can still edit Clover by hand at the same moment. Clover offers no lock and no conditional write against that, so: the approval text asks that nobody edits items until Hass answers; inside the send, after the connection is up, the item and then the whole till are read once more, so a name or number somebody else used by then is seen and the row is skipped, as is an item that changed; and after each row Hass reads the till again and stops the batch if a second item has the same barcode, SKU or name, or if anything else was edited meanwhile: on this item, on any other, or on a row this batch wrote before (a sale does not count as an edit). **Accepted limit** (last paragraph of the spec, `specs/work-flow/work/HASS/inventory-pipeline-1222.md`): what stays open is the one round trip between the last look and the write, forward and undo. Per kind:
   - A, barcode or SKU: a value somebody types into the same empty field of the same item in that moment is replaced without a warning, and an undo empties the field.
   - C, hide: nothing is lost; the other person asked for the same state.
   - N, name: a name somebody saves on the same item in that moment is replaced without a warning.
   - M, move: a category somebody adds in that moment stays. But when somebody takes the item out of the category it goes to, in the round trip of the second step, Hass takes it out of the other one and it is in none (forward and undo). The read-back shows it, the answer names the item, and `put X in Y on the till` puts it back in one.
   - G, M (first step) and L read the name of the category or label last, after the whole till, so that nothing goes into a renamed one. For the item itself that adds this one small read to the open round trip; these rows only add a link, so an edit of the item in that time stays, and the read-back stops the list and names it.
   - D, counts: a sale, or a count changed in Clover, is missing from the count. Up to the last look it stops that row.
   - G, category: nothing is lost. If somebody puts the same item in another category in that moment, it is in both; the read-back stops the list and names it.
   - B, new item: if somebody adds the same one in that moment, the till has two. The check after the write stops the list and names it; ours is still hidden, and Hass deletes nothing.
     Hass looks three times over about four seconds after every row with a new item, name, SKU or barcode, and again at every later row for all rows done. A double that
     Clover shows later than that is not found; the answer says so and asks the person to look.
   - T, tax: nothing is lost. It is on or off, so somebody who changes it in that moment asked for the same. A tax rate of its own that somebody adds stays; the read-back stops and names the item.
   - O, choices: nothing is lost. If somebody changes a choice or its price in that moment, the item gets the set as he changed it, on every item that has it. The read-back reads the set again too: anything else than what was approved, or not said in full, is not "done"; it names the item and gives the sentence that takes the set off again. A set he adds to the item or takes off stays that way; the read-back stops and names the item.
   - L, label: nothing is lost. A label somebody changes in that moment stays changed, and the read-back stops and names the item.
   - R, category name: a name somebody gives the same category in that moment is replaced without notice, as with N. A category somebody makes with the new name is a double, as with K below.
   - K, new category: the same as a new item. The till then has two with one name, ours still empty; the check after the write stops the list and names it. A read can show ours
     and not yet the other one, so Hass looks three times over about four seconds, and again at every later row for all it made. A double that Clover shows
     later than that is not found; the answer says so and asks the person to look.

   The approval text and the page say so for their own kind, the go-live question to the owner says so, and `test_a_save_while_the_write_is_on_its_way` and `test_the_one_round_trip_per_kind` pin it.

## Undo

`undo <batch code>` prepares the reverse batch from the journal: the values before, row by row. It is a batch like any other, with its own page and its own yes. A row that no longer holds the batch's value is left alone and listed; the undo shows the value now and after, so a value somebody typed again himself is seen before the yes. A new item is hidden, not removed. A first count on an item that had none cannot be undone; the page says so before the yes.

## What stays attended, always

Prices, first counts, anything with two candidates, showing an item at the register for the first time, and any row that ended unclear.

## What changed in CLOVER.md for kind A

- **Barcodes.** Hass writes `code` in one case: an empty barcode field, filled with a barcode read from the shop's own photo.
- **Off for now:** Graham chose a yes for every single change (2026-12-23). A list with more than `clover.listRows` changes (1 by default) is refused when it is offered and again at the yes.
  The prepared rows go one by one instead: `cli.py batch queue --file lists.json --out DIR --host host.json` stores them, and the owner says `next till change`. Each is built again from the till as it is
  now and has its own yes. A prepared change that was sent, or got a no, is never offered or sent again, even from another preview code for that same row or after undo. A different change to the same item is still eligible. What no longer fits the till is counted and left out. Barcodes (they need the photo) and new items (a person types the price) can't be queued.
  Till change and undo previews by text first check the private owner and open window. They use the read key and can't send a change. After connecting, Hass checks the same window again before each request, including later pages and retries. Closing the window or stopping it blocks the next request; it cannot take back one already sent. If the window changes, the owner asks again.
- **One yes, several rows.** The admission is bound to the whole list and spent row by row.
- **The daily cap** counts rows. It stays 20 by default; the operator sets `dailyWriteCap` to 25 for a batch day.

## Using the lists

The input is a private JSON file (mode 600): `{"kind": "A", "rows": [...]}`. A row is `{"id", "name", "code", "reads": [two readings], "photo": path}` or
`{"id", "name", "sku": true, "category"}`; for kind C `{"id", "name", "hidden": true}`; for kind N `{"id", "name", "to"}`; for kind G `{"id", "name", "category": "its name on the till"}`; for kind K `{"name"}`; for kind B `{"name", "price": "12.50", "category", "code", "reads", "photo"}` (a price can also be `"3.99 per lb"`), where the last four may be missing and a row without a price is refused. `id` and `name` are the till's. One row that is not certain refuses the whole list.

```text
python3 -B hass/clover/cli.py batch rehearse --file rows.json --out DIR --host host.json   # cached till, no key, nothing sent
python3 -B hass/clover/cli.py batch offer --file rows.json --out DIR --host host.json      # only in an open attended session
python3 -B hass/clover/cli.py batch show --code CODE --out DIR --host host.json            # what happened to each row
python3 -B hass/clover/cli.py batch show --code CODE --file rows.json --out DIR --host host.json   # after new items: also writes their barcode list
```

`--strike 3,7` leaves rows out; the rest gets a new code. The owner answers `yes CODE` in his own chat, and `undo CODE` prepares the reverse list.
To end a running list at once: `cli.py session stop`. A chat `stop changes` waits for the running list, because the list holds the journal's lock.
A row that could not be read back stays unclear and is never sent again; a person looks at that item on the till.

## Order of work, once approved

1. Build kind A with the fixture till, including the stop, skip and undo cases.
2. Rehearse on the installed version with writes off: the page, the yes, the report.
3. First live write: **the approved test item**, attended, with its read-back and its undo. This is the standing hold on Clover writes ("test item first") and the write go-live rule in CLOVER.md. Approving this page does not lift it. The owner has also said he would rather not test on made-up items; only he can decide to start with a real item instead, as a separate decision.
4. Then a batch of **five real items**, chosen by the owner, attended, read back in Clover.
5. If all five are right, batches of up to 25. Then kind B, starting with five again.

## How we know it works

The private tracker shows for every product: photo, listing, linked, live, and the till state. Every row that was skipped, refused or unclear is a line there with its cause, and a cause seen twice gets its own fix and test.
