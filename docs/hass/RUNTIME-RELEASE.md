# One-command Hass runtime release (AVB-04)

**The script is not a deployment, and it is not live proof.** An operator (attended,
or unattended under G's 2026-12-05 standing approval) can
move the runtime and its matching host pin together, or automatically put
both back after a failed move. Without `--apply --attended` or `--apply --unattended`
it prints a plan using
Git metadata only: no host/config reads, service calls or writes. A receipt-bound
undo is apply-only.

## Before the operator runs it

- Use an independently reviewed, stable tools checkout **outside the live runtime**.
  Invoke it with the Hass venv Python; do not install it into `~/agent-work/bin`.
- Approval: G approved unattended Hass installs with automatic rollback on 2026-12-05
  ("Simplify. Go ahead and get everything live ASAP"; spec 004-hass-simplify-live), so
  `--unattended` needs no person at a keyboard. `--attended` still requires an
  interactive terminal. Flags acknowledge that approval; they do not create it.
- Choose an exact, independently reviewed and CI-green merged-main commit. Fetch
  main separately and confirm that commit is on it. The script checks local
  `origin/main` ancestry, not GitHub approval/CI freshness; it never fetches or merges.
- Record the current full runtime SHA. Both SHAs must be 40 lowercase hex
  characters. If HEAD is named, also supply the exact local `--expected-old-ref`
  (`refs/heads/...`); omission requires detached HEAD. No-op moves are refused.
- The old runtime must be clean, correctly pinned, healthy, inbox clear, services
  and backup timer active, with zero receiver/worker restarts. **No pre-existing
  self-test failure is waived.** AVB-03's recorded `relay-stuck` failure must clear
  before a move with this script. Its pending phone check remains a separate gate.
- No state/schema migration, new service, unit edit, interpreter change, Clover
  activation, token, publishing or Mac-forwarder upgrade is included. Do not use
  this tool for a target requiring incompatible persistent-state changes: rollback
  restores code/config, **not** databases or actions processed after services start.

## One command

Replace `TOOLS`, `OLD40`, and `TARGET40` below with the stable tools checkout path
and the two full SHAs. Default host/runtime/state paths are the AVB-03 paths.

```text
~/.local/share/hass/venv/bin/python3 -B TOOLS/hass/runtime_release.py --expected-old OLD40 --target TARGET40 --apply --attended
```

Omit `--apply --attended` for the metadata-only plan. Attended apply requires an interactive
terminal. `--runtime`, `--host`, `--state-root`, `--python` and `--receipts` are explicit
path overrides, intended for isolated fixtures or an operator-confirmed layout;
never point tests at live paths. Path overrides do not grant release authority.

## Unattended

Same gates, same automatic rollback, no terminal. Run it as a transient user unit so it
outlives the shell that started it, with Node 22 first on `PATH` (a bare `systemd-run`
gets Node 18 and staging refuses):

```text
systemd-run --user --unit hass-release-YYYYMMDD-HHMM --same-dir --collect --setenv=PATH=NODE22DIR:/usr/bin:/bin \
  ~/.local/share/hass/venv/bin/python3 -B TOOLS/hass/runtime_release.py --expected-old OLD40 --target TARGET40 --apply --unattended
```

Read the result from the unit's exit status and the newest receipt (`mode` is
`unattended`). A `refused`, `rolled-back` or `rollback-failed` receipt is a STOP: fix the
recorded `failed_step` / `refusal_reason` through a reviewed change before any new
attempt; there is no automatic retry. A pending marker is handled as described below.

## Undo a completed release

Use the same reviewed tool, runtime, host, state and receipt paths. For the last
successful forward run only, swap the full `OLD40` and `TARGET40` and supply its
`run-XXXXXXXX` folder name (not a path):

```text
~/.local/share/hass/venv/bin/python3 -B TOOLS/hass/runtime_release.py --expected-old TARGET40 --target OLD40 --undo-from run-XXXXXXXX --apply --attended
```

