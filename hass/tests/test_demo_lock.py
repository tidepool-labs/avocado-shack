"""DEMO-LOCK-1 offline acceptance: the private-demo lock on the one production instance.

Real private writer, real release engine (LiveEditor) with the existing fake push/fetch edges, real host.json switch.
While the lock is on nothing may push, fetch or reset the release site checkout, and only the lock's own private drafts can be undone.
"""
import json
import os
import unittest
from unittest.mock import patch

from hass import host, publish_live, release_journal, sandbox, sandbox_editor, stock_site
from hass.tests import test_publish_live as pl
from hass.tests.test_editor import HOURS, NEW_HOURS, git
from hass.tests.test_host import HostCase

LIVE, ACT = {'approvals': 'live', 'live': ['site'], 'release': {'liveUrl': publish_live.FORMER_URL}}, 'a' * 32


def locked(mode, on=True):
    if on: mode['demoLock'] = {'id': 'demo-1128', 'tree': '0' * 40, 'activation': ACT}
    else: mode.pop('demoLock', None)
    mode['mode_gen'] = mode.get('mode_gen', 0) + 1


def load_tests(loader, _tests, _pattern):
    """Only this module's own tests: the release fixture class carries its whole suite, which test_publish_live already runs."""
    return unittest.TestSuite(cls(n) for cls in (LockedEditorTests, DemoLockSwitchTests) for n in loader.getTestCaseNames(cls) if n in vars(cls))


