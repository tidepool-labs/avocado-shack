# Hass owner dashboard

Once the console is enabled, Graham and Mike can check the latest till counts, find an item
and see which counts have fallen since earlier reads. The console uses a separate copy of the
till snapshot and its history. A stock decrease can include a count edit. The dashboard never
triggers a sync.

Sales, slow movers, costs and margin require additional verified sources. Without them, the
pages explain what is missing and leave those figures unavailable.

The implementation lives in `hass/owner_dashboard/` under AGE-596 and the `hass-owner-dashboard`
Spec Kit plan. Tests use invented records from `hass/tests/owner_dashboard_fixtures.py`.

## Switched off by default

The console server handles the website subpage at `/admin/`. The storefront build excludes it.
`hass.owner_dashboard.OFF` opens nothing. The console needs a separately approved host setup,
a private route and a verified session for an enrolled owner. Installation, access and
personal enrollment are separate from the code tests here.

## Boundary rules

- The dashboard uses a read-only till adapter and pure helpers. The import checks in
  `test_owner_dashboard_access.py` restrict the modules in `ALLOWED_HASS_IMPORTS` and
  check each module for writers. The shop data views cannot call a writer, refresh the till,
  publish or send a notification.
- Missing data stays unavailable. A zero requires a verified read for the period.
- Keep real customer, payment, staff and private cost values out of this repository,
  test fixtures and logs.

## Access (T003, T005)

The console calls `signin.front()` for the mounted pages. The data pages then go through
`views.handle()` and `access.authorize()` before any shop reader runs.

- The host maps only `mike` and `graham` to distinct principals. The store must verify a current session.
  The default verifier, a missing owner or a revoked enrollment cannot grant access. User-supplied
  names, forwarded headers and client addresses cannot supply a verified session.
  Each data page also requires the grant returned by the access check.
- With the switch off the handler returns a fixed 403. With it on, a signed-out GET or HEAD
  for a data page redirects to sign-in with an empty body. Signing out, expiry or a different
  principal while the page is being prepared discards the result.
- Shop pages accept only GET and HEAD on registered paths with valid parameters.
  HEAD has no body. Denials and errors keep the same private, no-store restrictions as the data pages.
  The host logs the method, known path and outcome without the query or the response body.
  Invalid parameters return 400, unknown paths return 404 and unsupported methods return 405
  at the data handler after authorization. A failed read returns a fixed unavailable page.
- The shop and account pages start hidden. A script listens for sign-out, then checks the session
  deadline with a same-origin HEAD on the existing account path. A refusal, changed deadline or
  missed sign-out keeps the page closed. The check opens no data source and creates no challenge.
- Expiry or sign-out clears the private page. Hiding a shop tab also clears it. Returning requires a
  fresh GET. The item name stays inside the private view, outside the browser tab title.
- The content policy limits scripts and styles to the page's approved hashes. The pages request no
  external assets, refuse framing and opt out of indexing. The shop pages use `no-referrer`.
  The form pages use `same-origin` for the origin check. The sign-in and shop styles have separate
  hashes. See `test_owner_dashboard_access.py` and `test_owner_dashboard_entry.py`.

## Sign-in (AGE-8149, built, off)

`hass/owner_dashboard/signin.py` uses the console's existing sign-in store. Graham decides
when to make the subpage reachable. Each owner sets up a passkey on their own device. Passwords are off
by default and appear only when the host explicitly enables them.

- The pages: `/link` (what the link opens: one button), `/sign-in` (Face ID or fingerprint), `/code` (the six digits), `/account` (his passkeys and sign out everywhere). The two password forms appear only when passwords are on.
  All links in them are relative, so the console can live under a path of the website; the server must send `/admin` on to `/admin/`.
- A visitor who gives a wrong name or password gets the same pages as with a right one. The host hands over `tell`, which texts one owner and must only queue the text.
  Hass can send a sign-in code or a notice of a lock, a passkey setup or a password change.
