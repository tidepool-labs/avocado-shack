# Hass owner dashboard

A private, read-only owner view of the shop's till inventory, and later of sales, margin, website and Hass activity where
a source qualifies. Built from the Spec Kit feature `hass-owner-dashboard` (spec, plan, tasks, data model, owner-view
contract and validation guide) under build issue AGE-596. Code: `hass/owner_dashboard/`. Boundary tests:
`hass/tests/test_owner_dashboard_access.py`. Test data: `hass/tests/owner_dashboard_fixtures.py` (synthetic only).

## State: switched off

Hass has no owner sign-in today, so the dashboard ships **switched off**: no route, no served page, no enrolled owner.
The default `hass.owner_dashboard.OFF` opens nothing; only an explicit `enabled=True` with at least one enrolled owner
switches it on, and nothing wires that yet. Enrolling an owner, choosing the sign-in and any phone access are later owner
decisions, each separate from this build. Nothing here is on the public site or in the site publish set, and the
boundary test fails any PR that makes the storefront, the site generator, the publish path or a deploy unit name it.

## Boundary rules

- Read only to Clover, the website and Hass records: dashboard modules import only the reviewed read modules in
  `ALLOWED_HASS_IMPORTS` (the private till cache, opened with sqlite `mode=ro`, and pure helpers), never the writers
  of those modules (`HASS_WRITERS`, checked against each module's source) or their private names, and no outbound
  transport. They never call the till, the sync, a report writer, the publisher or a release step.
- Missing or unqualified data is shown as unavailable, never as zero. Exact sales, refunds and costed margin stay
  unavailable until a source is qualified (tasks T010 and T017); none is today.
- No customer, payment, staff or private cost values in this repository, its fixtures or its logs.

## Access (T003, T005)

`hass/owner_dashboard/views.handle()` is the one entry point; nothing mounts it yet. Every request meets the owner gate
(`hass/owner_dashboard/access.py`) first, before any source is read:

- Only the configured sign-in says who is asking. Hass has none, so the default `NO_SIGN_IN` denies everyone. Request
  headers (`X-Forwarded-User`, `Remote-User`, `Authorization`, cookies), client addresses and URL secrets are never
  an identity, and a sign-in that hands back a plain string or dict instead of a verified `Session` is refused.
- A request passes only for an enrolled, unrevoked owner with a live session, checked again on every request, so a
  revocation (`DashboardConfig.revoked`) or an expiry ends access mid-session. Principals never appear in a page, a
  repr or a log; the only thing to log is the categorical outcome.
- Every denial is the same fixed 403 whatever the reason, method or path. After the gate: GET and HEAD only (405),
  registered routes only (404), declared parameters only, each once and valid (400). No response echoes the request.
  A HEAD answer has GET's status and headers and never a body, denials and errors included.
- Every response is `no-store, private`, `noindex`, `no-referrer`, framing refused, and a content policy that allows
  no third-party script, font, frame or form target. A failing read is shown as a fixed "not available" page.
- View handlers are private and demand a `Grant`, which only the gate can make.

## Pages (T009)

Two pages, both behind the gate and both read only. Proof: V02 page journey in
`hass/tests/test_owner_dashboard_inventory.py` (`InventoryPages`), V01 additions in the access test.

- **Overview** (`/`): page links, the persistent period selector with its exact Pacific range and comparison basis,
  and the inventory card marked **Current snapshot**: the last good read and its age, tallies, out then low alerts
  (visible, available items only; hidden and unavailable never alert), the no-count group kept apart, and links into
  the list. Sales, Margin, Website and Hass activity each say why they are not available; none shows an empty number.
- **Inventory** (`/inventory`): every item of the snapshot, 50 rows a page with Previous/Next links that keep the
  search, filters and sort. Search by name, SKU or barcode; filter by category, count status and till visibility;
  sort by name, count (unknown counts last) or category. Statuses are words (Out, Low, In stock, No count, Count
  unreadable, Count withheld); a missing count is never 0. Bad or out-of-range values are a fixed 400.
- The period selector is carried between pages but never changes the inventory. Expired (over 24 h) or unknown-age
  counts are withheld on both pages; another till's cache shows nothing at all.
- Pages are `templates/overview.html` and `templates/inventory.html` filled with escaped text. The one stylesheet,
  `static/dashboard.css`, is inlined and allowed by its SHA-256 hash in the content policy (no `unsafe-inline`), so a
  page loads nothing from anywhere else. The only form is the inventory search: GET, to the same page.

## Sales gate (T010, T011, T013)

No sales source qualifies today ([OWNER-DASHBOARD-SALES.md](OWNER-DASHBOARD-SALES.md)), so the gate
(`hass/owner_dashboard/sales_source.py`) ships with its connector off: `current()` is a refusal and every sales figure
is unavailable, never zero. Proof: V04 in `hass/tests/test_owner_dashboard_sales.py`, against a hand-written reference
of invented records. For a later, separately admitted source the gate:

- takes only the allowlisted normalized fields; a record with a customer, card, tender, employee, tax or tip field, a
  float amount, a naive time, another currency or another source refuses the whole batch, without echoing it;
- counts each source line once: re-imports collapse, a higher version replaces a lower one (a later void removes the
  sale), and two different records with one id and version leave every total touching them unavailable;
- enables a component (merchandise, discounts, refunds, orders, units, returned units) only when it is claimed and
  matches every independent reference total exactly; a clean import alone enables nothing;
- counts only inside the source's proven coverage (partial coverage is a labelled subtotal), puts a refund at the
  Pacific moment it happened, counts distinct orders, and keeps units per recorded unit, never added across units.

## Sales figures (T014)

`hass/owner_dashboard/sales.py`, shown on the Sales page (T016). It only combines what the gate lets through, so today every
figure, ranking, chart bucket and hour/weekday slot is unavailable with the gate's reason. Proof: V04 in
`hass/tests/test_owner_dashboard_sales_figures.py`, against a hand-worked reference of invented records.

- Net item sales = merchandise − discounts − refunds; average sale = net item sales / completed orders (exact, rounded
  only on the page; unavailable at zero orders); net units = units sold − units returned, per recorded unit. A combined
  figure is unavailable, with the missing part's reason, when any part is; never a part filled with zero.
- Each figure is compared with the preceding comparable range through the shared rules (both ranges fully covered on
  one basis, no percent against a zero or negative baseline, All time not applicable). A source that lags the page
  instant gives a labelled partial subtotal and no comparison.
- Rankings by item or recorded category use net item sales over the covered part, ties by key. A refund ranks under its
  item, else under the item of the original line it names; a line linked to no item stays in the total and is reported
  as unattributed, never ranked. Chart buckets follow the period's grain; hour of day and weekday use the Pacific
  occurrence time.

## Stock movement and runway (T012, T015)

`hass/owner_dashboard/movement.py`, shown on the Sales page (T016). Proof: V03–V04 in
`hass/tests/test_owner_dashboard_movement.py`, against hand-written expected values for invented reads and sales.

- **Observed stock decreases — includes stock edits; not sales.** Read only from the till cache's own per-read counts
  (same till only, reads no newer than the snapshot shown). Only positive drops between two consecutive reads that both
  hold a good count, at most 35 minutes apart, and whose whole interval lies inside the period; a drop over a period
  boundary, a gap or a missing count is left out, and a restock is never a negative sale. Coverage lists the covered
  read intervals and the gaps; a gap is never zero.
- The cache keeps no unit per read, so a pair counts only when the item's till record has not changed since the pair
  began; an item with no such pair is listed as excluded, never as a zero decrease. Totals are per unit, never added
  across units. Withheld (expired or unknown-age) counts show no decreases at all.
- **Runway** is an estimate only from reconciled sales units (the sales gate): all 28 completed Pacific days before
  today proven covered, no conflicting revisions, every sale line in the item's own counted unit; runway = current
  count / (gross units sold / 28), returns not netted. Out of stock shows out. No sales source qualifies today, so no
  item has a runway, and the stock-decrease proxy never stands in for one.

## Sales page (T016)

`/sales` in `hass/owner_dashboard/views.py` with `templates/sales.html`, linked from every page and keeping the period.
Proof: V03–V04 and V07 through the page in `hass/tests/test_owner_dashboard_sales_page.py` (a reconciled fixture and the
no-source state), slow movers in `hass/tests/test_owner_dashboard_movement.py`, and the V01 checks over every route.

- Two separate panels. **Measured sales** come only through the sales gate (a `sales` source; absent, the refusal).
  With no qualified source (today) the panel says so in one paragraph and shows no amount, chart, ranking, slow mover or
  runway. With a reconciled source: every figure with its coverage (state, covered dates, gaps, source freshness, last
  update; "Withheld" when the stamp cannot be trusted), the earlier comparable value and the change; the chart is a
  data table of written amounts with a bar per bucket (no script, no inline style) and a text summary, never an empty
  chart; item and category rankings (unlinked lines reported, never ranked); hour and weekday tables in which slots the
  period does not reach say "not in the period", not zero; slow movers; days of stock left.
- **Slow movers**: items on the till with a quoted count and positive gross units over the covered part of the period,
  lowest average units per covered day first, within one unit. Items with no sale line are "no recorded sales in the
  covered dates"; the page never says "never sold". Lines in another unit leave the item uncertain.
- **Observed stock decreases — includes stock edits; not sales**: the till's own reads only (All time from its earliest
  read), with covered intervals, per-unit totals, the items left out and why, and no money. No covered interval is a
  gap, not a zero total.

