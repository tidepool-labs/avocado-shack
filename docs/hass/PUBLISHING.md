# Hass live publishing (HASS-PUBLISH-1)

This code is not live-use authorization. G must finish runbook steps 20–22,
including the site-scoped deploy key, checkout, adoption and explicit mode switch.
Tests use disposable local bare repositories; never use the real site as a fixture.

An owner `yes CODE` saves through the existing single writer and releases that
change. Existing sender/chat/hash/base/expiry and live-policy checks still apply.
Conversation says only Saved. Website outcomes are queued separately by recovery:
shown (with a picture when available), not published, unknown, or unconfirmed.
No preview approval is inserted into the chat flow.

## Configuration

`approvals: "live"` requires `previewer: true`, `pictures: true`, and writer
settings `liveSite` (either shop address below) and `approvalNeedsCode: true`.
The closed `release` object requires absolute `siteCheckout` and `stopFile`,
`siteRemote: "git@github-avocadoman:Grahammmm/theavocadoman-site.git"`, and
`liveUrl: "https://www.avoshack.com"`. `https://theavocadoman.com` is accepted
too until it is retired; both show the same Pages project. `liveUrl` alone says
which address is checked and named in replies. Optional bounded settings are dailyCap
(1–50, default 10), minIntervalSeconds (60–3600, default 120), verifyMinutes
(5–60, default 15). Nothing here creates credentials or starts a service.

Optional `admitFile` (absolute; needs `launchIdentity`, the absolute path of the
existing site deploy key, a private 0600 file of this user, never created or
read here, and `fenceFile`) turns on the attended session, bounded by
`sessionEnd` (the session's hard end, an ISO instant with its offset; without
it nothing is armed). `fenceFile` (absolute, normalized, exactly
`<private folder>/hass-fence/FENCE`; STOP, the admission file, its lock and the
key may not be in `hass-fence`) only locates the writer's own marker
namespace: `FENCE` itself is a reserved spelling, never a file. The first
`admit` (no admission record at all) makes `hass-fence` by one exclusive mkdir
(mode 0700) in a quiet private parent on local Linux storage. A parent watch
must show exactly the writer's directory creation through acquisition of the
child fd. A missing watch, unexpected event, or wrong mode refuses first arm;
no folder is chmodded, removed, or adopted to recover. Each generation (a fresh
128-bit id) is bound to that folder's
identity, and every decision re-resolves it from `/` with no link on the path
and compares that identity. The folder holds only empty 0600 single-link
markers named `ARMED.<g>` (armed), `OPEN.<g>` (the window granted) and
`CLOSED.<g>` (a permanent veto for that generation), each made by ONE
exclusive create and synced; the writer never renames, replaces, truncates or
removes anything there, so an entry it did not make is never lost: it makes
the folder unsafe, which means closed. An existing name is a refused create,
even a perfect marker. Markers of older generations are inert history (pruned
only by the attended operator outside any window). Unsafe or missing storage
means closed, never unattended. STOP is emergency-only: the writer only reads
it, and reads it after every namespace check, so a STOP asserted during that
check still wins; the clock is sampled after STOP. One G reply buys one
launch: `admit <code|job-n> --minutes 1..15` first retires any earlier
generation (CLOSED + revoked; nothing new when that cannot be shown), creates
`ARMED.<g>` (STOP may be present) and arms one generation for exactly that card
or undo (an undo only of a change spent in this session), ending no later than
`sessionEnd`, and discloses nothing. `open --cutoff <instant>` then, under the
admission lock, with STOP absent and strictly before the cutoff, the expiry and
the session end, records the opening, re-checks the generation, its markers,
STOP and the time after every fsync, creates `OPEN.<g>` and only after another
check queues one new card to its owner chat ending `yes <card> <challenge>`
(128 random bits; only its hash is stored, never printed). Any late or failed
step creates `CLOSED.<g>` and revokes the generation (`closed: false` = could
not be shown; hold for attended reconciliation). A fresh process can report an
already closed generation only with its physical veto and its journal receipt,
written after both that veto and revocation were synced. A visible marker alone
never permits a new admission. Until the held challenge card
(R6b) is built, `open`, the reservation and the launch all refuse
(`held-card`): no challenge is disclosed. No challenge exists before the window
is open, so no reply written earlier can carry one. Only the reply carrying
that challenge, from that chat's owner, after the card's delivery receipt, from
a message id no other approval carries, can reserve it; provider send time is
not used. The launch uses no `origin`, SSH alias or ambient Git/SSH config: a
gate-private repo built from the verified commit, the fixed endpoint
`ssh://git@github.com:22/Grahammmm/theavocadoman-site.git`, the pinned
github.com host key, one non-forced push of `<sha>:refs/heads/main`, read back
by `ls-remote` in the same context. `unadmit` closes the current generation
(CLOSED + revoked); `capability` is read-only and reports STOP and the
generation's marker phase separately. Baseline, retry and revert-last are
refused; one network attempt; reservation, the spend and the last check before
the push each re-check the generation's namespace, markers, STOP and deadline.

