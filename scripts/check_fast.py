"""Offline fixtures for check-fast.sh; keep the extra probes small and explicit."""

import argparse
import os
import subprocess
import tempfile
import unittest

from hass.tests import attended_invariants

SMOKE = (
    'test_status_pause.PauseTests.test_pause_blocks_apply_until_resume_and_survives_restart',
    'test_photo_draft.PhotoDraftTests.test_photo_opens_one_needs_details_draft_and_stores_the_original_once',
    'test_unknown_approval_code.UnknownCodeTestCase.test_unknown_code_never_approves_or_cancels',
    'test_publish_csp.PublishedPolicy.test_all_published_pages_have_one_early_exact_policy',
)

# PROBE-CATALOGUE: each mapping points at the existing fixture that asserts
# consumer state, not merely the caller's return code. Do not duplicate tests
# already run by attended_invariants.
PUBLISH_PROBES = (
    'test_publish_live.AdmittedSession.test_27_a_stop_asserted_during_the_namespace_walk_still_wins_at_open_and_at_launch',
    'test_publish_live.AdmittedSession.test_28_an_entry_put_at_a_marker_name_just_before_its_exclusive_create_is_never_clobbered_or_adopted',
)
CLOVER_PROBES = (
    'test_clover_admission.TransportBoundary.test_stop_while_final_guard_checks_fence_sends_no_request',
)
RUNNER_FILES = {'scripts/check_fast.py', 'scripts/check-fast.sh'}


def git(*args, env=None):
    return subprocess.check_output(['git', *args], env=env, stderr=subprocess.PIPE)


def tree_diff(old, new):
    raw = git('diff-tree', '--no-renames', '-r', '--name-only', '-z', old, new)
    return set(os.fsdecode(raw).split('\0')) - {''}


def working_tree(head):
    # The temporary index records tracked and nonignored untracked disk bytes,
    # without staging anything for the user.
    with tempfile.TemporaryDirectory(prefix='hass-check-fast-') as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, 'index'))
        git('read-tree', head, env=env)
        git('add', '-A', '--', '.', env=env)
        return git('write-tree', env=env).decode().strip()


def probes_for(paths):
    if paths & RUNNER_FILES:
        return PUBLISH_PROBES + CLOVER_PROBES
    probes = ()
    if paths & {
        'hass/publish_live.py', 'hass/fence_bootstrap.py', 'hass/release_journal.py',
        'hass/held_challenge.py', 'hass/tests/test_publish_live.py',
    }:
        probes += PUBLISH_PROBES
    if paths & {
        'hass/clover/admission.py', 'hass/clover/apply.py', 'hass/clover/transport.py',
        'hass/clover/journal.py', 'hass/tests/test_clover_admission.py',
    }:
        probes += CLOVER_PROBES
    return probes


def lint():
    print('\n== ruff ==', flush=True)
    return subprocess.call(['ruff', 'check', '--no-cache', '--select', 'E9,F63,F7,F82',
                            'hass/', 'scripts/check_fast.py']) == 0


def run_named(names):
    suite = unittest.defaultTestLoader.loadTestsFromNames([f'hass.tests.{name}' for name in names])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return (result.wasSuccessful() and result.testsRun == len(names)
            and not result.skipped and not result.expectedFailures)


def result(status, code, why):
    print(f'RESULT {status} exit={code}: {why}', flush=True)
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('base', nargs='?', default='origin/main', help='base ref (default: origin/main)')
    args = parser.parse_args(argv)
    head = base = 'unknown'
    try:
        head = git('rev-parse', '--verify', 'HEAD^{commit}').decode().strip()
        ref = git('rev-parse', '--verify', '--end-of-options', f'{args.base}^{{commit}}').decode().strip()
        base = git('merge-base', ref, head).decode().strip()
        head_tree = git('rev-parse', f'{head}^{{tree}}').decode().strip()
        tested = working_tree(head)
        index = git('write-tree').decode().strip()
        changed = tree_diff(f'{base}^{{tree}}', tested)
        # Keep the existing wider refusal scope: smoke and invariants load hass/
        # even when none of the extra probes are selected.
        mixed = tree_diff(head_tree, index) & tree_diff(index, tested)
        covered = sorted(path for path in mixed if path.startswith('hass/') or path in RUNNER_FILES)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f'TESTED tree=unknown head={head} certifies=none base={base}', flush=True)
        return result('REFUSE-GIT', 4, f'cannot determine tested tree; check the index and base ref ({exc})')

    certifies = head if tested == head_tree else 'none'
    print(f'TESTED tree={tested} head={head} certifies={certifies} base={base}', flush=True)
    print(f'CHANGED n={len(changed)}', flush=True)
    if covered:
        paths = ', '.join(map(repr, covered))
        return result('REFUSE-MIXED', 2, f'staged and working files differ on covered paths: {paths}; commit or stash')
    if not changed:
        return result('REFUSE-NOTHING', 3, f'nothing to check against {base}; staged-only changes were not tested')

    probes = probes_for(changed)
    names = ' '.join(probes) or '(none: no changed path is covered by extra probes)'
    total = len(PUBLISH_PROBES) + len(CLOVER_PROBES)
    print(f'SELECTED {len(probes)} of {total}: {names}', flush=True)
    try:
        if not lint():
            return result('FAIL', 1, 'ruff did not pass')
        print('\n== focused hass/tests ==', flush=True)
        if not run_named(SMOKE):
            return result('FAIL', 1, 'focused checks did not all pass (no skips allowed)')
        print('\n== probes ==', flush=True)
        if probes and not run_named(probes):
            return result('FAIL', 1, 'changed-path probes did not all pass (no skips allowed)')
        # Same cross-cutting invariant gate as CI, even with no path match.
        attended_invariants.main()
    except (OSError, SystemExit, KeyboardInterrupt) as exc:
        return result('FAIL', 1, str(exc) or 'interrupted')
    try:
        if working_tree(head) != tested:
            return result('FAIL', 1, 'working tree changed during checks; rerun without concurrent edits')
    except (OSError, subprocess.CalledProcessError) as exc:
        return result('REFUSE-GIT', 4, f'cannot recheck tested tree ({exc})')
    return result('PASS', 0, 'ruff, focused checks, selected probes and attended invariants passed')


if __name__ == '__main__':
    raise SystemExit(main())