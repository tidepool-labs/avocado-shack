# Clover TESTITEM inventory proof

**Attended only: G must watch the whole step. No agent runs it.** Start only
under the separately approved Clover write go-live in [CLOVER.md](CLOVER.md),
after a clean read-only day. G handles the separate write-token setup. Use
Mike's private owner chat. Check that TESTITEM is unused and that `pantry` maps
to an existing till category before starting. The price and count below are
made-up test values, not store inventory.

Send these in order, one at a time. For each, inspect the preview before the
same owner replies `yes <code>` (replace `<code>` with that preview's code).
Wait for “Done, and I read the till back” before sending the next sentence.

1. `new till item: TESTITEM, 1.23, pantry` — The preview should show TESTITEM,
   a new SKU, the test price and the mapped category (not “none”), with no
   count yet and no website change. The read-back reply should confirm the
   item and its SKU.
2. `set TESTITEM to 7` — The preview should show that same item and the count
   changing from not counted to 7, with no website change. The read-back
   reply should say it now shows 7.
3. `hide TESTITEM on the till` — The preview should say showing → hidden for
   that same item. The read-back reply should say it is hidden. Leave it hidden;
   do not make another change to the item. G checks that it is not findable
   on the register.

Stop if a preview differs, a write is refused, or the outcome is uncertain.
G reconciles it before anything else is sent; don't resend an uncertain write.

From the repo root, the operator checks private, quiescent state (or its
private offline copy), using the matching host configuration:

```text
python3 -B scripts/hass/clover_write_readiness.py --host <private-host-config> --for inventory
```

Require exit 0, `result: pass` and `testitem_inventory: ok` before moving on
to any real item. This command reads local evidence; it doesn't contact Clover
or verify the register itself. Keep the journal and receipts private.

## AGE-305: one-off existing-key permission trial

This is a different test from the inventory proof above. No site, category or
count change is in scope. Only after review, green CI, and a verified guarded
runtime cutover, back up the private host config and enable `singleKeyTestitem:
true` for production alongside `writes: true`, `liveApproved: true`, and
`writeMode: live`. Omit `writeTokenFile` and leave the configured `tokenFile`
untouched. `host.py check` reports the mode without opening the Clover key;
the write-readiness report will say `testitem-only`, not ready for general
inventory writes. Require a clean read-only day and a clear target first.

- With G attending and native Clover cleanup available to him, use the existing
  attended sender (`hass/clover/cli.py session run --minutes 5 --host <host>`).
  Do not clear STOP or a pause to run the test. From another terminal,
  `session status` shows `open: false` and `authority: none` by design (only
  the sender holds authority); require `chatOpen: true` before sending, which
  is what the chat worker sees. In the private owner chat use
  `new hidden till item: TESTITEM, 1.23` with no category. Compare the exact
  preview (name, generated SKU, $1.23, hidden, not counted, no category or site
  change); the same owner replies `yes <code>` only if all match.
- Require the applied receipt and a live, matching hidden read via
  `hass/clover/cli.py item --host <host> --code <code> --hidden yes`. Keep IDs,
  codes and receipts private. On a 401/403 close the session and stop: the key
  did not authorize the write. On ambiguity close and reconcile; do not resend.
- Close the sender and verify FENCE is present. Till undo proof (AGE-2389, G 12-09: "Yes: allow the price-change
  and undo test on TESTITEM only, then delete it"), in the same attended session, BEFORE the delete: the owner sends
  `change the price of TESTITEM to 1.24`, checks the preview ($1.23 -> $1.24, TESTITEM and its generated SKU) and
  replies `yes <code>`; the read-back must say $1.24. Then `undo <code>` (that change's code), checks the preview
  ($1.24 -> $1.23) and replies `yes <code2>`; the read-back must say $1.23. The shared key may do each once, only on
  the item its own create added (journalled item ID and SKU), price only, one call each; the undo must reverse that
  applied change exactly. Removing the trial artifact (AGE-2237): in an attended session
  like the one above, the owner sends `delete TESTITEM from the till permanently` in the private owner chat,
  checks the preview names TESTITEM, its generated SKU and "for good", and replies `yes <code>`. The shared key
  may do this once, only for the item its own create added (matched by the journalled item ID and SKU, not by
  name); Hass sends one single-item DELETE and settles it applied only when its read of that ID finds nothing.
  G may instead remove it natively in Clover (match by receipt ID and SKU; leave it alone if it has changed).
  Either way, run the same receipt-bound item read again: only `read: not-found` verifies removal; a transport
  or auth failure does not. Restore the prior host settings and verify the read-only path.
  Never reset the journal's one-attempt record. A passed trial does not authorize
  edits to existing inventory or publication of the salt listing.