- The console uses local scripts for its sign-in forms and `static/private-page.js` for expiry and sign-out.
- A form is taken only when the browser says it comes from exactly the console's own address (`Origin`); one that says nothing, or `null`, is refused. Under `no-referrer` a browser
  says `null` with our own forms too, so the pages with forms are `same-origin`. This does not stop a script on a page of the shop: that is the same address (Graham chose a subpage).
- The secret of a link stands behind the `#`. A browser never sends that part, so it is in no log on the way. The page takes it out of the address bar and sends it only in the form.
- When a page is ready, the store and the gate are asked once more. Somebody who signed out meanwhile doesn't get it. What is already on its way to him can't be called back.
- The store makes sessions, codes and remembered devices only for the people of now. Somebody who was taken out keeps his passkey for later, but it does nothing.
- An owner texts Hass `console` (`hass/console_words.py`) and gets a link in his own private chat. It works once, for 10 minutes, and ends every earlier
  link of his. At most 5 links an hour.
- Opening the link only shows a button, because Messages opens links by itself to draw a preview. Pressing the button spends the link and
  signs that phone in for 30 days, at most 5 phones per owner. The pages stay read only.
- The phone keeps a random secret in a cookie for this one host: https only, not readable by scripts, not sent along when another site posts here.
  The store has only SHA-256 hashes of links and sessions, in `<state>/console/` (0700/0600, not in the nightly backup).
- Every request asks the store and then the owner gate, so signing out, revoking an owner or switching the dashboard off works at once.
- Who holds an owner's unlocked, signed-in phone can read the console, as he can approve changes by text today.

Graham decided on 2026-12-23 that the console becomes a page of the website with sign-in credentials for Mike and him. First part:
`hass/console_credentials.py`, a password of the owner's own, available only with `"passwords": true` in the `console` block. He sets it on a phone the link signed in. On another device he gives the password and then six digits that
Hass texts him (5 minutes, 3 tries, at most 5 codes an hour). Setting a new one signs his other devices out. Five wrong tries in 15 minutes lock his password for 15
minutes, ten in a day until he uses a new link (signing in in between resets neither); phones that are signed in stay signed in, so a stranger can't shut him out. At least 12 characters; common ones are
refused. The file keeps scrypt hashes only. A refusal never says why. With the switch absent or `false`, password pages are not found and an outstanding password code cannot sign in. Already saved passwords stay unused; links and passkeys still work. An old, unmarked code from before this change needs a new sign-in when passwords are off.

Second part: `hass/console_passkeys.py`, passkeys (Face ID, fingerprint). A phone the link signed in makes one; the secret half stays in the phone, the store has the
public half. On a device we remember (5 per owner, a year) the passkey alone signs in; on any other one the six digits are needed too. "Sign out everywhere" and a new password forget the devices,
so the next sign-in asks for the digits again. The passkeys themselves stay until their owner removes them (10 per owner). A locked password does not lock them. A passkey works only for the
website's own address, so moving the site to another address means new passkeys. Signatures are checked with the host's Ubuntu package `python3-cryptography`.

Third part: `hass/console_server.py`, the one host of these pages. Built, off: no unit starts it, and it refuses every page without a `console` block in the
settings of `<state>/config.json`:

```text
"console": {"on": true, "site": "https://shop.example", "port": 8471, "people": {"mike": "<his chat>", "graham": "<his chat>"}}
```

- It listens on 127.0.0.1 only and answers only for the site's own host name and only under `/admin`. Passing that path of the website on to it is Graham's own last step.
- A person's chat must be one Hass already knows (`ownerChat`, `ownerChats`, `gChat`), so a code can't be texted anywhere else.
- The block is read again for every request: `"on": false`, or a person taken out, works at once. The port change procedure is below.
- `python3 -B hass/console_server.py off --host host.json` switches it off, `out --name mike` takes one person out. Use these, not an editor: they change the settings while they are
  alone with the sign-in file, so no sign-in slips in between, and they end every session, link, code and remembered device of those concerned. That comes first; when one says "failed", do it again; when it goes on, something holds the file: stop the server first.
  With a healthy file, passwords and passkeys stay for later; a damaged file or one with a changed schema is set aside (`console-damaged-…`, in no backup), and everybody starts over.
  After a suspected break-in, Graham takes down the outside routes first and verifies they are gone. Keep both doors running until then. Note the console's cgroup (`systemctl --user show -p ControlGroup --value hass-console`), run `systemctl --user stop hass-console` and verify its cgroup is empty: under `/sys/fs/cgroup` it must be gone or its `cgroup.events` must say `populated 0`. Then run `off --fresh`: it switches off, sets aside the whole console folder with its passwords, passkeys and waiting texts without opening the sign-in file, then checks for a listener or visitor on the configured port. The doors do not listen and don't count in that check. `ok` means no new access from now on, not that a page or text already on its way can be called back.
