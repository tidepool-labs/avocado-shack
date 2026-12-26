"""The fast check binds selection to Git trees and refuses ambiguous inputs."""

import contextlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import check_fast

PUBLISHER = Path('hass/publish_live.py')
PROBE_FILE = Path('hass/tests/test_publish_live.py')
WRAPPER = Path(check_fast.__file__).with_name('check-fast.sh')
HEAD = r'[0-9a-f]{40}'


class TestedTree(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(tmp.name)
        # Real Git is needed to cover rename, index vs. disk, and object ids.
        self.git('init', '-q')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('config', 'commit.gpgsign', 'false')
        self.git('config', 'core.autocrlf', 'false')
        PROBE_FILE.parent.mkdir(parents=True)
        for path in (PUBLISHER, PROBE_FILE, Path('README.md')):
            path.write_text('original\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        self.head = self.git('rev-parse', 'HEAD')

    @staticmethod
    def git(*args):
        return subprocess.check_output(['git', *args], text=True).strip()

    def check(self, expected, *, base='HEAD', probe_pass=True, during_checks=None):
        out = io.StringIO()
        with (
            patch.object(check_fast, 'run_named', side_effect=[True, probe_pass]) as run,
            patch.object(check_fast, 'lint', return_value=True) as lint,
            patch.object(check_fast, 'run_invariants', side_effect=during_checks) as invariants,
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(check_fast.main(['--', base]), expected)
        binding, *_ = out.getvalue().splitlines()
        if expected == 4 and during_checks is None:
            self.assertRegex(binding, rf'^TESTED tree=unknown head=(?:unknown|{HEAD}) certifies=none base=(?:unknown|{HEAD})$')
        else:
            self.assertRegex(binding, rf'^TESTED tree={HEAD} head={self.head} certifies=(none|{self.head}) base={HEAD}$')
        if expected >= 2 and during_checks is None:
            lint.assert_not_called()
            run.assert_not_called()
            invariants.assert_not_called()
        elif expected == 0 or during_checks is not None:
            invariants.assert_called_once_with()
        return out.getvalue(), run

    def test_unstaged_covered_edit_is_tested_but_cannot_certify_head(self):
        PUBLISHER.write_text('working\n')
        output, run = self.check(0)
        self.assertIn('certifies=none', output)
        self.assertIn('CHANGED n=1', output)
        self.assertEqual(run.call_args.args, (check_fast.PUBLISH_PROBES,))
        self.assertEqual(self.git('diff', '--cached', '--name-only'), '')

    def test_filtered_working_edit_refuses_before_add_or_checks(self):
        # Use effective attributes outside the tracked tree. The driver name
        # is deliberately identical to Git's display for an unspecified attr.
        Path('.git/info/attributes').write_text(f'/{PUBLISHER} filter=unspecified\n')
        self.git('config', 'filter.unspecified.clean', 'false')
        self.git('config', 'filter.unspecified.required', 'true')
        PUBLISHER.write_text('working\n')
        output, _ = self.check(4)
        self.assertIn(f"Git attribute filter on '{PUBLISHER}'", output)

    def test_normalization_without_attributes_refuses(self):
        self.git('config', 'core.autocrlf', 'input')
        PUBLISHER.write_bytes(b'original\r\n')
        output, _ = self.check(4)
        self.assertIn('core.autocrlf can change working bytes', output)

    def test_committed_change_certifies_only_the_tested_head(self):
        base = self.head
        Path('README.md').write_text('changed\n')
        self.git('commit', '-qam', 'change')
        self.head = self.git('rev-parse', 'HEAD')
        output, run = self.check(0, base=base)
        self.assertIn(f'tree={self.git("rev-parse", "HEAD^{tree}")}', output)
        self.assertIn(f'certifies={self.head} base={base}', output)
        self.assertIn('SELECTED 0 of 3: (none:', output)
        run.assert_called_once_with(check_fast.SMOKE)

    def test_tracked_symlink_refuses_before_loading_checks(self):
        base = self.head
        target = Path('fixture.py')
        target.write_text('pass\n')
        PUBLISHER.unlink()
        PUBLISHER.symlink_to('../fixture.py')
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture link')
        self.head = self.git('rev-parse', 'HEAD')
        output, _ = self.check(4, base=base)
        self.assertIn(f'symlink on a check input: {str(PUBLISHER)!r}', output)

    def test_ignored_symlinked_directory_still_refuses(self):
        link = Path('hass/fixture_link')
        Path('fixture_dir').mkdir()
        Path('.git/info/exclude').write_text(f'/{link}\n')
        link.symlink_to('../fixture_dir', target_is_directory=True)
        output, _ = self.check(4)
        self.assertIn(f'symlink on a check input: {str(link)!r}', output)

    def test_symlink_introduced_during_checks_cannot_pass(self):
        Path('README.md').write_text('change before checks\n')
        Path('fixture.py').write_text('pass\n')

        def swap_input():
            PUBLISHER.unlink()
            PUBLISHER.symlink_to('../fixture.py')

        output, _ = self.check(4, during_checks=swap_input)
        self.assertIn('cannot recheck tested tree (symlink on a check input:', output)
        self.assertNotIn('RESULT PASS', output)

    def test_wrapper_refuses_link_before_importing_runner(self):
        Path('scripts').mkdir()
        wrapper = Path('scripts/check-fast.sh')
        wrapper.write_bytes(WRAPPER.read_bytes())
        Path('fixture.py').write_text('pass\n')
        Path('scripts/check_fast.py').symlink_to('../fixture.py')
        run = subprocess.run(['bash', str(wrapper)], capture_output=True, text=True)
        self.assertEqual(run.returncode, 4, run.stdout + run.stderr)
        self.assertIn('symlink on a check input: scripts/check_fast.py', run.stderr)

    def test_staged_rename_selects_missing_probe_at_its_old_path(self):
        self.git('mv', str(PROBE_FILE), 'renamed test.py')
        output, run = self.check(1, probe_pass=False)
        self.assertIn('CHANGED n=2', output)
        self.assertIn('RESULT FAIL exit=1', output)
        self.assertEqual(run.call_args.args, (check_fast.PUBLISH_PROBES,))

    def test_hidden_staged_publisher_change_refuses_before_any_checks(self):
        self.stage_then_restore(PUBLISHER)
        output, _ = self.check(2)
        self.assertIn('RESULT REFUSE-MIXED exit=2', output)
        self.assertIn(str(PUBLISHER), output)
        self.assertIn(self.git('rev-parse', 'HEAD^{tree}'), output)

    def test_refusal_does_not_store_untracked_content_in_repository(self):
        # A temporary index alone still writes working-only blobs to .git/objects.
        self.stage_then_restore(PUBLISHER)
        note = Path('fixture note.txt')
        note.write_text('synthetic untracked content\n')
        oid = self.git('hash-object', '--no-filters', str(note))
        index_before = Path('.git/index').read_bytes()
        self.check(2)
        result = subprocess.run(['git', 'cat-file', '-e', oid], capture_output=True)
        self.assertNotEqual(result.returncode, 0, 'working-only blob was retained')
        self.assertEqual(Path('.git/index').read_bytes(), index_before)

    def test_force_added_ignored_file_matches_disk(self):
        # A HEAD-only index mistakes force-tracked files for ignored untracked files.
        new = Path('hass/new fixture.py')
        ignored = Path('hass/ignored.py')
        Path('.git/info/exclude').write_text(f'/{new}\n/{ignored}\n')
        new.write_text('matching staged and working bytes\n')
        ignored.write_text('ignored and not staged\n')
        self.git('add', '-f', '--', str(new))
        index_before = Path('.git/index').read_bytes()
        output, _ = self.check(0)
        self.assertIn('CHANGED n=1', output)
        self.assertIn('certifies=none', output)
        self.assertEqual(Path('.git/index').read_bytes(), index_before)
        new.write_text('different working bytes\n')
        output, _ = self.check(2)
        self.assertIn(str(new), output)

    def test_hidden_uncovered_change_is_not_a_checked_change(self):
        self.stage_then_restore(Path('README.md'))
        output, _ = self.check(3)
        self.assertIn('RESULT REFUSE-NOTHING exit=3', output)

    def stage_then_restore(self, path):
        original = path.read_bytes()
        path.write_text('staged\n')
        self.git('add', str(path))
        path.write_bytes(original)

    def test_clean_main_is_not_a_pass(self):
        output, _ = self.check(3)
        self.assertIn('CHANGED n=0', output)

    def test_persistent_worktree_change_during_checks_cannot_pass(self):
        Path('README.md').write_text('before checks\n')
        output, _ = self.check(1, during_checks=lambda: Path('README.md').write_text('during checks\n'))
        self.assertIn('working tree changed during checks', output)

    def test_staged_edit_during_checks_cannot_certify_original_head(self):
        base = self.head
        Path('README.md').write_text('committed change\n')
        self.git('commit', '-qam', 'change')
        self.head = self.git('rev-parse', 'HEAD')
        output, _ = self.check(1, base=base, during_checks=lambda: self.stage_then_restore(PUBLISHER))
        self.assertIn('staged tree changed during checks', output)

    def test_bad_base_does_not_fall_back_to_running_probes(self):
        output, _ = self.check(4, base='--unknown-base')
        self.assertIn('RESULT REFUSE-GIT exit=4', output)

    def test_unreadable_index_refuses_even_with_valid_base(self):
        Path('.git/index').write_bytes(b'not a Git index')
        self.check(4)

    def test_recreated_staged_removal_refuses_even_if_ignored(self):
        self.git('rm', '-q', str(PROBE_FILE))
        Path('.git/info/exclude').write_text(f'{PROBE_FILE}\n')
        PROBE_FILE.parent.mkdir(exist_ok=True)
        PROBE_FILE.write_text('original\n')
        output, _ = self.check(2)
        self.assertIn(str(PROBE_FILE), output)
