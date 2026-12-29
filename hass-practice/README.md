# Hass practice copy

This is a private owner trial. It reads a dated shop snapshot and previews practice listings and register prices. Yes saves the exact preview, and Undo reverses it. The model selects a typed tool. The application supplies facts and verifies changes.

## Run a fresh copy

Use Linux with Python 3.12, system Pillow with WebP support, and Bubblewrap with user and network namespace support. Run the snapshot command with explicit source roots and a fresh destination under the approved private storage mount.

```sh
python3 -B hass-practice/snapshot.py --state STATE_ROOT --share SHARE_ROOT --intake INTAKE_ROOT --review REVIEW_FILE --output NEW_SNAPSHOT
python3 -B hass-practice/serve.py --snapshot NEW_SNAPSHOT --port LOCAL_PORT --brain codex
```

Open the loopback address printed by the launcher. Stop the launcher to end the session. The copy and its receipts are kept for inspection. To return to source prices, start another fresh snapshot. The launcher exposes one loopback port. When the captain supplies the approved existing private route, pass its exact HTTPS origin with `--browser-origin`. A reverse proxy under a path prefix must forward the application-relative path. The application still binds to loopback.

The snapshot command uses SQLite's backup API on read-only connections, with the unfiltered backup held in memory. It projects allowlisted business fields into a new database. The manifest records the source, source date, row counts, and omissions. The manifest is written last so an incomplete copy cannot start. Register and website sources each retain their own date. They can differ because they were observed at different times.

The private review file records `reviewed_at` and `allowed` digests. The digest uses the scope, a zero byte, and the exact UTF-8 label or rendered photo bytes. Scopes are defined alongside the snapshot projections. Review the displayed text and photo pixels for personal or sensitive information before approving their digests. Matching digests can be reused on a refresh. New or changed labels, units, headings and photos are withheld until reviewed. Keep the review file and source evidence in private storage.

The serving process receives a pre-bound loopback listener and a broker socket. Its filesystem includes the application, system libraries and one writable snapshot. Its separate network namespace has no shop or Internet route. The outer broker passes the current text and an attachment flag to Hass’s existing Hermes Codex subscription runner. The runner uses Hermes’s existing sign-in. No photo bytes, snapshot rows or conversation history go to the broker. The same setting selects loopback Qwen (`--brain qwen`) or offline mode (`--brain offline`).

## What to try

1. Attach a product photo and send a caption like “Fig spread, bought 40 at 1.20 each, sell at 2.90.” Check the listing preview, tap Yes, and tap Undo. Ask to see saved drafts to get back to Undo later. Older listings have their own pages and every draft has a distinct listing number.
2. Send a photo on its own. Answer the question with the product and selling price.
3. Ask to change a register price by exact item name or SKU, with or without a dollar sign. Hidden and test items appear when reviewed and are labeled in the preview.
4. Ask “How many do we have in stock?” Then give a name or SKU and check the date on the answer.
5. Ask about the website, low stock, recent drafts, or yesterday’s sales.

The practice price change uses an exact reviewed register name or SKU and a single amount. “Set Small Jam 8 oz to 6” works with the synthetic fixture. Code independently checks the record, dollar amount and any stated unit. For listings, use a selling price for one item. Code asks for clarification about corrections, alternate prices, timing or a different unit. A caption with selling terms and no product name produces an untitled practice preview. The page shows the supplied photo. The approval expires after ten minutes. A new request or a saved photo supersedes a pending preview. Price apply and undo check the current revision. Both actions verify the result within the same SQLite transaction.

The copy contains catalog-linked photos and dates and states from the past-request, draft and register change journals. The page shows website headings and product records. Historical draft text, unreviewed photos, subscriber and contact records, and real chat text stay at their source. Sales data is missing. Product photos supply the picture for a practice listing. The caption supplies the title and figures.

## Verification

Use empty private directories for the test outputs. The focused suite covers wrong-item and wrong-amount refusals, listing and price approvals, stale approval, duplicate taps, undo, missing sales and safe snapshot projection from a live WAL fixture.

```sh
python3 -B hass-practice/test_practice.py PRIVATE_TEST_DIRECTORY -v
node --check hass-practice/page.js
```

`verify_loopback.py` runs the actual server against a synthetic practice copy. Pass a private output directory, `--brain codex` or `--brain qwen`, `--watch` for relevant real directories, and `--file` for shop files to check alongside their possible SQLite sidecars. The test exercises the listing and price paths and records filesystem and socket calls without capturing payloads. Its receipt attributes network activity to the model adapter and checks the real file metadata and any background activity.

For the independent comparison, the reader selects and masks forty real requests and seals the answer key before running either candidate. Use equally dated, separately reset closed copies and the same input order. Include any required clarification and approval follow-up in the case. The reader records right, wrong, excess questions, and elapsed seconds for each side, with a separate note for unsafe proposals or effects. This repository contains only synthetic tests. The masked cases, their key, current Hass's isolated replay and the scores belong in private issue evidence.