class LockedEditorTests(pl.ReleaseCase):
    def setUp(self):
        super().setUp()
        self.site_calls, inner = [], self.live.git_runner
        self.live.git_runner = lambda cwd, *a: (os.path.realpath(cwd) == os.path.realpath(self.site) and self.site_calls.append(a), inner(cwd, *a))[1]
        self.mode = {**LIVE, 'hostDir': str(self.hostdir)}
        ids = {('site', 'sandbox'): str(self.repo.wt), ('site', 'live'): 'fixture-remote-main'}
        self.ed = sandbox_editor.SiteEditor(self.repo.state, sandbox.Gate(lambda: self.mode, lambda: ids),
                                            lambda: self.live, registry=self.live.registry, clock=lambda: self.now)

    def hours(self, hours=NEW_HOURS): return self.ed.prepare([{'op': HOURS, 'args': {'hours': hours}}])['draft']
    def undo(self, cid): return self.ed.prepare([{'op': 'history.revert', 'args': {'changeId': cid}}])
    def say_yes(self, d): return self.ed.apply(d['change_id'], d['draft_hash'])['result']
    def tree(self): return git(self.repo.wt, 'rev-parse', 'HEAD^{tree}')

    def test_new_draft_goes_private_and_its_undo_restores_the_tree_with_no_site_call(self):
        before = self.tree()
        locked(self.mode)
        draft = self.hours()
        self.assertEqual((draft['environment']['env'], draft['environment']['lock']), ('sandbox', 'demo-1128/' + ACT))
        self.assertEqual(self.say_yes(draft), 'applied')
        self.assertNotEqual(self.tree(), before)
        self.ed.reconcile()
        undo = self.undo(draft['change_id'])
        self.assertEqual((undo['result'], self.say_yes(undo['draft'])), ('ok', 'applied'))
        self.assertEqual((self.tree(), self.push_calls, self.site_calls), (before, 0, []))
        self.assertEqual(git(self.site, 'rev-parse', 'HEAD'), self.site_before)

    def test_undo_of_a_change_made_before_the_lock_is_refused(self):
        live = self.hours()
        self.assertEqual((self.say_yes(live), self.push_calls), ('applied', 1))
        locked(self.mode, False)
        self.mode['approvals'], self.mode['live'] = 'private', []
        private = self.hours(["Monday–Saturday 8am–5pm", "Closed Sunday"])
        self.assertEqual(self.say_yes(private), 'applied')
        self.mode.update(LIVE)
        locked(self.mode)
        calls = len(self.site_calls)
        for cid in (live['change_id'], private['change_id']):
            self.assertNotEqual(self.undo(cid)['result'], 'ok', cid)
        self.assertEqual((self.push_calls, len(self.site_calls)), (1, calls))

    def test_no_live_draft_is_published_across_the_switch_and_the_live_site_wording_is_dropped(self):
        waiting = self.hours()
        self.assertEqual(waiting['environment']['env'], 'live')
        locked(self.mode)
        settings = {'liveSite': 'theavocadoman.com'}
        self.ed.sync_settings(settings)
        self.assertNotIn('liveSite', settings)
        self.assertEqual(self.say_yes(waiting), 'env-changed')  # a pre-lock live draft said yes to under the lock
        demo = self.hours()
        locked(self.mode, False)
        self.assertEqual(self.say_yes(demo), 'env-changed')  # a lock draft said yes to after the lock is off
        self.assertEqual((self.push_calls, self.site_calls), (0, []))
        self.ed.sync_settings(settings)
        self.assertEqual(settings['liveSite'], 'theavocadoman.com')
        self.mode['release'] = {'liveUrl': publish_live.URL}  # the one switch to the new address
        self.ed.sync_settings(settings)
        self.assertEqual(settings['liveSite'], 'www.avoshack.com')
        del self.mode['release']  # nothing stands in for a missing address
        self.ed.sync_settings(settings)
        self.assertNotIn('liveSite', settings)

    def test_reconcile_is_skipped_under_the_lock_and_resumes_after(self):
        draft = self.hours()
        self.live.fetch = lambda url, base: b'stale'  # the live check fails, so the release stays open
        self.assertEqual(self.say_yes(draft), 'applied')
        entry = self.live.books.journals()[-1]
        self.assertNotIn(entry['state'], release_journal.CLOSED)
        locked(self.mode)
        calls, self.now = len(self.site_calls), self.now + pl.timedelta(hours=1)
        self.ed.reconcile()
        self.assertEqual((len(self.site_calls), self.live.books.journals()[-1]), (calls, entry))
        self.assertRaises(sandbox.ModeError, self.ed.live)
        locked(self.mode, False)
        self.ed.reconcile()
        self.assertNotEqual(self.live.books.journals()[-1], entry)  # negative control: the same reconcile acts when unlocked

    def test_release_steps_admitted_before_the_lock_find_the_interlock_closed(self):
        """A caller that read host.json before `on` (worker cycle, operator command) still reaches LiveEditor; every release
        step (apply, reconcile, every publish_live CLI command via operate) takes publish.lock and is refused while marked."""
        draft = self.hours()
        marker = self.hostdir / release_journal.DEMO_MARKER
        marker.write_text(ACT)
        self.assertNotIn(self.say_yes(draft), ('applied', 'already-applied'))
        self.live.reconcile()
        self.assertEqual(self.live.operate('status'), {'result': 'busy'})
        self.assertEqual((self.push_calls, self.site_calls), (0, []))
        marker.unlink()  # negative control: the same apply publishes once the interlock opens
        self.assertEqual((self.say_yes(draft), self.push_calls), ('applied', 1))

    def test_scheduled_stock_hook_never_builds_the_release_engine_while_locked(self):
        clover = {'environment': 'sandbox', 'merchantId': 'FAKEMERCHANT1', 'tokenFile': '/not-read', 'siteStock': 'draft'}
        cfg = {**self.mode, 'state': str(self.repo.state), 'release': self.cfg, 'clover': clover}
        marker = self.hostdir / release_journal.DEMO_MARKER

        def hook():
            with patch.object(host, 'load_host', return_value=cfg), patch.object(publish_live, 'LiveEditor') as live, \
                 patch.object(stock_site, 'StockSite') as queue:
                self.assertEqual(stock_site.main(['run', '--host', str(self.hostdir / 'host.json')]), 0)
            return live.call_count, queue.call_count
        locked(cfg)
        self.assertEqual(hook(), (0, 0))
        locked(cfg, False)
        marker.write_text(ACT)  # half switched (marker without host.json lock) is refused the same way
        self.assertEqual(hook(), (0, 0))
        marker.unlink()
        self.assertEqual(hook(), (1, 1))  # negative control: unlocked, the same hook builds the engine and runs the queue


