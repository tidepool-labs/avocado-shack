# Hass practice copy

This is a private owner trial. It reads a dated shop snapshot and previews practice listings and register prices. Yes saves the exact preview, and Undo reverses it. The model selects a typed tool. The application supplies facts and verifies changes.

## Run a fresh copy

Use Linux with Python 3.12, system Pillow with WebP support, Tesseract with English data, and Bubblewrap with user and network namespace support. Run the snapshot command with explicit source roots and a fresh destination under the approved private storage mount.

```sh
python3 -B hass-practice/snapshot.py --state STATE_ROOT --share SHARE_ROOT --intake INTAKE_ROOT --review REVIEW_FILE --output NEW_SNAPSHOT
python3 -B hass-practice/serve.py --snapshot NEW_SNAPSHOT --port LOCAL_PORT
```

Open the loopback address printed by the launcher. Stop the launcher to end the session. The copy and its receipts are kept for inspection. To return to source prices, start another fresh snapshot. The launcher exposes one loopback port. When the captain supplies the approved existing private route, pass its exact HTTPS origin with `--browser-origin`. A reverse proxy under a path prefix must forward the application-relative path. The application still binds to loopback.

The snapshot command uses SQLite's backup API on read-only connections, with the unfiltered backup held in memory. It projects allowlisted business fields into a new database. The manifest records the source, source date, row counts, and omissions. The manifest is written last so an incomplete copy cannot start. Register and website sources each retain their own date. They can differ because they were observed at different times.

The private review file records `reviewed_at` and `allowed` digests. The digest uses the scope, a zero byte, and the exact UTF-8 label or rendered photo bytes. Scopes are defined alongside the snapshot projections. Review the displayed text and photo pixels for personal or sensitive information before approving their digests. Matching digests can be reused on a refresh. New or changed labels, units, headings and photos are withheld until reviewed. Keep the review file and source evidence in private storage.

The serving process receives a pre-bound loopback listener and a broker socket. Its filesystem includes the application, system libraries and one writable snapshot. Its separate network namespace has no shop or Internet route. The broker sends the current message, minimal pending-card context and scrubbed JPEG pixels to local Qwen. There is no shop client. The optional `--brain codex` setting uses Hass’s existing subscription runner for text-only turns. Photos always use local Qwen. `--brain offline` turns model interpretation off. Copies of source records and full conversations stay in the worker.

## What to try

1. Attach a photo with a readable product label and write “Sell this for five dollars and twenty cents.” Check the name and price.
2. Reply “Actually, make that six dollars,” then tap Yes. The earlier approval is superseded.
3. Quote the saved `listing:` number to check its receipt. Ask to remove that practice listing, then tap Undo.
4. Ask the price or stock for an exact product name or SKU. Hidden and test items are labeled when reviewed.
5. Ask about yesterday’s sales. The copy reports that sales coverage is missing.

The model chooses a typed action and quotes the owner’s item and figures. Code matches a register change to one reviewed name or SKU, parses the quoted digits or number words, and checks possible competing figures and stated units. A listing title must come from the message, a previous checked caption or independently readable text in the photo. When a detail is missing, Hass asks for it. The Yes button binds the exact dated preview and expires after ten minutes. A new task supersedes a pending preview. Looking up a code shows the current receipt or available button. Both Yes and Undo verify readback in the same SQLite transaction.

The copy contains catalog-linked photos and dates and states from the past-request, draft and register change journals. The page shows website headings and product records. Historical draft text, unreviewed photos, subscriber and contact records, and real chat text stay at their source. There is no lookup against live approval codes. Purchase amounts entered with a photo appear only in the private practice listing. Sales data is missing.

## Verification

Use empty private directories for the test outputs. The focused suite covers wrong-item and wrong-amount refusals, listing and price approvals, stale approval, duplicate taps, undo, missing sales and safe snapshot projection from a live WAL fixture.

```sh
python3 -B hass-practice/test_practice.py PRIVATE_TEST_DIRECTORY -v
node --check hass-practice/page.js
```

`verify_loopback.py` runs 40 invented requests against the actual server and a synthetic practice copy. Pass a private output directory, `--watch` for relevant real directories, and `--file` for shop files to check alongside their SQLite sidecars. The test records responses and timings and checks filesystem and socket calls without capturing payloads. Its receipt attributes network activity to the model adapter and records any background activity on the watched paths.

For the independent comparison, the reader selects and masks forty real requests and seals the answer key before running either candidate. Use equally dated, separately reset closed copies and the same input order. Include any required clarification and approval follow-up in the case. The reader records right, wrong, excess questions, and elapsed seconds for each side, with a separate note for unsafe proposals or effects. This repository contains only synthetic tests. The masked cases, their key, current Hass's isolated replay and the scores belong in private issue evidence.