## T001 — go receipt (2026-12-03)

| Prerequisite | Disposition |
| --- | --- |
| Implementation admission | **GO.** G assigned the dashboard build on 2026-12-03 (issue AGE-596): owner-only, behind an existing owner login or shipped switched off; Clover read-only; no publication beyond the normal on-merge deploy. This is the separate implementation admission the plan asked for. |
| First live Clover write with readback and undo | **Still held by the Hass lead; does not gate this build.** The dashboard never writes to the till, and the later, specific AGE-596 instruction governs over the design-time sequencing note. Not re-verified in this run. |
| Base | `tidepool-labs/avocado-shack` `main` at `bccf046e51ed97ccc75cdbc7452b3601f0194d55`; source assumptions rechecked there (cache schema, `mode=ro` reads, publish allowlist). |

## Source decisions

| Source | Decision | Owning task |
| --- | --- | --- |
| Till inventory | Use the existing private, same-till cache snapshot with its freshness rules (fresh to 20 min, no counts after 24 h). A missing count is not zero. Never trigger a sync. | T008 |
| Stock movement | Observed count decreases only, labelled as including stock edits, never as sales. | T015 |
| Sales, refunds, orders | Unavailable: the cache holds no orders, payments or refunds. Needs a separately qualified read-only source. | T010 |
| Purchase costs, margin | Unavailable: the owner's cost notes are undated pack costs per website product, not effective-dated unit costs of a till item (`OWNER-DASHBOARD-COSTS.md`). Needs a separately qualified cost source and qualified sales. A current note never fills history. | T017 |
| Website catalog | Explicit-link local comparison; "live" only from an existing served-revision receipt. No page-view source. | T021–T022 |
| Hass activity | Allowlisted categories, statuses and times only; never raw operation text or messages. | T021, T023 |