## The shop's address

`hass/sitegen.py` holds it (`ADDRESS`). To move Hass from the former address:

1. `https://www.avoshack.com` serves the same bytes as the former address.
2. Install this runtime. It still accepts the old `liveUrl`; nothing changes yet.
3. With no release open, change `release.liveUrl` in host.json to the new address.
   The worker reads it again for every message and release, so nothing restarts
   and a card that is waiting stays valid. Undo: the old value.
4. Commit `hass/templates/home/address.txt` with that one address to the writer
   and release it as a baseline. Every page then names its canonical address,
   `sitemap.xml` appears, and `/hours`, `/about`, `/inventory`, `/gallery` and
   `/coming-soon` of the former site lead to their new places. Undo: revert that
   commit and release again.

Undo runs the other way round: the website first, then `liveUrl`, then the
runtime. An older runtime does not know the address file or the new `liveUrl`.

## Durable books and recovery

The host directory holds 0600 `publish.json` (adoption anchor only), a 0700
`releases/` with one 0600 JSON file per change, and `publish.lock`.
Writes use same-directory temporary files, fsync, replace, directory fsync.
Intent is durable before apply; built before local site writes/commit; pushing,
including its attempt timestamp, before push. No pipeline write changes the
anchor. Landed journals derive the publication head/date; first push attempts
count once per id, including unknown attempts. Missing/corrupt books fail closed.
Retention must not delete journals above anchor_seq; re-anchor first.

Restart never replays apply/build/push. Pre-push interruptions become saved but
not published. An ambiguous push stays unknown until the remote proves delivery
or two observations of the old head at least 120 seconds apart prove no delivery.
A foreign or unreachable remote never proves unchanged. Hash checks have bounded
HTTPS reads, no proxy or redirects, and check at most ten paths; omitted paths
prevent claiming full verification. A late deployment can settle unconfirmed. A
release of more than ten files always does, and holds every later change and undo
until `resolve`, which reads all of its files.

STOP is detected by lstat (including dangling links), after the interval wait and
immediately before each push attempt. STOP before push resets only the local
site checkout and holds the saved release open. STOP during push cannot recall it.
An open release refuses every later change. Undo uses the same release path and
is exempt from the daily cap, not from STOP or baseline checks.

One exception: Cloudflare Pages keeps serving a
removed file at its exact old address for up to a week, per data centre, and a
cache purge does not clear that copy. An `unconfirmed` release that waits for
nothing else does not hold the next baseline. Required: its changed files are right
at both addresses, each removed file is gone at the probe address, and the visitor
address answers gone or exactly bytes the site once published there. `status` and the preview name such
releases in `kept_copies`, each with the removed files that are still served. They
stay open and reported until both addresses answer 404 or 410;
after 72 hours that takes `resolve CHANGE_ID --as live`. Every changed file
stays in the proof until then: one that a later release replaced is checked with the
newest released bytes, one that a later release removed must be gone, both at both
addresses, and that later release must be `live` first. A baseline that brings a
removed file back is held.

A change from chat (or its undo) with the same proof closes as `live`, with the reason
`kept-copies`. A new name or a hidden food removes files, so it would otherwise refuse
every later chat change, its own undo included, for up to a week. The owner's message
then says that the old link may still show the old page or picture for up to a week.
While an attended release is open, changes from chat stay refused.

## Attended CLI

Use `python3 -m hass.publish_live COMMAND --host /path/to/host.json` from the
installed runtime checkout. Output is one JSON object; errors do not print paths,
owner text, identifiers of owner chats, credentials, or subprocess output.