class DemoLockSwitchTests(HostCase):
    def setUp(self):
        super().setUp()
        self.path = self.host_json(approvals='private')
        self.marker = self.hostdir / release_journal.DEMO_MARKER

    def raw(self): return json.loads(self.path.read_text())
    def site_editor(self): return host.make_worker(host.load_host(self.path), self.store, build=lambda: self.interp, clock=self.clock).conv.editor

    def switch(self, on, lock_id='demo-1128'):
        try: return host.set_demo_lock(self.path, on, lock_id)
        except host.Refuse as exc: return exc.out

    def apply_hours(self, cid=None):
        ed = self.site_editor()
        d = ed.prepare([{'op': 'history.revert', 'args': {'changeId': cid}}] if cid else [{'op': 'store.set_hours', 'args': {'hours': NEW_HOURS}}])['draft']
        self.assertEqual(ed.apply(d['change_id'], d['draft_hash'])['result'], 'applied')
        return d

    def test_on_records_the_writer_tree_and_off_waits_until_it_is_back(self):
        tree, gen = git(self.repo.wt, 'rev-parse', 'HEAD^{tree}'), self.raw().get('mode_gen', 0)
        self.assertEqual(self.switch(True)['result'], 'ok')
        lock = self.raw()['demoLock']
        self.assertEqual((lock['id'], lock['tree'], self.raw()['mode_gen'], self.path.stat().st_mode & 0o777), ('demo-1128', tree, gen + 1, 0o600))
        self.assertEqual(self.marker.read_text().strip(), lock['activation'])
        with release_journal.Books(self.hostdir).lock() as held: self.assertFalse(held)
        self.assertEqual(self.switch(True), {'result': 'refused', 'reason': 'already-on'})
        demo = self.apply_hours()
        self.assertEqual(demo['environment']['lock'], 'demo-1128/' + lock['activation'])
        self.assertEqual(self.switch(False), {'result': 'refused', 'reason': 'demo-change-present'})
        self.apply_hours(demo['change_id'])
        self.assertEqual(self.switch(False)['result'], 'ok')
        self.assertFalse('demoLock' in self.raw() or self.marker.exists())
        with release_journal.Books(self.hostdir).lock() as held: self.assertTrue(held)
        self.assertEqual(self.switch(False), {'result': 'refused', 'reason': 'already-off'})

    def test_switch_waits_for_a_release_step_in_flight_and_a_reused_label_is_a_new_activation(self):
        original = self.path.read_bytes()
        with release_journal.publish_lock(self.hostdir) as held:  # what LiveEditor.apply/reconcile/operate hold
            self.assertEqual((held, self.switch(True)), (True, {'result': 'busy'}))
        self.assertEqual((self.path.read_bytes(), self.marker.exists()), (original, False))
        self.assertEqual(self.switch(True)['result'], 'ok')  # negative control: free interlock, same call succeeds
        first = self.raw()['demoLock']['activation']
        cid = self.site_editor().prepare([{'op': 'store.set_hours', 'args': {'hours': NEW_HOURS}}])['draft']['change_id']
        self.assertIsNone(self.site_editor().check_environment(cid, recorded=True))  # same activation: admitted
        with release_journal.publish_lock(self.hostdir) as held:
            self.assertEqual(self.switch(False), {'result': 'busy'})
        self.assertEqual((self.switch(False)['result'], self.switch(True)['result']), ('ok', 'ok'))  # same label reused
        self.assertNotEqual(self.raw()['demoLock']['activation'], first)
        self.assertEqual(self.site_editor().check_environment(cid, recorded=True), {'result': 'env-gone'})

    def test_an_on_interrupted_after_the_host_json_replace_keeps_the_interlock_closed(self):
        real = os.replace
        def replaced_then_interrupted(*a): real(*a); raise KeyboardInterrupt
        with patch.object(host.os, 'replace', side_effect=replaced_then_interrupted), self.assertRaises(KeyboardInterrupt): self.switch(True)
        self.assertEqual(self.marker.read_text().strip(), self.raw()['demoLock']['activation'])
        with release_journal.Books(self.hostdir).lock() as held: self.assertFalse(held)
        self.assertEqual(self.switch(False)['result'], 'ok')  # `off` finishes the interrupted switch
        with release_journal.Books(self.hostdir).lock() as held: self.assertTrue(held)
        original = self.path.read_bytes()  # control: a replace that fails before the rename leaves everything as it was
        with patch.object(host.os, 'replace', side_effect=OSError('disk')), self.assertRaises(OSError): self.switch(True)
        self.assertEqual((self.path.read_bytes(), self.marker.exists()), (original, False))

    @unittest.skipIf(os.geteuid() == 0, 'root ignores directory permissions')
    def test_on_refuses_unreadable_or_unsettled_state_changing_nothing(self):
        original, journal, releases = self.path.read_bytes(), self.repo.state / 'journal', self.hostdir / 'releases'
        journal.mkdir(exist_ok=True)
        (journal / 'chg-20261128-000000-aaaaaa.json').write_text('{}')
        self.assertEqual(self.switch(True)['reason'], 'private-change-unsettled')
        journal.chmod(0)
        self.addCleanup(lambda: journal.is_dir() and journal.chmod(0o700))
        self.assertEqual(self.switch(True)['reason'], 'private-journal')  # a listing error is not "empty"
        journal.chmod(0o700)
        (journal / 'chg-20261128-000000-aaaaaa.json').unlink()
        (journal / 'link').symlink_to(self.hostdir)
        self.assertEqual(self.switch(True)['reason'], 'private-journal')
        (journal / 'link').unlink()
        releases.symlink_to(self.repo.state)
        self.assertEqual(self.switch(True)['reason'], 'release-books')
        releases.unlink()
        releases.mkdir(mode=0o700)
        with patch.object(release_journal.Books, 'journals', return_value=[{'state': 'pushing'}]):
            self.assertEqual(self.switch(True)['reason'], 'release-unsettled')
        real = host.load_host
        with patch.object(host, 'load_host', side_effect=lambda p, *a, **k: {**real(p, *a, **k), 'clover': {'writeMode': 'live'}}):
            self.assertEqual(self.switch(True)['reason'], 'clover-writes')
        self.assertEqual(self.switch(True, 'Bad ID')['reason'], 'lock-id')
        self.marker.write_text('')
        self.assertEqual(self.switch(True)['reason'], 'demo-marker')
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.switch(False)['result'], 'ok')  # `off` finishes a half-done switch: marker removed
        (self.repo.wt / 'stray.txt').write_text('x')
        self.assertEqual(self.switch(True)['reason'], 'writer-tree')
        (self.repo.wt / 'stray.txt').unlink()
        self.assertEqual(self.switch(True)['result'], 'ok')  # all confirmed absent or empty: on succeeds

    def test_cli_and_config_validation(self):
        argv = ['demo-lock', 'on', '--id', 'demo-1128', '--host', str(self.path)]
        with patch('builtins.print') as out:
            self.assertEqual(host.main(argv), 0)
            self.assertEqual(json.loads(out.call_args[0][0])['demoLock'], 'on')
            self.assertEqual(host.main(argv), 2)
        self.assertEqual(host.load_host(self.path)['demoLock']['id'], 'demo-1128')
        good = {'id': 'demo', 'tree': '0' * 40, 'activation': ACT}
        for bad in ('demo', {'id': 'demo'}, {**good, 'id': 'Demo'}, {**good, 'tree': 'x' * 40}, {**good, 'activation': 'A' * 32}):
            with self.subTest(bad=bad), self.assertRaises(host.HostConfigError):
                self.write(self.path, json.dumps({**self.raw(), 'demoLock': bad}).encode())
                host.load_host(self.path)
        self.assertIsNone(sandbox.policy(LIVE)['lock'])  # absent demoLock = off
