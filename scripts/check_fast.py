"""Offline fixtures for check-fast.sh; keep the extra probes small and explicit."""

import argparse
import os
import subprocess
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


def git(*args):
    return subprocess.check_output(['git', *args])


def nul_paths(raw):
    return set(os.fsdecode(raw).split('\0')) - {''}


def staged_mismatches():
    # The checks read working files, not the index. Comparing only with the
    # branch point can hide a staged edit if the working file was restored.
    diff = ('diff', '--no-renames', '--name-only', '-z')
    scope = ('--', 'hass/', 'scripts/check_fast.py', 'scripts/check-fast.sh')
    staged = nul_paths(git(*diff, '--cached', *scope))
    if not staged:
        return set()
    working = nul_paths(git(*diff, *scope))
    # A staged deletion recreated on disk is untracked, even if ignored.
    removed = nul_paths(git(*diff, '--cached', '--diff-filter=D', *scope))
    return (staged & working) | {path for path in removed if os.path.lexists(path)}


def changed_paths(base):
    # Compare the files being tested to the branch point. Include new files
    # and both sides of renames.
    ref = git('rev-parse', '--verify', '--end-of-options', f'{base}^{{commit}}').decode().strip()
    fork = git('merge-base', ref, 'HEAD').decode().strip()
    tracked = git('diff', '--no-renames', '--name-only', '-z', fork, '--')
    untracked = git('ls-files', '--others', '--exclude-standard', '-z')
    return nul_paths(tracked + untracked)


def probes_for(paths):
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


def run_named(names):
    suite = unittest.defaultTestLoader.loadTestsFromNames([f'hass.tests.{name}' for name in names])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return (result.wasSuccessful() and result.testsRun == len(names)
            and not result.skipped and not result.expectedFailures)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('base', nargs='?', default='origin/main', help='base ref (default: origin/main)')
    args = parser.parse_args()
    try:
        mismatches = staged_mismatches()
        if mismatches:
            paths = ', '.join(repr(path) for path in sorted(mismatches))
            parser.exit(1, f'Staged and working-tree bytes differ: {paths}. '
                           'Make those files match the index or unstage them, then rerun.\n')
        probes = probes_for(changed_paths(args.base))
    except subprocess.CalledProcessError:
        parser.exit(1, 'Cannot determine changed paths; check the index and base ref.\n')

    print('\n== focused hass/tests ==', flush=True)
    if not run_named(SMOKE):
        parser.exit(1, 'Focused checks did not all pass (no skips allowed).\n')
    print('\n== probes ==', flush=True)
    if probes:
        if not run_named(probes):
            parser.exit(1, 'Changed-path probes did not all pass (see failing case above).\n')
    else:
        print('No extra probes matched changed paths.', flush=True)
    # Same cross-cutting invariant gate as CI, even with no path match.
    attended_invariants.main()


if __name__ == '__main__':
    main()
