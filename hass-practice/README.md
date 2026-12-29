# Hass practice copy

This is a private owner trial. It reads a dated shop snapshot, shows the exact change to a practice register price, and checks the new value after Yes or Undo. The trial has one browser conversation. The model selects a typed tool and the application supplies the facts.

## Run a fresh copy

Use Linux with Python 3.12, system Pillow with WebP support, and Bubblewrap with user and network namespace support. Run the snapshot command with explicit source roots and a fresh destination under the approved private storage mount.

```sh
python3 -B hass-practice/snapshot.py --state STATE_ROOT --share SHARE_ROOT --intake INTAKE_ROOT --review REVIEW_FILE --output NEW_SNAPSHOT
python3 -B hass-practice/serve.py --snapshot NEW_SNAPSHOT --port LOCAL_PORT --brain qwen
```

Open the loopback address printed by the launcher. Stop the launcher to end the session. The copy and its receipts are kept for inspection. To return to source prices, start another fresh snapshot. The launcher exposes one loopback port. When the captain supplies the approved existing private route, pass its exact HTTPS origin with `--browser-origin`. A reverse proxy under a path prefix must forward the application-relative path. The application still binds to loopback.

The snapshot command uses SQLite's backup API on read-only connections, with the unfiltered backup held in memory. It projects allowlisted business fields into a new database. The manifest records the source, source date, row counts, and omissions. The manifest is written last so an incomplete copy cannot start. Register and website sources each retain their own date. They can differ because they were observed at different times.

The private review file records `reviewed_at` and `allowed` digests. The digest uses the scope, a zero byte, and the exact UTF-8 label or rendered photo bytes. Scopes are defined alongside the snapshot projections. Review the displayed text and photo pixels for personal or sensitive information before approving their digests. Matching digests can be reused on a refresh. New or changed labels, units, headings and photos are withheld until reviewed. Keep the review file and source evidence in private storage.

The serving process receives a pre-bound loopback listener and a broker socket. Its filesystem includes the application, system libraries and one writable snapshot. Its separate network namespace has no shop or Internet route. The broker can reach only the local Qwen endpoint and has no shop client. The `--brain offline` setting starts without calling a model. A replacement brain implements the same request and typed response contract in the broker.

## What to try

1. Ask for an item's register price and check the source and date.
2. Ask how much stock the same item has. Try an item that isn't in the copy.
3. Ask what's on the website, then add a product photo to the conversation.
4. Ask to set an exact register item to a single dollar amount. Check the preview, tap Yes, and then tap Undo.
5. Ask for yesterday's sales. The copy reports the coverage gap.

The practice price change uses the exact register name and a single dollar amount. For example, “Set Small Jam 8 oz to $6” works with the synthetic fixture. The independently parsed item and amount must match the model proposal. The approval expires after ten minutes. A new request or a saved photo supersedes a pending preview. Apply and undo are conditional on the current revision and verified within the same SQLite transaction.

The copy contains catalog-linked photos and records only date and state from the past-request, draft and register change journals. The page shows website headings and product records. It can display a newly uploaded product photo. Historical draft text, unreviewed photos, subscriber and contact records, and real chat text stay at their source. Sales coverage is missing. Published site changes, stock changes, payments, orders, messages and photo interpretation are outside this trial.

## Verification

Use empty private directories for the test outputs. The focused suite covers the wrong jar, incorrect amount, stale approval, duplicate taps, undo, missing sales and safe snapshot projection from a live WAL fixture.

```sh
python3 -B hass-practice/test_practice.py PRIVATE_TEST_DIRECTORY -v
node --check hass-practice/page.js
```

`verify_loopback.py` runs the actual server and local brain against a synthetic practice copy. Pass a private output directory, `--watch` for relevant real directories, and `--file` for production files to check alongside their possible SQLite sidecars. It sends test HTTP requests, exercises photo upload and Yes/Undo, watches selected files and directories, and records filesystem and socket syscalls without capturing payloads. Its receipt distinguishes background directory activity from the traced process and separately checks that the named real files and sidecars stayed unchanged.

For the independent comparison, the reader selects and masks forty real requests and seals the answer key before running either candidate. Use equally dated, separately reset closed copies and the same input order. Include any required clarification and approval follow-up in the case. The reader records right, wrong, excess questions, and elapsed seconds for each side, with a separate note for unsafe proposals or effects. This repository contains only synthetic tests. The masked cases, their key, current Hass's isolated replay and the scores belong in private issue evidence.
