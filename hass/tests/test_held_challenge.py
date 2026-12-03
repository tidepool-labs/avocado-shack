"""R6b storage contract: a queued challenge is not sendable text or evidence of delivery."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

from hass import conversation
from hass import held_challenge as held


class HeldStorage(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        path = Path(home.name) / 'conversation.sqlite3'
        self.writer = sqlite3.connect(path)
        self.worker = sqlite3.connect(path)
        self.worker.row_factory = sqlite3.Row
        self.addCleanup(self.worker.close)
        self.addCleanup(self.writer.close)
        self.writer.executescript(conversation.SCHEMA)
        self.now = datetime.now(timezone.utc)
        self.card = held.Binding('1' * 32, 'c001', 'fixture chat', 'chg-111111111111', 'a' * 64)
        self.challenge = '2' * 32

    def queue(self):
        return held.enqueue(self.writer, self.card, self.challenge, self.now)

    def test_ordinary_flush_and_restart_never_see_the_challenge(self):
        row = self.queue()
        self.worker.execute("INSERT INTO outbox(chat,text,attachments,created_at) VALUES (?,?,'[]',?)",
                            (self.card.chat, 'ordinary fixture', self.now.isoformat()))
        self.worker.commit()
        recording = Mock()
        self.assertEqual(conversation.Outbox(self.worker, lambda: self.now).flush(recording), 1)
        recording.send.assert_called_once_with(self.card.chat, 'ordinary fixture', [])
        self.worker.commit()
        for db in (self.worker, self.writer):
            adapter = Mock()
            self.assertEqual(conversation.Outbox(db, lambda: self.now).flush(adapter), 0)
            adapter.send.assert_not_called()
        self.assertIsNone(held.delivered(self.worker, row, self.card))

    def test_claim_commits_once_and_only_matching_delivery_becomes_a_receipt(self):
        row = self.queue()
        self.assertRaises(sqlite3.IntegrityError, self.queue)  # same generation must never replace even a held row
        wrong = self.card._replace(chat='another fixture')
        self.assertFalse(held.claim(self.worker, row, wrong))
        self.assertFalse(held.record_delivery(self.writer, row, self.card, self.now))
        self.assertTrue(held.claim(self.worker, row, self.card))
        self.assertFalse(held.claim(self.writer, row, self.card))  # independent connection after an uncertain handoff
        self.assertIsNone(held.delivered(self.writer, row, self.card))
        self.assertFalse(held.record_delivery(self.writer, row, wrong, self.now))
        self.assertTrue(held.record_delivery(self.writer, row, self.card, self.now))
        self.assertFalse(held.record_delivery(self.worker, row, self.card, self.now))
        self.assertEqual(held.delivered(self.worker, row, self.card), self.now.isoformat())
        self.assertIsNone(held.delivered(self.worker, row, wrong))

    def test_revocation_is_terminal_even_after_a_claim_or_delivery(self):
        for index, state in enumerate(('held', 'claimed', 'delivered')):
            card = self.card._replace(generation=f'{index + 15:032x}')
            row = held.enqueue(self.writer, card, self.challenge, self.now)
            if state != 'held': self.assertTrue(held.claim(self.worker, row, card))
            if state == 'delivered': self.assertTrue(held.record_delivery(self.worker, row, card, self.now))
            self.assertTrue(held.invalidate(self.writer, row, card))
            self.assertTrue(held.invalidate(self.worker, row, card))
            self.assertFalse(held.claim(self.worker, row, card))
            self.assertFalse(held.record_delivery(self.worker, row, card, self.now))
            self.assertIsNone(held.delivered(self.worker, row, card))

    def test_receipt_ignores_worker_snapshot_after_committed_invalidation(self):
        self.writer.execute('PRAGMA journal_mode=WAL')
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                card = self.card._replace(generation=('3' if explicit else '4') * 32)
                row = held.enqueue(self.writer, card, self.challenge, self.now)
                self.assertTrue(held.claim(self.writer, row, card))
                self.assertTrue(held.record_delivery(self.writer, row, card, self.now))
                if explicit:
                    self.worker.execute('BEGIN')
                # UNION ALL leaves a SELECT unfinished even with only one stored row.
                cur = self.worker.execute('SELECT state FROM held_challenges WHERE id=? '
                                          'UNION ALL SELECT state FROM held_challenges WHERE id=?', (row, row))
                try:
                    self.assertEqual(cur.fetchone()[0], 'delivered')
                    self.assertEqual(self.worker.in_transaction, explicit)
                    self.assertTrue(held.invalidate(self.writer, row, card))
                    self.assertIsNone(held.delivered(self.worker, row, card))
                    self.assertEqual(self.worker.in_transaction, explicit)
                    self.assertEqual(cur.fetchone()[0], 'delivered')  # caller cursor untouched
                finally:
                    cur.close()
                    self.worker.rollback()

    def test_no_implicit_commit_of_callers_unrelated_work(self):
        self.writer.execute('BEGIN')
        with self.assertRaises(ValueError): self.queue()
        self.assertTrue(self.writer.in_transaction)
        self.writer.rollback()
        self.assertIsNotNone(self.queue())
