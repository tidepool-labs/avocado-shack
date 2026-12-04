# Owner dashboard: sales source qualification (T010)

Capability receipt for the owner dashboard's sales, refunds and orders (Spec Kit feature `hass-owner-dashboard`, task
T010; build issue AGE-596). Design: [OWNER-DASHBOARD.md](OWNER-DASHBOARD.md). It records which sales metrics a source
proves today, and what a future source would have to prove. It holds no shop values, no raw payloads and no credentials.

## Result (2026-12-03): no sales source qualifies

Every sales metric is **unavailable**: net item sales, discounts, refunds, completed orders, average sale, units sold,
units returned, rankings, hour/weekday views and stock runway. None is shown as zero. The dashboard's sales gate
(`hass/owner_dashboard/sales_source.py`, T013) ships with its real connector off and returns this refusal.

Checked at `tidepool-labs/avocado-shack` `main` `0e725ae4`, by reading the code only (no live read, no probe, no request
for access):

| Evidence | What it shows |
| --- | --- |
| `hass/clover/client.py` (`READ_PATH_TEXT`, docstring) | The till client can GET only the merchant record, items, item stocks and categories. Orders, line items, payments, refunds, discounts, credits and tenders are refused before a request exists (`hass/tests/test_clover_cli.py` asserts those paths are refused). |
| `hass/clover/sync.py` (docstring, `rows`) | A pull keeps a whitelist of item fields: id, name, SKU, barcode, price, price type and unit, categories, hidden, available, stock count and modified times. No order, payment, tax, cost or employee reference. |
| `hass/clover/cache.py` (`COLUMNS`) | The private till cache has exactly those item columns plus per-read stock snapshots (about 14 days). No sale event, order, refund or money movement is stored. |
| `hass/clover/pos.py`, `hass/clover/reports.py` | The till's "sold" figure is the sum of positive count drops between reads and says it includes stock edits. Dated private reports (kept about 90 days) cannot reconstruct individual sales, orders, refunds or their times. Neither is a sales source; the dashboard shows count drops only as **Observed stock decreases, not sales** (T015). |
| Existing sanitized evidence | No owner-provided sanitized sales export or already-available read-only sales report exists for this build. |

So no field, metric, adjustment rule or reconciliation reference qualifies. Item prices in the cache are today's
catalog prices, not what a sale charged, and are never used to make a sales figure.

## What a source must prove before any metric is enabled

A sales source is a separate, later decision: an owner-authorized sanitized till export or report, or a separately
approved read-only ingestion kept apart from the current inventory sync. Neither this build nor this receipt asks for
broader till access, reads a credential, or extends the sync. A future source is admitted by a new receipt here that
records, per metric:

1. **Field set.** Only the normalized fields in `sales_source.FIELDS`: source and event id, version, occurrence time,
   kind (completed sale or merchandise refund), status, order key, item id, sale unit, one recorded category, original
   sale line (refunds), currency, merchandise cents, allocated discount cents, merchandise refund cents and units. No
   customer, card, tender, employee, tax, tip or fee field; a record carrying any other field is refused whole.
2. **Definitions.** Net item sales = merchandise before discounts, less allocated discounts and merchandise refunds;
   tax, tips, fees and void or test orders excluded. A refund belongs to the moment it happened, not to its sale.
3. **Coverage.** The exact [start, end) spans the source proves complete, with gaps. Records being present never prove
   coverage.
4. **Duplicates and corrections.** A stable event id with a version: a re-import of the same version is counted once,
   a higher version replaces the lower (a later void removes the sale), and two different records with the same id and
   version leave every total touching them unavailable until resolved.
5. **Reconciliation.** For each metric to enable, an independent authoritative total (for example, the till's own
   daily report) for named ranges, matched exactly in cents, orders or units. Only metrics that reconcile are enabled;
   one that does not stays unavailable, and a clean import alone enables nothing.
6. **Freshness.** How often the source updates and the age ceiling after which it is shown as stale. The source must
   stamp its last successful update: a qualification without one is refused whole (`sales_source.NO_STAMP_REASON`).

Margin needs this plus effective-dated costs (T017, `OWNER-DASHBOARD-COSTS.md`).
