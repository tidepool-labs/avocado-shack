"""Offline fixtures for check-fast.sh; keep the extra probes small and explicit."""

import argparse
from contextlib import contextmanager
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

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
CONVERSION_ATTRIBUTES = {b'filter', b'text', b'crlf', b'eol', b'ident', b'working-tree-encoding'}


class UnsupportedSnapshot(ValueError):
    """Git cannot safely represent the working bytes for this check."""


def git(*args, env=None, input=None):
    return subprocess.run(['git', *args], env=env, input=input, check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


def tree_diff(old, new, *, env, filters=()):
    raw = git('diff-tree', '--no-renames', '-r', '--name-only', '-z', *filters, old, new, env=env)
    return set(raw.split(b'\0')) - {b''}


def require_plain_inputs():
    # A Git tree binds the link name, not the bytes that lint or Python reads.
    # Inspect the disk before either check; an ignored link can also be imported.
    for path in ('hass', 'scripts', 'scripts/__init__.py', *sorted(RUNNER_FILES)):
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            raise UnsupportedSnapshot(f'symlink on a check input: {path!r}')
    directories = ['hass']
    while directories:
        with os.scandir(directories.pop()) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise UnsupportedSnapshot(f'symlink on a check input: {entry.path!r}')
                if entry.is_dir(follow_symlinks=False):
                    directories.append(entry.path)


def require_unconverted_paths(env, forced):
    # Use the effective attributes of the same worktree and index as git add.
    # Ruff and unittest read disk bytes, not files produced by Git conversions.
    autocrlf = git('config', '--get', '--default', 'false', 'core.autocrlf', env=env)
    if autocrlf.strip().lower() not in (b'false', b'off', b'no', b'0'):
        raise UnsupportedSnapshot('core.autocrlf can change working bytes')
    paths = git('ls-files', '--cached', '--others', '--exclude-standard', '-z', env=env)
    paths += b''.join(path + b'\0' for path in sorted(forced))
    # --all omits unspecified attributes, without conflating that state with
    # literal values such as a custom clean driver named "unspecified".
    attrs = git('check-attr', '--all', '-z', '--stdin', env=env, input=paths)
    fields = iter(attrs.split(b'\0')[:-1])
    for path, attr, _ in zip(fields, fields, fields, strict=True):
        if attr in CONVERSION_ATTRIBUTES:
            raise UnsupportedSnapshot(f'Git attribute {os.fsdecode(attr)} on {os.fsdecode(path)!r} '
                                      'is not supported by the fast check')


@contextmanager
def snapshot(head, head_tree):
    require_plain_inputs()
    real_index = os.fsdecode(git('rev-parse', '--path-format=absolute', '--git-path', 'index').removesuffix(b'\n'))
    real_objects = os.fsdecode(git('rev-parse', '--path-format=absolute', '--git-path', 'objects').removesuffix(b'\n'))
    # A C-quoted alternate remains one path even if it contains a separator.
    alternate = '"' + real_objects.replace('\\', '\\\\').replace('"', '\\"') + '"'
    inherited = os.environ.get('GIT_ALTERNATE_OBJECT_DIRECTORIES')
    with tempfile.TemporaryDirectory(prefix='hass-check-fast-') as tmp:
        objects = os.path.join(tmp, 'objects')
        os.mkdir(objects)
        staged_index = os.path.join(tmp, 'staged-index')
        try:
            shutil.copyfile(real_index, staged_index)
        except FileNotFoundError:
            pass  # Git treats a missing index as empty.
        env = dict(os.environ, GIT_OBJECT_DIRECTORY=objects, GIT_INDEX_FILE=staged_index,
                   GIT_ALTERNATE_OBJECT_DIRECTORIES=alternate + (os.pathsep + inherited if inherited else ''))
        index = git('write-tree', env=env).decode().strip()
        added = tree_diff(head_tree, index, env=env, filters=('--diff-filter=A',))

        # Seed from HEAD so a staged removal recreated on disk is still seen,
        # even if the recreated file is ignored. The real index is never written.
        env = dict(env, GIT_INDEX_FILE=os.path.join(tmp, 'working-index'))
        git('read-tree', head, env=env)
        # Force in only ignored working files already added to the real index.
        force = set()
        if added:
            ignored = git('ls-files', '--others', '--ignored', '--exclude-standard', '-z', env=env)
            force = added.intersection(ignored.split(b'\0'))
        require_unconverted_paths(env, force)
        git('add', '-A', '--', '.', env=env)
        if force:
            git('update-index', '--add', '-z', '--stdin', env=env, input=b'\0'.join(sorted(force)) + b'\0')
        tested = git('write-tree', env=env).decode().strip()
        yield tested, index, env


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


def run_invariants():
    from hass.tests import attended_invariants

    attended_invariants.main()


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
        with snapshot(head, head_tree) as (tested, index, env):
            changed = {os.fsdecode(path) for path in tree_diff(f'{base}^{{tree}}', tested, env=env)}
            # Smoke and invariants load hass/ even if no extra probe is selected.
            mixed = tree_diff(head_tree, index, env=env) & tree_diff(index, tested, env=env)
        covered = sorted(path for path in map(os.fsdecode, mixed)
                         if path.startswith('hass/') or path in RUNNER_FILES)
    except UnsupportedSnapshot as exc:
        print(f'TESTED tree=unknown head={head} certifies=none base={base}', flush=True)
        return result('REFUSE-GIT', 4, str(exc))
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
        run_invariants()
    except (OSError, SystemExit, KeyboardInterrupt) as exc:
        return result('FAIL', 1, str(exc) or 'interrupted')
    try:
        with snapshot(head, head_tree) as (rechecked, rechecked_index, _):
            if rechecked != tested:
                return result('FAIL', 1, 'working tree changed during checks; rerun without concurrent edits')
            if rechecked_index != index:
                return result('FAIL', 1, 'staged tree changed during checks; rerun without concurrent edits')
    except (OSError, subprocess.CalledProcessError, UnsupportedSnapshot) as exc:
        return result('REFUSE-GIT', 4, f'cannot recheck tested tree ({exc})')
    return result('PASS', 0, 'ruff, focused checks, selected probes and attended invariants passed')


if __name__ == '__main__':
    raise SystemExit(main())