- `status`: open ids/states, derived site head/date and cap usage.
- `adopt`: match a dated writer build exactly with a clean remote-tracking site.
  Initial mismatch: `adopt --from-remote` records a null-date anchor; only baseline
  is admitted until a dated build has landed.
- `baseline`: build/check and show a manifest confirmation plus privacy pattern
  ids. `baseline --confirm HASH12` releases only that matching privacy-safe build.
  No grandfathering is used for baseline publication. `new_layout: true` in the preview
  means a card layout that nobody released yet would go out too; `--keep-layout` (on both
  runs) leaves it out. The publish step builds only the bytes the code stands for.
  `changed` and `removed` count files; `needs_resolve: true` means there are more than ten
  of one kind, so G has to settle this release with `resolve` after it is served.
- `retry CHANGE_ID`: only a not-published release, only if the remote does not
  already contain it. Rebuild/check, check STOP again, and attempt a normal push.
- `resolve CHANGE_ID --as live|reverted`: G's attended conclusion for unknown or
  unconfirmed. Reverted requires exact local/remote old head. Either way every file of
  the release is read at the visitor's and a fresh address; one wrong answer changes nothing.
- `unblock [CHANGE_ID]`: only after the writer was undone privately and exact
  baseline equality is restored. No site push. A sole held release is implicit.

Emergency rollback is G-only, outside this worker, followed by writer
reconciliation and attended resolve/adopt as appropriate. Neither retry nor
unblock bypasses an exact baseline or authorizes a new content/privacy policy.

## Live from chat (HASS-LIVE-PLAN-1)

Design, the live table and the test plan: `reports/hass/LIVE-PLAN-1.md`. The steps only G and Michael can do:
`reports/hass/LIVE-STEPS-G-MICHAEL.md`.

- `hass/live_policy.py` `LIVE` is the allow-list of operations (and argument names) that may go live from chat; `PRIVATE` says
  why the others cannot. A refused change is kept as one `policy` row in the private backlog.
- **New product live (HASS-LIVE-ADD-1, G 2026-11-09).** `product.add` (arguments `name brand category description photo imageAlt
  producerKey displayBrand`; never `image`) and `maker.add` (`key name place story`; never `url`, and only in the same draft as a
  `product.add` whose `producerKey` is that key) are in `LIVE`. The field gate (`FIELDS`) lets `brand`, `displayBrand` and
  `producerKey` through only on a product record the draft creates with `product.add`, and a maker's `place` only on a maker record
  created with `maker.add` (`live_policy.NEW_RECORD_FIELDS`); the same fields on an existing product or maker, and the maker `url`
  always, stay protected. The owner's-words rule cannot be judged by the pure `check(draft)` (it never sees his texts), so the
  conversation applies `live_policy.unsaid(draft, texts)` when it drafts in live mode and asks instead of drafting (the draft
  hash then binds exactly what he saw). `product.edit` brand/producer and `maker.edit` place/url stay private. The release
  `checks` step runs `hass.tests.test_publish`, `test_content` and
  `test_style_no_commerce` on the built tree, so those tests take their product, maker and picture counts from the content, not
  from constants (a count constant made every live add or hide end as `not-published`). Rehearsal:
  `python3 -B reports/hass/rehearse_live_policy.py <checkout>` (output in `reports/hass/rehearse_live_policy.out`); end to end:
  `python3 -B -m unittest hass.tests.test_live_add`.
- **Website skills live (AGE-899, G 2026-12-05).** Hours, the dated notice, the dated banner, the Questions page, the template
  pages, the home headline, intro, parts and photo, the store story, and hiding or restoring a maker are in `LIVE` with their
  operations' own argument names. Every record still meets the claim, price, contact and field gates, and the owner's yes is
  still required. Contact details (`store.set_phone`, `store.clear_phone`, `store.set_address`), trail details, hike copies and
  the club intro stay private.
- `gIsOwner: true` (with `gSenders` and `gChat`) makes G's own chat a second owner chat, text only. Each owner's yes, no,
  undo and open request belong to that owner's chat.
- `python3 hass/host.py mode hold|private|live --host host.json` rewrites `approvals` (then restart `hass-worker`).
- `python3 hass/publish_live.py revert-last --host host.json` puts back the newest live change that was not undone.
