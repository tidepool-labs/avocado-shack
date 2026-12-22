# Owner dashboard: cost source qualification (T017)

Capability receipt for the owner dashboard's costed margin (Spec Kit feature `hass-owner-dashboard`, task T017; build
issue AGE-596). Design: [OWNER-DASHBOARD.md](OWNER-DASHBOARD.md); sales receipt:
[OWNER-DASHBOARD-SALES.md](OWNER-DASHBOARD-SALES.md). It records which purchase costs may be used for historical gross
margin today, and what a future cost source would have to prove. It holds no cost values, no note text, no raw payloads
and no credentials.

## Result (2026-12-04): no cost source qualifies

Costed margin is **unavailable**: per-item and combined gross profit, weighted margin and cost coverage. None is shown
as zero. The dashboard's cost gate (`hass/owner_dashboard/margin.py`, T019) ships with no source: `current_costs()`
returns this refusal. Margin also needs qualified sales, and none qualifies either (T010).

Checked at `tidepool-labs/avocado-shack` `main` `b5d2f8c6`, by reading the code only (no live read, no probe, no request
for access, no saved note opened):

| Evidence | What it shows |
| --- | --- |
| `docs/hass/COMMANDS.md` (`cost`, `costs`, `margin`) | The owner can save what he paid for one purchase of a website product (`<pack cost> for <units>`) as a private note. A new cost replaces the old one; `margin` uses the saved cost for a price suggestion only. |
| `hass/memory.py` (`remember`, `correct`, `forget`, `history`) | Each note is a `cost.<product id>` row with the time it was **saved**. A correction marks the old row superseded at the time of the correction; `history` returns values of active rows only; `forget` blanks the value of every row of the key. So there is no effective date, no kept history of superseded costs, and a forgotten cost leaves nothing to use. |
| `hass/conversation.py` (`PRIVATE_PREFIXES`) | Cost notes are private: never sent to the interpreter or shown on the site. Nothing here changes that. |
| `hass/margins.py` | A pure calculator from a pack cost, a unit count and shrink to a cost per sellable unit and a suggested price. It stores nothing and is not a cost record. |
| Item identity and unit | A note is keyed by the **website** product id, not the till item id a sale line carries, and by pack count, not the sold unit (each, lb). No explicit product-to-till link qualifies yet (T021-T022). |

So no cost record qualifies for historical margin: the time a note was saved is not the time the cost took effect, the
superseded values are not kept, the note is not linked to a till item, and its unit is a pack, not the sold unit. A
current note is never applied to earlier sales. A present-day cost shown as context outside historical results would
need its own owner decision; this build does not show one.

## What a cost source must prove before margin is enabled

A cost source is a separate, later decision (for example an owner-maintained, effective-dated cost ledger, or a
qualified supplier-invoice import kept apart from the chat notes). Neither this build nor this receipt asks for one,
reads a credential, or changes how notes are stored. A future source is admitted by a new receipt here that records:

1. **Field set.** Only the fields in `margin.COST_FIELDS`: source and record id, till item id, sold unit, effective
   from and to, exact unit cost in cents per sold unit, currency, verified and forgotten flags. No note text, supplier,
   invoice or pack description; a record carrying any other field is refused whole.
2. **Effective dates.** Each cost has an explicit effective start (and an end, if it stopped applying). A record with
   no effective start is an undated note and never matches a sale; capture time is not a substitute. Two costs in force
   at once for one item and unit leave the line uncosted, never averaged or picked.
3. **Identity and unit.** A verified explicit link to the till item and the unit it is sold in. An unverified match or
   a cost for another unit leaves the line uncosted; names are never joined.
4. **Returns.** Whether a return gives back the original line's recognized cost. Only with that policy, and only for a
   refund linked to its original sale line (same item, same unit), is cost reversed, at the original sale's cost. Any
   other refund stays outside the costed subset.
5. **Freshness.** The source stamps its last successful update; a batch without one is refused whole
   (`margin.NO_COST_STAMP`). No cost is assumed to continue past that stamp.
6. **Currency.** One currency, the same as the qualified sales source; otherwise margin stays unavailable.

With a qualified source, margin covers only the costed lines: gross profit = covered net item sales - covered cost, the
weighted margin = covered gross profit / covered net item sales, and the page states costed lines of all lines, the
sales covered and not covered, and each gap's reason. A whole-shop margin is shown only when every line is costed.