## Progress

| Phase | Tasks | State |
| --- | --- | --- |
| 1 Setup | T001 receipt, T002 skeleton and fixture factory | merged (#749) |
| 2a Foundations | T004, T006 Pacific periods and per-metric coverage (`periods.py`, `coverage.py`; V03 in `hass/tests/test_owner_dashboard_periods.py`) | merged (#750) |
| 2b Foundations | T003, T005 owner access gate and request handling (`access.py`, `views.py`; V01 in `hass/tests/test_owner_dashboard_access.py`) | merged (#751) |
| 3a Inventory (MVP) | T007, T008 read-only current inventory adapter, statuses, alerts, search and stable paging (`inventory.py`; V02 in `hass/tests/test_owner_dashboard_inventory.py`) | merged (#752) |
| 3b Inventory (MVP) | T009 overview, inventory page and styles (`views.py`, `templates/`, `static/dashboard.css`; V02 page journey and V07 warm loads in `hass/tests/test_owner_dashboard_inventory.py`) | merged (#753) |
| 4a Sales gate | T010 sales source receipt (`OWNER-DASHBOARD-SALES.md`: none qualifies), T011 V04 cases and T013 gated normalization and reconciliation with the connector off (`sales_source.py`; `hass/tests/test_owner_dashboard_sales.py`) | merged (#754) |
| 4b Stock movement | T012 V03–V04 movement and runway cases, T015 observed stock decreases and gated runway (`movement.py`; `hass/tests/test_owner_dashboard_movement.py`) | merged (#755) |
| 4c Sales figures | T014 net sales, orders, average, units, comparisons, item/category rankings, chart buckets and hour/weekday views (`sales.py`; V04 in `hass/tests/test_owner_dashboard_sales_figures.py`) | merged (#756) |
| 4d Sales page | T016 measured-sales and observed-stock-decrease panels, chart tables, rankings, hour/weekday, slow movers and runway (`views.py`, `templates/sales.html`, `movement.slow_movers`; `hass/tests/test_owner_dashboard_sales_page.py`) | PR #757 |
| 5a Margin gate | T017 cost source receipt (`OWNER-DASHBOARD-COSTS.md`: none qualifies), T018 V05 cases and T019 effective-dated, eligible-only costed margin with coverage and gaps (`margin.py`, `sales.counted`; `hass/tests/test_owner_dashboard_margin.py`) | this change |
| 5b Margin page | T020 covered-item and combined margin with omitted-data states (`margin_views.py`, `templates/margin.html`) | not started |
| 6 Website/activity | T021–T024 catalog links and Hass activity (independent of sales and costs) | not started |
| 7a Served UI | T025 V01 checks walk every delivered route; keyboard, screen-reader, phone-layout, colour, focus, no-network, link-crawl (any mount prefix), loopback HTTP and warm period-switch checks on every route (`hass/tests/test_owner_dashboard_ui.py`; overview panels named for screen readers) | PR #758 |
| 7b Proof summary | T026 proof summary, metric availability, redacted access/read-only outcomes, rollback rehearsal and signed-out site check (this document) | PR #759 |

## Proof summary (T026, 2026-12-04)

Each line is a separate claim: a local test outcome, a CI run, a review, a merge or a read-only check. Nothing here
installs, enables, mounts or publishes the dashboard; any private release needs its own admission, exact-head review
and owner-path readback. Outcomes only: no principal, item, count or shop value appears below.

### Tests and CI

- Targeted, local, on this branch after the #756 RETURN 1 fix was merged up: `python3 -B -m unittest discover -s
  hass/tests -p 'test_owner_dashboard_*.py'` ran **152 tests, OK** in about 6 s (access 19, periods 17, inventory 27,
  sales gate 20, movement 15, sales figures 20, sales page 12, margin 13, served UI 9). Before each phase PR, bugs injected into
  its own code were each caught by at least one of its tests (red checks), and every RETURN fix added the test that
  would have caught it.
- The new test files need no shard registration: `hass/tests/ci_shards.py` lists every `hass/tests/test*.py` by the
  unittest discovery walk, and a dashboard path selects the full Hass tier.
- Required CI (`check` workflow) and independent review (Terra, `gpt-6.1-terra`) at the exact merged head:

| PR | Phase | Merged head | Required CI | Review | Merge |
| --- | --- | --- | --- | --- | --- |
| #749 | 1 | `b9e4f02f` | run 47270941826 success | APPROVED after one RETURN (writer reachable through the allowlisted cache) | `0e725ae4` |
| #750 | 2a | `e155658d` | run 47283845645 success | APPROVED after one RETURN (expired values shown) | `0bdfabf5` |
| #751 | 2b | `cf6c5595` | run 47292784031 success | APPROVED after one RETURN (HEAD bodies on denials and errors) | `e7527019` |
| #752 | 3a | `1100e645` | run 47302516872 success | APPROVED after one RETURN (withheld pulls kept a no-count group) | `5e9a6677` |
| #753 | 3b | `3ecfa474` | run 47308597533 success | APPROVED, no RETURN | `2ddce8c8` |
| #754 | 4a | `e7fc3d1e` | run 47315702755 success | APPROVED, no RETURN | `b2711c9c` |
| #755 | 4b | `93a05320` | run 47328133803 success | APPROVED after one RETURN (coverage over all read pairs; unstamped sales source quotable) | `b5d2f8c6` |
| #756 | 4c | `1c45ab6d` | run 47340987004 success | APPROVED after one RETURN (refund with its own item unattributed when its original had none) | `ef76e702` |

  PRs #757–#758 and this change each get their own exact-head CI and review before the merge driver merges them; no
  outcome is claimed for them here.

### Metrics: enabled and unavailable

| Metric | State today | Source and coverage |
| --- | --- | --- |
| Current inventory, statuses, out/low alerts, search, filters | **Enabled** | Private same-till cache, read with sqlite `mode=ro`; fresh to 20 min, age shown; counts withheld after 24 h or at an unknown age; a missing count is never 0 |
| Observed stock decreases (includes stock edits; not sales) | **Enabled**, labelled proxy | The till's own consecutive reads at most 35 min apart; each item and each per-unit total shows only the intervals it was actually counted over (a missing count or item edit is a gap); per unit; never money |
| Net item sales, orders, average sale, units, comparisons | Unavailable | No qualified sales source (`OWNER-DASHBOARD-SALES.md`); the gate's connector is off |
| Item/category rankings, chart, hour/weekday, slow movers | Unavailable | Same gate; the page shows one "not available" line, never an empty chart or zero |
| Days of stock left (runway) | Unavailable | Needs 28 reconciled Pacific days of sales units; the stock-decrease proxy never stands in |
| Costed margin | Unavailable | No qualified cost source (`OWNER-DASHBOARD-COSTS.md`) and no qualified sales; the gate (`margin.py`) refuses; the page (T020) is not started |
| Website catalog, page views, Hass activity | Unavailable | T021–T024 not started; each overview panel says why |

### Access and read-only checks (redacted outcomes)

- Switched off by default: `OFF` opens nothing and `NO_SIGN_IN` denies everyone; only an explicit `enabled=True` with an
  enrolled owner switches it on, and nothing in the repository does. No tracked file outside the dashboard's own paths
  names it, and the published site files carry no dashboard path (V01).
- Signed out, not enrolled, revoked, expired, unverifiable (header, cookie, address, URL secret, plain string or dict)
  and revoked-mid-session requests (14 denial cases) all got the same fixed 403 before any source was read, on every
  route and unknown path, by GET, HEAD, POST and DELETE; HEAD never carried a body; no response echoed the request or
  named the owner (V01).
- Owner and denied requests left the fixture till state byte for byte unchanged; a read with no cache created none; no
  page render opened a socket or started a process; dashboard modules import only the allowlisted read modules, none of
  their writers and no transport (V01, served UI checks).
- Every route x period x source state was a complete page: keyboard order, screen-reader names, phone width, focus,
  colour-independent status words, self-contained (no outside link, script, font or form target), and at least 19 of
  20 warm period switches per route within 2 s on a 300-item fixture till (V07).

### Rollback rehearsal (local, no effect)

Rehearsed on 2026-12-04 in a throwaway clone (shared objects) of the dashboard head `2b83a764`, never the running Hass:

- Every path the dashboard changed against its base `bccf046e` (24) is a new, dashboard-owned file: the package, its
  tests and fixtures, and these documents. No existing file was edited.
- Withdrawing those paths in one commit gave tree `dccb428b`, **identical** to the pre-dashboard tree; no file still
  names `owner_dashboard`, so no route or handler is left to reach.
- The ordinary till-cache, sync, publish and site tests (12 modules, 190 tests) passed the same in the rolled-back
  clone and at the dashboard head (OK, 1 skipped each). The working checkout was untouched.
- The dashboard keeps no state, sessions or cache of its own and writes nothing, so undo is revert-only: no till, site,
  state or service change and no data deletion.

### Public site, signed out

2026-12-04 10:08 UTC, plain GETs with no cookies to the public site: `/` answered 200 and `/owner`, `/owner/`,
`/dashboard`, `/owner-dashboard`, `/owner_dashboard`, `/admin`, `/inventory`, `/sales`, `/owner/inventory` and
`/owner/sales` answered 404; no response carried any dashboard text. The dashboard is not reachable signed out because
it is not mounted anywhere.

### Not claimed

No owner sign-in exists, no owner is enrolled and nothing is installed, so there is no phone screenshot behind an
owner login: the switched-off state above is the flag-off receipt. Installing, enabling or phone access are later,
separate owner decisions.

## Undo

Each phase is one squash-merged PR: revert it. The dashboard holds no state of its own and changes no other data, so a
revert leaves the till, the site and Hass records untouched (rehearsed above).