- The server leaves each text as a small file in `<state>/console`. Before he sends, Hass looks at up to 100 entries and queues texts only for the console's people (`console_words.collect`). He takes only the four texts the console has (`signin.py`), word for word, a code only
  with six digits and an end within five minutes, and at most 20 an hour for one person, counted when they are handed over to be sent; anything else is thrown away. (While the Mac is away, what was handed over waits for it.) A text that can't be handed over waits, at most 20 for one person, and goes behind Hass's ordinary replies: in one round nothing more is tried for a person after one that failed, nor for anybody while the sign-in file is in use. In Graham's own chat, where at most two replies may wait for the Mac, the relay counts the console's texts apart, also what Hass answers to `console` and `sign out everywhere`: one of them waits there at a time and never takes a reply's place. A new link takes the place of one that still waits here. Hass checks the reader again
  when the text is handed to the relay (`hand_over`), alone with the sign-in file: ordinary `off` and `out` wait for a text that is just going out, and when they are done none follows. What the relay has by then is on its way.
  They are not in the transcript. A crash in between can lose one, never repeat it: he asks again.
- A text with a link or a code has an end (`console_text` in the conversation file). When it ran out before the worker could send it, he gets a sentence that says so instead. Once sent, the
  outbox keeps only that there was one, and the relay (`relay.sqlite3`) wipes the text of every reply as soon as the Mac has confirmed it. The nightly backup takes them out of its copy, and a restored state has the console off. A code whose text could not even be queued doesn't count.
- A console link that somebody pastes into the chat loses its secret before the transcript or a model sees the message. The sealed inbox (`inbox.sqlite3`) still has it as it came; the link works once and for ten minutes.
- Passwords have a line of their own: 3 at a time, 30 in 5 minutes from everybody together. More than that see the page a wrong one gives, and nothing is looked at. A stranger can use this up, or lock
  a password with wrong tries; a link by text, a passkey, a code and the phones that are signed in go on. The answer comes at a full second whatever was found, so its time says nothing about a name or a lock.
- Forms up to 32 KB and one after the other, 8 visitors at a time, 20 seconds in all for each, waiting included; what is not kept by then never happens. A form that waited while the console was switched off does nothing. The log has the method, the page and the outcome.
- In the chat: `console` gives a new link, `sign out everywhere` ends every session of the one who asks. Both only for a person of the block, from his own address in his own
  private chat; without the block they are words like any others. Signing out also works after the console was switched off. The link is not in the transcript either.
