# Keep local Hass reports before updating an existing checkout

Only five files under `reports/` are tracked: a test or a working instruction uses each of them (`KEPT` in `tools/retain_hass_reports.py`). All other reports are local only. A page or comment that names another `reports/...` file means the private copy. [#996](https://github.com/tidepool-labs/avocado-shack/pull/996) stopped tracking the first 19, a later change the rest. An ordinary Git update to either change **removes clean tracked copies from the working directory**. Ignore rules only prevent re-adding files; they do not protect previously tracked copies. The author checkout was preserved separately, and repository history is not a local working copy.

Before an affected checkout advances, its owner must quiesce anything writing to it or updating its branch and make a verified local backup. Do this separately for each checkout because its working copies may differ. Use an existing owner-only directory on authorized private, local storage, outside the repository and not synced or shared. Only back up material you are authorized to retain; stop for the privacy owner if there is a credential or secret concern. Do not send the files, paste them into a ticket, or add a backup to Git.

1. Fetch approved main without updating the working tree. Record the full approved target commit as `APPROVED_TARGET_SHA`. Extract the guarded helper from that same commit, using `git show APPROVED_TARGET_SHA:tools/retain_hass_reports.py`, into a new file in the owner-only directory. Never use a helper from another revision: the one of #998 checks only the 19 files of #996 and lets the update delete all other reports without a backup. Use absolute paths for the private directory and checkout.
2. Run the helper against the checkout that still tracks the files. The destination must not already exist. The tool copies actual working bytes, not committed versions, and verifies each copy. It does not modify the checkout, fetch, or update anything.

```sh
python3 -B PRIVATE_DIR/retain_hass_reports.py CHECKOUT_ROOT PRIVATE_DIR/reports-archive
```

3. Advance using the same helper, archive and pinned target. This is the update command for the affected checkout; plain `git pull` bypasses the check. The helper compares affected working files to the completed archive before fast-forwarding, refuses missing or changed copies, and does not overwrite ignored files. If it refuses, reconcile the input with the owner; never force the update.

```sh
python3 -B PRIVATE_DIR/retain_hass_reports.py CHECKOUT_ROOT PRIVATE_DIR/reports-archive --advance APPROVED_TARGET_SHA
```
4. Keep the verified copies in private storage. The report paths should now be absent from `git ls-files`; they are expected to stay out of the tracked tree. Read from the private backup rather than copying it back into a public checkout. If an update already removed a file and no verified backup exists, stop and reconcile with the checkout owner; its Git history cannot recover uncommitted working bytes.

To inspect the old revision in this checkout, use `git switch --detach --no-overwrite-ignore APPROVED_OLD_SHA` with the approved old revision. An ordinary switch back can silently replace later ignored copies with the old committed bytes. If the guarded switch refuses, leave the checkout as it is and reconcile with the owner; do not force it. Do not publish or re-track the retired reports as part of an undo.