The forward run must have used this tool version. The pointer in Git metadata
binds undo to the latest completed run; a prior or incomplete receipt cannot
authorize an undo. The current checkout must be detached at `TARGET40` and the
host must still match what that run wrote. Undo stages and backs up again and
requires a stopped, empty work queue before switching. It restores the exact
previous host bytes and local branch (or detached state) without moving any ref.
If the retained branch moved, or the host/config changed, stop and reconcile;
do not reset the branch, bypass the checker, or restore message databases. A
successful undo cannot itself be undone by receipt; use a normal reviewed release.

## What happens

1. Verify the clean runtime and its checkout form, and target ancestry for a
   forward release. Acquire a nonblocking
   per-runtime lock in Git metadata, independent of the receipt path. A pending
   interrupted move refuses a new move, even with a different receipt directory.
2. Privately validate the host file and matching pin. Run the existing host check
   and live self-test (no model test). No host values or child-command output are
   printed. The existing host checker may validate the installed key; the release
   tool itself never opens, copies, changes or prints any credential file.
3. Make a separate detached staging worktree. Run `hass/acceptance.py` and
   `hass/tests/run_parallel.py` with the service interpreter. Any nonzero result
   stops before downtime; AVB-03's parallel-only failures are not excused/retried.
4. Run the existing backup oneshot and require `Result=success`. Save the original
   host bytes as a private 0600 `host.before`. No state/database copy is restored.
5. Record recovery metadata **before** stopping health timer, worker and receiver.
   Verify all inactive and health service idle. Recheck runtime and unchanged host.
6. Switch the runtime, atomically change **only** `runtimeCommit` semantically,
   run the host check, start receiver/worker/health timer, wait 30 seconds, and
   require active services, zero restarts, a passing live self-test, and clean HEAD.
7. On failure or interruption after the checkout was attempted, stop the units and
   check the inbox, outbox, relay and card receipts again. The target may have
   accepted new work since the forward check. Only after a complete zero result,
   with the units still stopped and host unchanged, restore the old checkout and
   host pin, validate, start and self-test. If the check fails, keep the recovery
   marker and inspect unit state (exit 2); do not start the old reader or rewind
   messages to clear the check. A refusal before the checkout does not downgrade.

Staging (`acceptance.py` + `run_parallel.py`) has its own shared 5400-second budget
(`STAGING_BUDGET_SECONDS`), with no retries or timeout override flag. The value is
at least 1.5 times a completed passing on-host rehearsal of both phases (service
interpreter, Node 22, nothing else running): acceptance 971 s plus
run_parallel 1944 s = 2915 s (2026-11-27; 1.5x = 4373 s). The old 1800-second cap refused that
run before backup. Run the release from a terminal whose `node` is v22; a Node 18
`PATH` (for example a bare `systemd-run`) fails the renderer tests and refuses.
`run_parallel.py` gives every shard its own empty `TMPDIR`, as hosted CI does, so
tests that inspect the temporary directory cannot see a sibling shard. The release
runs both staging phases with a `TMPDIR` it creates and owns; a timeout SIGKILLs
the children (so their own cleanup never runs) and the release then removes that
whole tree. Shard directories add only `/hpXXXXXXXX/N` to the path, and tests that
bind Unix sockets under `TMPDIR` bind a relative name, so a deep `TMPDIR` (for
example an agent scratch directory) cannot hit the ~107-byte socket path limit. The normal
work budget remains 900 seconds excluding those staging tests; switching only
starts with at least 180 seconds left of that budget. Recovery gets a separate 180 seconds plus
one bounded emergency-stop attempt. A timeout kills the whole child process group
before recovery. The backup timer is left alone; no units are installed/reloaded.

## Results and interrupted recovery

- Exit **0**: plan-only, or `RELEASE released`. Distinguish these explicitly.
- Exit **1**: refused before the move, or `RELEASE rolled-back`; read the phase.
- Exit **2**: `RELEASE rollback-failed`; an emergency stop was attempted, **not a
  promise that the stop succeeded**. The operator must inspect actual unit state.

Progress output is best-effort; losing it does not interrupt the recovery checks.
Losing the terminal (SIGHUP) does not cancel a move that passed the attended TTY
check (an unattended run has no terminal). Ctrl-C and SIGTERM still request cancellation and recovery. If the terminal
or output disconnects, inspect the receipt and unit state before retrying.

