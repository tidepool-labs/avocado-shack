# Historical cost and margin on the owner dashboard

## What the dashboard can show

There is no qualified cost feed. The private dashboard therefore reports that cost and margin
are unavailable. [Measured sales](OWNER-DASHBOARD-SALES.md) also need a qualified source.
No purchase notes, intake records or live till records were opened to make this decision.

* The fields kept by `hass/clover/sync.py` and `hass/clover/cache.py` exclude purchase cost.
  The price on a stock row is a catalog price.
* The private cost commands in [COMMANDS.md](COMMANDS.md) save a purchase by website
  product and pack count. The save time in `hass/memory.py` does not establish when a unit
  cost applied to a particular till item. Listing intake and suggested prices from
  `hass/margins.py` cannot establish that history either.
* No qualified source supplies original recognized costs for adjustments. Their signed
  revenue stays in the uncovered amount. No adjustment receives an inferred cost.

## Evidence required for each figure

`owner_dashboard.margin` accepts only a separately qualified source with an update time,
freshness limit and the same currency as the sales projection. Each unique record must
match the permitted fields in `COST_FIELDS`. An extra field such as invoice text, a float
cost or an ambiguous record ID disqualifies the batch.

A sale needs reconciled units and one verified, retained cost for its exact till item
and sold unit. Each cost must have `verified=true` and `forgotten=false` explicitly.
The start is inclusive and the end is exclusive. An undated, ambiguous
or unverified match leaves a gap. A cost never extends beyond its source's last update.
Each result keeps the last successful cost update and its freshness separate from the
sales coverage, even when the costs cover every line. Recent sales cannot refresh an older cost.

Covered net item sales minus cost of goods gives gross profit. The weighted margin
divides that profit by positive covered net item sales. Only display values are rounded.
The dashboard separates costed lines from all counted lines, keeps the signed amounts
on each side and explains the omissions. A whole-period shop margin requires every
line and full sales coverage. A period with no priced lines has no measured profit.
