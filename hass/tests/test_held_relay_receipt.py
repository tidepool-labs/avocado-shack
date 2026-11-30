"""Held and ordinary receipts must never share an outbox identity, including across upgrade."""
import hashlib
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from hass import relay


class HeldReceipt(unittest.TestCase):
    gen = 'b' * 32
    pixels = relay.PNG_SIG + b'fixture'
    digest = hashlib.sha256(pixels).hexdigest()
    when = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store = self.open_store()

    def open_store(self):
        store = relay.RelayStore(Path(self.directory))
        self.addCleanup(store.db.close)
        return store

    def seed_handed(self, generation):
        # Fixture for a FUTURE guarded handoff, not a production enqueue. Already handed;
        # no ordinary delivery path or live adapter is invoked by these storage tests.
        db = self.store.db
        rid = db.execute("INSERT INTO relay(chat,text,pictures,created_at,acked_at) VALUES ('','',0,1,1)").lastrowid
        db.execute('INSERT INTO held_card_receipt(held_generation,relay_id,png_sha256,png,released_at) VALUES (?,?,?,?,?)',
                   (generation, rid, self.digest, self.pixels, 2))
        return rid

    def test_upgrade_preserves_old_receipts_and_separates_both_namespaces(self):
        store = self.store
        legacy = store.add('fixture', '', 0, 1, [self.pixels], card=(1, self.digest))
        store.pull(1, 2, card_receipts=True)
        good = {'outcome':'sent', 'provider_guid':'fixture-old', 'png_sha256':self.digest}
        store.acknowledge_receipt(legacy, good, self.when)
        old = store.receipt_for(1)
        self.assertEqual(old['state'], 'confirmed')
        self.assertIsNone(store.held_receipt(self.gen))
        store.prepare_held_receipts()
        store.prepare_held_receipts()  # restart/second preparer does not replace rows
        self.assertEqual(store.receipt_for(1), old)
        rid = self.seed_handed(self.gen)
        self.assertIsNone(store.db.execute('SELECT outbox_id FROM card_receipt WHERE relay_id=?', (rid,)).fetchone())
        self.assertEqual(store.held_receipt(self.gen)['state'], 'pending')
        store.acknowledge_receipt(rid, dict(good, provider_guid='fixture-held'), self.when)
        restarted = self.open_store()
        self.assertEqual(restarted.held_receipt(self.gen)['provider_guid'], 'fixture-held')
        self.assertIsNone(restarted.held_receipt('c' * 32))
        self.assertEqual(restarted.receipt_for(1), old)
        self.assertEqual(restarted.receipt_for(rid)['state'], 'pending')
        restarted.acknowledge_receipt(rid, dict(good, provider_guid='duplicate'), self.when)
        self.assertEqual(restarted.held_receipt(self.gen), store.held_receipt(self.gen))
        self.assertEqual(restarted.held_receipt(self.gen)['provider_guid'], 'fixture-held')

    def test_weak_ack_is_not_usable_delivery_proof(self):
        store = self.store
        store.prepare_held_receipts()
        for letter, ack in [('a', {'outcome':'missing-file'}), ('b', {'outcome':'sent','png_sha256':'0' * 64,'provider_guid':'fixture'}),
                            ('c', {'outcome':'sent','png_sha256':self.digest,'provider_guid':None})]:
            rid = self.seed_handed(letter * 32)
            store.acknowledge_receipt(rid, ack, self.when)
            self.assertNotEqual(store.held_receipt(letter * 32)['state'], 'confirmed')

    def test_duplicate_or_ambiguous_identity_refused(self):
        self.store.prepare_held_receipts()
        self.seed_handed(self.gen)
        for gen, rid in ((self.gen, 50), ('c' * 32, 1), (None, 50)):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.db.execute('INSERT INTO held_card_receipt(held_generation,relay_id,png_sha256) VALUES (?,?,?)',
                                      (gen, rid, self.digest))

    def test_ordinary_pull_picture_and_plain_ack_cannot_consume_a_held_row(self):
        store = self.store
        store.prepare_held_receipts()
        rid = self.seed_handed(self.gen)
        self.assertEqual(store.pull(5, 100, card_receipts=True), [])
        self.assertIsNone(store.picture(rid, 0))
        self.assertEqual(store.ack([rid], 200), 0)
        self.assertEqual(store.held_receipt(self.gen)['state'], 'pending')

    def test_provider_ack_before_picture_release_is_ignored(self):
        store = self.store
        store.prepare_held_receipts()
        rid = self.seed_handed(self.gen)
        store.db.execute('UPDATE held_card_receipt SET released_at=NULL WHERE relay_id=?', (rid,))
        store.acknowledge_receipt(rid, {'outcome':'sent', 'provider_guid':'early', 'png_sha256':self.digest}, self.when)
        self.assertEqual(store.held_receipt(self.gen)['state'], 'pending')
        self.assertEqual(store.db.execute('SELECT png FROM held_card_receipt WHERE relay_id=?', (rid,)).fetchone(), (self.pixels,))

    def test_aborted_upgrade_leaves_original_schema_and_rows(self):
        store = self.store
        store.add('fixture', '', 0, 1, [self.pixels], card=(1, self.digest))
        original = list(store.db.iterdump())
        store.db.set_authorizer(lambda op, a, b, db, src: sqlite3.SQLITE_DENY
                                if op == sqlite3.SQLITE_CREATE_TABLE and a == 'held_card_receipt' else sqlite3.SQLITE_OK)
        try:
            with self.assertRaises(sqlite3.DatabaseError): store.prepare_held_receipts()
        finally: store.db.set_authorizer(None)
        self.assertEqual(list(store.db.iterdump()), original)

    def test_prepared_store_passes_the_installers_real_primary_key_check(self):
        import subprocess
        import sys
        repo = Path(__file__).resolve().parents[2]
        self.store.prepare_held_receipts()
        check = subprocess.run([sys.executable, '-B', str(repo / 'scripts/hass/install_keys_preflight.py'),
                                '--store', 'relay', str(Path(self.directory) / 'relay.sqlite3')],
                               capture_output=True, text=True, timeout=15)
        self.assertEqual((check.returncode, check.stdout.strip()), (0, 'store=relay mismatches=0'))

    def test_preparation_is_offline_and_observation_never_installs(self):
        store = self.store
        shape = lambda: store.db.execute("SELECT sql FROM sqlite_master WHERE name='card_receipt'").fetchone()
        old = shape()
        self.assertIsNone(store.held_receipt(self.gen))
        self.assertEqual(shape(), old)
        store.prepare_held_receipts()
        self.assertEqual(store.status(), {'total':0,'waiting':0})
        self.assertEqual(store.pull(5, 300, card_receipts=True), [])
