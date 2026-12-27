# Keep local Hass reports before updating an existing checkout

[#996](https://github.com/tidepool-labs/avocado-shack/pull/996) stops tracking 19 historical report files. An ordinary Git update to that change **removes clean tracked copies from the working directory**. Ignore rules only prevent re-adding files; they do not protect previously tracked copies. The author checkout was preserved separately, and repository history is not a local working copy.

Before an affected checkout advances, its owner must quiesce anything writing to it or updating its branch and make a verified local backup. Do this separately for each checkout because its working copies may differ. Use an existing owner-only directory on authorized private, local storage, outside the repository and not synced or shared. Only back up material you are authorized to retain; stop for the privacy owner if there is a credential or secret concern. Do not send the files, paste them into a ticket, or add a backup to Git.

1. On the existing checkout, fetch the reviewed revision without updating the working tree. `git fetch origin refs/pull/996/head` is fetch-only. Compare `git rev-parse FETCH_HEAD` to the exact independently approved head before using it. Extract only the helper using `git show APPROVED_SHA:tools/retain_hass_reports.py` into a new file in the owner-only directory. Replace `APPROVED_SHA` below with that full verified SHA and choose absolute paths for the private directory and checkout.
2. Run the helper against the checkout that still tracks the files. The destination must not already exist. The tool copies actual working bytes, not committed versions, and verifies each copy. It does not modify the checkout, fetch, or update anything.

```sh
python3 -B PRIVATE_DIR/retain_hass_reports.py CHECKOUT_ROOT PRIVATE_DIR/reports-before-996
```

3. Advance the checkout only after exit zero, the verified-copy message, and the `COMPLETE` file in the new backup directory. Failure or an incomplete directory is not clearance. Keep any partial data private and don't update until the missing files or other errors have been reconciled and a new backup verified. If the checkout has pending changes, handle them with its owner before updating; never force the update. An ordinary clean checkout can then use `git pull --ff-only` when the approved change is on main.
4. Keep the verified copies in private storage. The report paths should now be absent from `git ls-files`; they are expected to stay out of the tracked tree. Read from the private backup rather than copying it back into a public checkout. If an update already removed a file and no verified backup exists, stop and reconcile with the checkout owner; its Git history cannot recover uncommitted working bytes.

To inspect the old revision in this checkout, use `git switch --detach --no-overwrite-ignore APPROVED_OLD_SHA` with the approved old revision. An ordinary switch back can silently replace later ignored copies with the old committed bytes. If the guarded switch refuses, leave the checkout as it is and reconcile with the owner; do not force it. Do not publish or re-track the retired reports as part of an undo.