Private receipts: `~/.local/state/hass-releases/run-*/receipt.json` contain phase,
commit IDs, paths, checkout identities, undo source, the host preimage hash (if
read), elapsed seconds, and a `witness`. For `refused` (before the switch),
`rolled-back`, or `rollback-failed`, the receipt and a private `run.log` give
the original `failed_step` (for example, `staging-tests` or `target-selftest`)
and fixed `refusal_reason`. `interrupted-or-error` means no recognized guard
code was available. Neither file includes child output or exception text.
Plan-only and refusals before a private run directory is created do not write
receipts. Older receipts may lack one or both fields. These fields do not clear
a pending marker or authorize a retry.

The `witness` records:
- `backup_invocation` + `backup_job` + `backup_scope`: the one fresh successful backup
  this run requested and waited for. Before any stop the unit must have been idle when
  asked, then report a new successful InvocationID (not the all-zero ID) whose main
  process ran between the ask and the return of `systemctl start` (monotonic clock), and
  the user journal must hold exactly one start job of the unit since the ask, done, for
  that same invocation. A second run, a journal that never shows the done record, or
  any other value refuses. `backup_scope` is fixed to
  `requested-and-waited; start job may be shared`: systemd merges identical start
  requests, so a timer or manual request queued after the idle read can share this
  run's job. The receipt therefore does NOT claim the installer was the only requester;
  it claims the backup it waited for ran inside its window, before any stop, and
  succeeded. That shared run is the same fresh backup used for rollback.
- `boot_id` and `pinned_boottime_ns`: CLOCK_BOOTTIME read after the host pin replace
  returned.
- `units`: for receiver and worker, the InvocationID and `launch_boottime_min_ns` = the
  kernel's start time of the current main PID (`/proc/<pid>/stat` starttime, rounded
  down to a clock tick, so a lower bound). MainPID must equal ExecMainPID, NRestarts 0,
  and the snapshot must be unchanged around the kernel read. A launch not after the pin,
  another boot, or an unstable/unreadable process rolls the move back. systemd's
  ExecMain timestamps are not used for this order (they can trail the fork), and no
  wall-clock value is compared. `host.before` is private config,
not a report attachment: never paste, commit or export it. Keep the same receipt
root. Staging cleanup is best-effort, never forced.

SIGKILL, power loss or a second interruption can prevent automatic recovery.
`runtime-release.pending` in `git rev-parse --absolute-git-dir` points to the private
run folder. A pending marker is a STOP, not permission to retry. The attended
operator verifies the receipt and original pin, stops all three units, confirms
inactive/health idle and a clean expected HEAD. Before switching back, run the
stable tools checkout's `scripts/hass/install_pending_work.py --complete` with
`--inbox` and `--conversation` pointing at their databases in the configured state
directory and `--relay` at `relay.sqlite3` beside the host file. If it cannot prove
all four counts zero, leave the marker and stores intact. With the units still
stopped, the host unchanged and the checks passed, restore the receipt's old SHA
and checkout form. If it records `old_ref`, reattach only when that exact local
ref still points at the old SHA, without moving it. Restore the run's `host.before`
with mode preserved, run the existing host check,
then start the three units and run the live self-test. Preserve an externally
edited host for manual reconciliation; never restore over it blindly. Remove the
pending marker only after verified recovery. If rolling back after the pointer to
the latest release was updated, restore `runtime-release.last` from this run's
`last.before`, verifying its `last_before_sha256` from the receipt (a null hash
records that there was no prior pointer). Automatic rollback preserves that
pointer and refuses to overwrite an unrelated value. No automatic resume or
retry exists.

## Evidence boundary

`python3 -B -m unittest hass.tests.test_runtime_release -v` exercises real temporary
Git checkouts and host-file writes with synthetic host data. Service/test boundaries
are simulated; subprocess failure/timeout and the plan CLI also execute for real.
These tests prove rollback mechanics, not live service behavior or a 15-minute move.
**The required second live move, its elapsed time, fail=0 self-test and G's phone
status check must be supplied by the attended operator before AVB-04 is accepted.**