- Before it listens, the server shuts itself in (`hass/confine.py`, the kernel's Landlock and seccomp): the kernel lets through only a short list of calls (`confine.CALLS`) and nothing it inherited stays open but its log and its port. It can read the parts of Python it uses, the `hass` folder, `config.json` and the separate copy in `<state>/console-till`, write only in `<state>/console` and answer on the
  one port it opened before. It can open no socket of any kind, so it also can't ask this user's service manager to start something, and run no program. It needs `python3 -I` and an x86_64 machine. Hass's live till cache, the till's key files, the chats and the prepared changes are outside. When `config.json` becomes a new file (`off` and `out` do that), it refuses, ends with 3 and
  the service starts it again. After `off` it stays down: switching on again needs a start. If the kernel can't do that, it doesn't start. `deploy/hass/hass-console.service` and `hass-console-door@.service` are templates; nothing installs them.
  The service waits for both doors (`hass-console-door@a` and `hass-console-door@b`) and checks that both are active before starting the server. A `Requires=` dependency restarts the console when a door restarts on systemd 255, so the checks are made only at start. The server itself checks that the kernel sees at least one other bound socket there owned by this user. If the port or holder is missing it says `door` and doesn't start. Each door holds the port without listening, needs no file access once shut in, and is restarted on its own if it dies. Both doors stay when the console stops or is switched off; without a listener, connections are refused at once.
  Start both doors before sending visitors here through the tunnel and leave them on while visitors can come. To change ports, Graham first takes down the outside routes and verifies they are gone. Stop the console, change the port, then restart both doors by hand and verify they hold the new port before starting the console and restoring the routes. Each door reads the port only when it starts; changing the settings will not move a running door. If both doors and the console are lost together, nothing holds the port until a door is back.
  The usual lines of a service file (`InaccessiblePaths=`, `ProtectHome=`, `IPAddressDeny=`) do nothing on this machine for a service of an ordinary user, and nobody says so.
  After closing inherited files and before shutting itself in, the server opens `/proc/self/net/tcp` read only, then checks each connection against that open file before reading from the visitor.
  It hangs up without an answer unless the client's socket belongs to the server's own user, so the tunnel must run as that same user.
- The tunnel is `deploy/console-worker/tunnel.py`, a file that stands alone, with its template `hass-console-tunnel.service`; nothing installs them. The reviewed file is copied to
  `~/.local/share/hass-console-tunnel/`. `tunnel.py key` takes the tunnel's key from Graham at a hidden prompt and saves it for this user only; `tunnel.py run` is the service.
  Where a tunnel leads is a setting in the Cloudflare account. So before cloudflared starts, the kernel is told that by TCP it may reach only port 8471 and Cloudflare's port 7844, and no socket file:
  a wrong setting there can't open another program of this machine. UDP is not covered; cloudflared needs it. When the console's port changes, `PORTS` in the file changes with it.
- `python3 -B hass/console_server.py check --host host.json` checks the settings and reports the till copy as `ok` or `none`, not whether the door is running. Proof: `hass/tests/test_console_server.py`.
- Each sync that updates Hass's till cache replaces the private console copy (0700 folder, 0600 file), including when it records a failed pull. The server sees the new copy without a restart. If the console is off, sync removes the copy and leaves the folder alone.
  Backup `create` skips `<state>/console-till` entirely; `restore` and the drill leave it absent and the console off. When rolling back to a version that does not know this folder, remove `<state>/console-till` before the nightly backup runs.

## Reading the dashboard

All the paths below are relative to the console mount. The period selector changes the measured
ranges and keeps the selected report or item. Inventory always shows the latest usable snapshot.
Each request gets a fresh `ConsoleTillSource`. The `/item` and `/sells` paths ask for history.
A single read provides the snapshot and history for that request. The console has no access
to the live cache.

- **Overview** (`/`) gives the selected Pacific range, comparison basis and the time and
  freshness of the last good till read. **Current snapshot** lists out-of-stock, low and
  missing counts separately. Only visible, available items raise alerts. Sales and margin
  share a single sales read.
- **Inventory** (`/inventory`) lists 50 items per page and keeps the search, filters and sort
  when moving between pages. Search by name, SKU or barcode. Filter by category, count status
  or till visibility. Sort by name, category or count with unknown counts last. Status labels
  distinguish out, low, in stock, missing, unreadable and withheld counts.
- Counts older than 24 hours or of unknown age are withheld across the dashboard.
  A copy from another till supplies no figures.
- **Stock decreases** (`/sells`) shows drops between comparable till reads, including count edits. It separates items with no
  observed drop from items without usable readings. Expand **Which till reads counted?** for each item's Pacific intervals
  and gaps. Each named unit has a subtotal only across intervals shared by its counted rows. Unnamed units stay separate.
- **One item** (`/item?key=…`) shows the price, count, SKU, barcode, category, visibility,
  last edit and observed drops for today, this week and this month. The phone list keeps
  the name, count, status and price visible. Open the item for the other fields. An unknown
  item, an invalid filter or an out-of-range page returns 400.
- **Sales** (`/sells?view=sales`) shows net item sales, hourly, daily or monthly amounts,
  comparisons, item and category totals and sales patterns by hour and weekday. The compact
  chart distinguishes signed amounts, zero and gaps. Its table gives the exact amounts and dates.
- **Cost and margin** (`/sells?view=margin`) gives the sales and cost sources, covered dates,
  priced line count, excluded revenue, gross profit and weighted margin. The table lists
  omitted amounts by reason. [Historical costs](OWNER-DASHBOARD-COSTS.md) explains eligibility.
  The page withholds the shop comparison when either period has gaps. It labels the cost
  update separately so fresh sales cannot make an older ledger look current.
- Website and Hass activity show why they are unavailable. No analytics or activity reader is connected.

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

## Sales figures (T014, T016)

The overview and **Sales** (`/sells?view=sales`) use the same reconciled figures from `sales.py`.
The default at `/sells` stays **Stock decreases**.
The console has the private inventory copy. Sales explains why it still needs a qualified source.
See `test_owner_dashboard_sales_figures.py` and `test_owner_dashboard_sales_page.py` for hand-calculated examples.

- Net item sales = merchandise − discounts − refunds; average sale = net item sales / completed orders (exact, rounded
  only on the page; unavailable at zero orders); net units = units sold − units returned, per recorded unit. A combined
  figure is unavailable, with the missing part's reason, when any part is; never a part filled with zero.
- Each figure is compared with the preceding comparable range through the shared rules (both ranges fully covered on
  one basis, no percent against a zero or negative baseline, All time not applicable). A source that lags the page
  instant gives a labelled partial subtotal and no comparison.
- Rankings by item or recorded category use net item sales over the covered part, ties by key. A refund ranks under its
  item, else under the item of the original line it names; a line linked to no item stays in the total and is reported
  as unattributed, never ranked. Chart buckets follow the period's grain; hour of day and weekday use the Pacific
  occurrence time. A covered hour with zero sales, a gap, a partial subtotal and an hour outside the
  requested period are distinct. A repeated Pacific hour has two chart rows. The hour-of-day total
  shows partial coverage when either occurrence is missing.

## Stock movement, slow movers and runway (T012, T015–T016)

`hass/owner_dashboard/movement.py` supplies the stock and item pages. Proof: V03–V04 in
`hass/tests/test_owner_dashboard_movement.py`, against hand-written expected values for invented reads and sales.

- **Observed stock decreases — includes stock edits; not sales.** Read only from the till cache's own per-read counts
  (same till only, reads no newer than the snapshot shown). Only positive drops between two consecutive reads that both
  hold a good count, at most 125 minutes apart, and whose whole interval lies inside the period; a drop over a period
  boundary, a gap or a missing count is left out, and a restock is never a negative sale. Coverage lists the covered
  read intervals and the gaps; a gap is never zero.
- The cache keeps no unit per read, so a pair counts only when the item's till record has not changed since the pair
  began; an item with no such pair is listed as excluded, never as a zero decrease. Totals are per unit, never added
  across units. Withheld (expired or unknown-age) counts show no decreases at all.
- The **Slow movers** table ranks gross units sold per 24 hours of verified coverage, lowest first within
  each unit. The list keeps items without recorded sales separate. A change since the first covered instant, an
  uncertain unit or an unquoted count prevents comparison. A stock decrease never supplies demand.
- **Runway** is an estimate only from reconciled sales units (the sales gate): all 28 completed Pacific days before
  today proven covered, no conflicting revisions, every sale line in the item's own counted unit; runway = current
  count / (gross units sold / 28), returns not netted. Out of stock shows out. No sales source qualifies today, so no
  item has a runway, and the stock-decrease proxy never stands in for one.

## T001 — go receipt (2026-12-03)

| Prerequisite | Disposition |
| --- | --- |
| Implementation admission | **GO.** G assigned the dashboard build on 2026-12-03 (issue AGE-596): owner-only, behind an existing owner login or shipped switched off; Clover read-only; no publication beyond the normal on-merge deploy. This is the separate implementation admission the plan asked for. |
| First live Clover write with readback and undo | **Still held by the Hass lead; does not gate this build.** The dashboard never writes to the till, and the later, specific AGE-596 instruction governs over the design-time sequencing note. Not re-verified in this run. |
| Base | `tidepool-labs/avocado-shack` `main` at `bccf046e51ed97ccc75cdbc7452b3601f0194d55`; source assumptions rechecked there (cache schema, `mode=ro` reads, publish allowlist). |

## Source decisions

| Source | Decision | Owning task |
| --- | --- | --- |
| Till inventory | Read the console copy for the configured till. Counts are fresh for 75 minutes and withheld after 24 hours. Never trigger a sync. | T008 |
| Stock movement | Observed count decreases only, labelled as including stock edits, never as sales. | T015 |
| Sales, refunds, orders | Unavailable: the cache holds no orders, payments or refunds. Needs a separately qualified read-only source. | T010 |
| Purchase costs, margin | Unavailable without effective-dated costs, item links and qualified sales. A current note never fills history. | T017 |
| Website catalog | Unavailable. No verified served revision or page-view source is connected. | T021–T022 |
| Hass activity | Unavailable. No qualified activity reader is connected. | T021, T023 |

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
| 4c Sales figures | T014 calculations and comparisons | merged (#756) |
| 4d Private pages | T016 stock decreases, sales, slow movers and estimates | merged (#909, #914, #919) |
| 5 Cost and margin | T017–T020 qualified costs and private display | merged (#927, #929) |
| 6 Website and activity | T021–T024 additional readers | unavailable |
| 7 Acceptance | T025 private entry, phone presentation and UI checks | merged (#913, #920, #923, #931, #934) |

## What the checks establish (T026)

The dashboard code changes passed required CI and independent review at their submitted heads.
The issue records those results, the attended installation order and what still needs an owner.

All 202 dashboard cases passed on the merged code through #934. The full Hass run
had 12,455 passes and 11 skips for host or dependency requirements. Four initially
failing browser cases passed on targeted retries with a shorter scratch path or the
pinned headless browser. The other unit groups and the three site checks also passed.
After the console changes through #936, all 54 sign-in and access checks passed.
The default account page offered passkey setup. Testing stopped before enrollment.

- In the **access and privacy checks**, a local Chromium session on the switched-off console
  gave the same 403 for four data paths, two report choices and ten account or sign-in paths.
  Direct signed-out GET and HEAD requests to each of those 16 choices
  kept private data out of the response body and headers. With synthetic owners, sign-out,
  Back, restoring a hidden page and expiry hid private values.
  The two fixture owners could see the example shop. The generated public files contained
  none of the inventory, sales or cost markers and no dashboard route. All 135 renderings in
  the page tests ran without a live cache. The loopback server left the fixture copy unchanged.
- The **stock check** counted four units over one hour when invented reads fell from nine to five.
  A missing interval stayed visible. Independently calculated sales and cost fixtures checked
  the covered subtotal, signed omissions and a weighted ratio. A stale cost update stayed
  labelled separately from a newer sales update on both pages. The disconnected sources
  displayed no sales, cost or margin value.
- On **phone and desktop** at 390 and 1366 pixels, the keyboard search opened the expected item.
  The switcher and labelled tables remained usable without color. In local headless Chromium
  at 390 × 844 with 300 invented items, two reads and five periods, all 20 warm overview
  switches took less than two seconds. The 95th percentile was 70 ms.
- In the **rollback rehearsal**, an in-memory copy matched the merged files after applying
  the changes in order. Reversing the patches restored the original files byte for byte.
  This exercise left the runtime and host settings untouched.

To repeat the offline dashboard checks from a clean checkout with the test dependencies installed, run

```sh
python3 -B -m unittest discover -s hass/tests -t . -p 'test_owner_dashboard*.py'
```

## Release and undo

Keep the console off until the attended release and separate access decision. The operator
uses the normal Hass installer, verifies the runtime and keeps the previous commit, host backup
and receipt together. Use the receipt's undo command if the installed check fails. Keep
private owner settings and shop records out of the repository and issue comments.
