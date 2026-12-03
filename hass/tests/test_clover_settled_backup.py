"""Backup contracts for runtime-created offline rehearsal and website-stock state."""

import hashlib
import json
from pathlib import Path
import time
from types import SimpleNamespace
from unittest import mock

from hass import statebackup, stock_site
from hass.clover.journal import Journal
from hass.tests import test_stock_site
from hass.tests.test_statebackup import BackupTestCase


class SettledBackup(BackupTestCase):
    def queue(self):
        queue = stock_site.StockSite(self.repo.state, None, None)
        with queue.locked() as held:
            self.assertTrue(held)
            queue.data = queue.load()
            queue.data['counts'] = {'fixture': {'count': '2', 'till': 'fixture'}}
            queue.save()
            queue.totals()
        return queue

    def journal(self, root):
        journal = Journal(root, SimpleNamespace(environment='sandbox', merchant_id='fixture'))
        journal.path = journal.path.with_name('rehearsal.sqlite3')
        return journal

    def test_rehearsal_receipt_round_trip_and_pending_refusal(self):
        journal = self.journal(self.repo.state)
        with journal.locked() as db:
            db.execute("INSERT INTO changes VALUES('fixture','{}','owner','chat',?,'draft',NULL,NULL)", (time.time()+600,))
        self.assertEqual(statebackup.create(self.repo.state, self.bk)['result'], 'unsettled')
        with journal.locked() as db:
            journal.settle(db, 'fixture', 'dry-run', [{'method': 'POST', 'path': '/items'}])
        backup = self.backup()
        self.assertNotIn('clover/rehearsal.lock', self.files(backup))
        dest = self.tmp / 'restored'
        self.assertEqual(statebackup.restore(backup, dest, self.drill_wt)['result'], 'ok')
        with self.journal(dest).reading() as db:
            self.assertEqual(json.loads(db.execute('SELECT result FROM changes').fetchone()[0])[0]['path'], '/items')
        for mark in ('STOP', 'FENCE'):
            self.assertEqual((dest / 'clover/gate' / mark).read_bytes(), b'')

    def test_settled_stock_round_trip_and_refuse_replay_on_restore(self):
        queue = self.queue()
        backup = self.backup()
        dest = self.tmp / 'settled'
        self.assertEqual(statebackup.restore(backup, dest, self.drill_wt)['result'], 'ok')
        self.assertEqual(stock_site.StockSite(dest, None, None).load(), queue.data)
        self.assertFalse((backup / 'clover/site-stock.lock').exists())
        self.assertEqual((backup / 'clover/reports/site-stock-totals.json').read_bytes(),
                         (dest / 'clover/reports/site-stock-totals.json').read_bytes())
        queue.data['inflight'] = dict(change_id='fixture', products={})
        queue.save()
        self.assertEqual(statebackup.create(self.repo.state, self.bk)['result'], 'unsettled')
        # Even a correctly hashed archive must not resurrect an inflight operation.
        rel = 'clover/site-stock.json'
        (backup / rel).write_bytes(queue.path.read_bytes())
        manifest = backup / statebackup.MANIFEST
        doc = json.loads(manifest.read_bytes())
        doc['files'][rel] = hashlib.sha256((backup / rel).read_bytes()).hexdigest()
        manifest.write_text(json.dumps(doc))
        refused = self.tmp / 'not-restored'
        self.assertEqual(statebackup.restore(backup, refused, self.drill_wt)['result'], 'corrupt')
        self.assertFalse(refused.exists())

    def test_busy_site_writer_does_not_copy_or_remove_queue(self):
        queue = self.queue()
        before = queue.path.read_bytes()
        with queue.locked(), mock.patch.object(statebackup, 'LOCK_WAIT', 0):
            self.assertEqual(statebackup.create(self.repo.state, self.bk)['result'], 'busy')
        self.assertEqual(queue.path.read_bytes(), before)
        self.assertEqual(list(self.bk.iterdir()), [])

    def test_expired_unanswered_offer_becomes_terminal_only_in_backup(self):
        from hass.clover import drafts, dryrun
        from hass.clover.config import CloverConfig
        cfg = CloverConfig('sandbox', 'fixture', '/not-read')
        t = time.time() - 601
        owner = dict(sender='owner', chat='private')
        engine = dryrun.DryRunEngine(self.repo.state, cfg, None, mike=('owner', 'private'), clock=lambda: t)
        engine.journal = self.journal(self.repo.state)
        draft = drafts.build_create_item('Fixture', 100, None, [], cfg)
        code, _ = engine.offer(draft, **owner)
        backup = self.backup()
        with engine.journal.reading() as db:
            self.assertEqual(db.execute('SELECT status FROM changes').fetchone()[0], 'draft')
        dest = self.tmp / 'recovered-expired'
        self.assertEqual(statebackup.restore(backup, dest, self.drill_wt)['result'], 'ok')
        engine.journal = self.journal(dest)
        with engine.journal.reading() as db:
            self.assertEqual(db.execute('SELECT code,status FROM changes').fetchone()[:], (code, 'expired'))
        # Clock still reads the original offer time; the archived code must not work even then.
        with self.assertRaises(drafts.DraftRefused): engine.handle('yes '+code, sender='owner', chat='private')
        with self.journal(self.repo.state).locked() as db:
            db.execute("UPDATE changes SET status='uncertain'")
        another = self.tmp / 'another-backup'; another.mkdir(mode=0o700)
        self.assertEqual(statebackup.create(self.repo.state, another)['result'], 'unsettled')

    def test_malformed_finished_set_rejected_on_create_and_verify(self):
        queue = self.queue()
        words = {'product': {'target': 'yes', 'base': 'no', 'till': 'fixture'}}
        stamp = '2026-11-01T13:00:00+00:00'
        code = 'stk-' + stock_site.digest([words, stamp])[:12]
        st = dict(words=words, state='done', hash=stock_site.digest(words), approved_by=None, approved_at=None,
                  at=stamp, summary='Fixture stock')
        queue.data['sets'][code] = st
        queue.save()
        backup = self.backup()
        self.assertEqual(statebackup.verify(backup)['result'], 'ok')
        st.pop('at'); queue.save()
        self.assertEqual(statebackup.create(self.repo.state, self.bk)['result'], 'unsettled')
        rel = 'clover/site-stock.json'
        (backup / rel).write_bytes(queue.path.read_bytes())
        m = backup / statebackup.MANIFEST; doc = json.loads(m.read_bytes())
        doc['files'][rel] = hashlib.sha256(queue.path.read_bytes()).hexdigest(); m.write_text(json.dumps(doc))
        dest = self.tmp / 'malformed'
        self.assertEqual(statebackup.restore(backup, dest, self.drill_wt)['result'], 'corrupt')
        self.assertFalse(dest.exists())


class RuntimeStock(BackupTestCase):
    # Exercise the actual producer including the extra dated gap/reconciliation reports.
    def test_backup_stock_after_settled_run_refuses_next_pending_set(self):
        fixture = test_stock_site.StockCase()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.baseline()
        made = statebackup.create(fixture.repo.state, self.bk)
        self.assertEqual(made['result'], 'ok', made)
        self.assertEqual(statebackup.verify(made['backup'])['result'], 'ok')
        self.assertTrue(list((Path(made['backup']) / 'clover/reports').glob('stock-reconcile-*-gaps.md')))
        from dataclasses import replace
        fixture.cfg = replace(fixture.cfg, site_stock='draft')
        fixture.pull(**{fixture.ids[0]: 0})
        self.assertEqual(fixture.runq(), 'held')
        before = fixture.path.read_bytes()
        self.assertEqual(statebackup.create(fixture.repo.state, self.bk)['result'], 'unsettled')
        self.assertEqual(fixture.path.read_bytes(), before)
