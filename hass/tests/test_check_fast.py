"""The fast check may not certify working bytes in place of a staged change."""

import contextlib
import io
import subprocess
import sys
import unittest
from unittest.mock import patch

from scripts import check_fast


class StagedSnapshot(unittest.TestCase):
    BASE = 'e10b964bc1d91943e16d67a33c75dc3d1a6c6567'
    PUBLISHER_TEST = b'hass/tests/test_publish_live.py\0'

    def check(self, *, staged=b'', working=b'', removed=b'', present=(), fail=False):
        def git(*args):
            if args[0] in {'rev-parse', 'merge-base'}:
                return self.BASE.encode() + b'\n'
            if args[0] == 'ls-files' or self.BASE in args:
                return b''
            if args[0] == 'diff':
                if '--cached' in args:
                    return removed if '--diff-filter=D' in args else staged
                if fail:
                    raise subprocess.CalledProcessError(128, args)
                return working
            raise AssertionError(args)

        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, 'argv', ['check-fast', self.BASE]),
            patch.object(check_fast, 'git', side_effect=git),
            patch.object(check_fast.os.path, 'lexists', side_effect=present.__contains__),
            patch.object(check_fast, 'run_named', return_value=True) as run,
            patch.object(check_fast.attended_invariants, 'main') as invariants,
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
        ):
            try:
                check_fast.main()
            except SystemExit as exc:
                self.assertEqual(exc.code, 1)
                run.assert_not_called()
                invariants.assert_not_called()
                return err.getvalue()
            invariants.assert_called_once_with()
            return out.getvalue()

    def test_staged_failure_hidden_by_restoring_working_copy_refuses(self):
        # A diff from fork to working tree is empty when that file was restored.
        result = self.check(staged=self.PUBLISHER_TEST, working=self.PUBLISHER_TEST)
        self.assertIn('Staged and working-tree bytes differ', result)
        self.assertIn('hass/tests/test_publish_live.py', result)

    def test_matching_staged_bytes_and_unrelated_working_edits_are_allowed(self):
        for working in (b'', b'hass/content/unrelated.py\0notes.txt\0'):
            with self.subTest(working=working):
                self.assertIn('== focused hass/tests ==', self.check(staged=self.PUBLISHER_TEST, working=working))

    def test_recreated_staged_removal_refuses_even_if_ignored(self):
        result = self.check(staged=self.PUBLISHER_TEST, removed=self.PUBLISHER_TEST,
                            present=('hass/tests/test_publish_live.py',))
        self.assertIn('Staged and working-tree bytes differ', result)

    def test_unreadable_index_comparison_does_not_fall_back_to_working_tree(self):
        result = self.check(staged=self.PUBLISHER_TEST, fail=True)
        self.assertIn('Cannot determine changed paths', result)
