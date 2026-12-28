"""G's Gorilla label/price conversation, real draft/apply + private real-site card capture."""
import hashlib
import json
import shutil
from datetime import timedelta

import unittest
from pathlib import Path
from unittest import mock

from hass import conversation, live_policy, media, photo_polish, preview, product_claims
from hass import statebackup, voice
from hass.content_model import REPO_ROOT
from hass.interpret_check import PRICE_REPLY
from hass.ops import photos, Refused
from hass.skills import testkit
from hass.tests import test_item_add_dispatch as base
from hass.tests.test_intake_simple import DETAILS
from hass.tests.test_label_reader import reader, recorded


GLUE_CAPTION = 'Just bought 50 of these for $1. I will sell at $2'
LIVE_GLUE_CAPTION = 'Bought 100 of these for $1 each. Ill sell them for $2 each'
SOURCE_EDIT = 'Nice. Just change one thing “ask us about the source in the store”. You should get that info here. This is from “miners”'


def item_card_caption(chat, code):
    row, = [row for row in chat.drafts() if row['code'] == code]
    deadline = voice.natural_iso(row['expires_at'])
    return f'Reply yes {code} to post it. This preview is good until {deadline} Pacific time.'


class PublishGate(unittest.TestCase):
    class ReachedLiveExecutor(AssertionError):
        """The live executor boundary: a yes reached it, so the draft would have been applied."""

    def live_preview_chat(self, mac='sent', transport=True, settings=None):
        """Live-bound chat whose flush goes through the real relay store and sender.

        `chat.mac` is the fixture Mac after each flush: 'sent' confirms each queued card with its
        exact PNG digest, 'failed' reports a failed send, None leaves the card pending. A queued
        card (enqueue only) is never a delivery; only RelayStore.receipt_for() can confirm one.
        """
        from types import SimpleNamespace
        from hass import relay, sandbox, sandbox_editor
        chat = self.chat(settings={'approvalNeedsCode': True, **(settings or {})})
        cfg = {'approvals': 'private', 'live': ['site'], 'release': {'liveUrl': 'https://www.avoshack.com'}}
        ids = {('site', 'live'): 'fixture-release', ('site', 'sandbox'): 'fixture-writer'}
        chat.factory = mock.Mock(side_effect=self.ReachedLiveExecutor('a yes reached the live executor'))
        chat.conv.editor = sandbox_editor.SiteEditor(chat.kit.repo.state,
            sandbox.Gate(lambda: cfg, lambda: ids), chat.factory, clock=lambda: chat.now)
        host = chat.conv.sdir / 'preview-relay-fixture'
        host.mkdir(mode=0o700)
        shots = chat.conv.sdir / 'screenshots'
        shots.mkdir(mode=0o700, exist_ok=True)
        store = relay.RelayStore(host)
        self.addCleanup(store.db.close)
        sender = relay.RelaySender(store, testkit.CHAT, lambda: int(chat.now.timestamp()), shots)
        chat.store, chat.mac, chat.cards = store, mac, []

        chat.card_error = False  # P1F: the tracked card transport refuses the card

        def send_card(oid, to, text, path, digest):
            if chat.card_error:
                raise OSError('fixture relay refused the card')
            rid = sender.send_card(oid, to, text, path, digest)  # enqueue only
            chat.cards.append(dict(outbox_id=oid, relay_id=rid, digest=digest))
            chat.out.send(to, text, [path])  # what the phone would show once delivered
            return rid

        def mac_step():
            if chat.mac is None:
                return  # the Mac has not pulled anything yet: every queued card stays pending
            rows = store.pull(10, chat.now.timestamp(), card_receipts=True)
            for row in rows:
                if not row.get('card'):
                    continue
                (shot,) = row['shots']
                sha, data = store.picture(row['id'], shot['idx'])
                self.assertEqual(sha, hashlib.sha256(data).hexdigest())
                receipt = {'outcome': chat.mac, 'png_sha256': sha}
                if chat.mac == 'sent':
                    receipt['provider_guid'] = 'fixture-guid-%d' % row['id']
                store.acknowledge_receipt(row['id'], receipt, chat.now)

        adapter = SimpleNamespace(send=chat.out.send, send_card=send_card, receipt_for=sender.receipt_for)
        if not transport:  # P1F: a sender with no tracked card transport at all
            adapter = SimpleNamespace(send=chat.out.send, receipt_for=sender.receipt_for)
        flush = chat.conv.flush

        def relay_flush(_):
            sent = flush(adapter)
            mac_step()
            return sent
        chat.conv.flush = relay_flush
        return chat

    def fixture_item_view(self, chat):
        from PIL import Image
        shot = chat.conv.sdir / 'screenshots' / 'fixture-item.png'
        Image.new('RGB', (390, 400), (240, 230, 210)).save(shot)
        chat.conv.previewer.capture = mock.Mock(return_value={'ok': True, 'png': str(shot), 'checks': {'itemPage': True}})
        return shot

    def assert_not_applied(self, chat):
        chat.factory.assert_not_called()
        self.assertEqual(chat.commits(), 0)
        self.assertEqual(chat.conv.db.execute('SELECT COUNT(*) FROM approvals').fetchone()[0], 0)

    def test_live_preview_one_phone_page_for_each_version(self):
        # Confirmed delivery: the private item deep link as one 390 px phone PNG plus one approval line.
        chat = self.live_preview_chat()
        self.real_previewer(chat)
        with mock.patch.object(chat.conv.previewer, 'capture', wraps=chat.conv.previewer.capture) as capture:
            self.assert_live_preview_versions(chat, capture)

    def assert_live_preview_versions(self, chat, capture):
        from PIL import Image
        old_bytes, old_hash, code = None, None, None
        for words, photo in ((LIVE_GLUE_CAPTION, base.JAR), ('add: Useful for furniture.', None)):
            with self.subTest(words=words):
                start, cards = len(chat.out.sent), len(chat.cards)
                result, said = chat.say(words, photo)
                self.assertEqual(result, 'proposed', said)
                current = chat.live()['draft_code']
                if code is not None: self.assertEqual(current, code)
                code = current
                product, draft = self.product(chat)
                self.assertEqual(draft['environment']['env'], 'live')
                self.assertNotEqual(draft['draft_hash'], old_hash)
                self.assertEqual(said, [item_card_caption(chat, code)])
                (sent,) = chat.out.sent[start:]
                (path,) = sent['attachments']
                with Image.open(path) as png:
                    self.assertEqual((png.format, png.width), ('PNG', 390))
                new_bytes = Path(path).read_bytes()
                self.assertNotEqual(new_bytes, old_bytes)
                self.assertEqual(capture.call_args.args[1].get('itemPage'), True)
                (card,) = chat.cards[cards:]
                self.assertEqual(card['digest'], hashlib.sha256(new_bytes).hexdigest())
                self.assertEqual(chat.store.receipt_for(card['outbox_id'])['state'], 'confirmed')
                old_bytes, old_hash = new_bytes, draft['draft_hash']
        self.assert_not_applied(chat)

    def test_live_preview_rejects_missing_or_failed_view(self):
        # Failed render / missing picture: a fallback JPEG is context, never a checked item preview.
        for capture in ({'ok': False, 'png': None, 'error': 'fixture renderer failed'},
                        {'ok': True, 'png': None, 'checks': {'itemPage': True}}):
            with self.subTest(capture=capture):
                chat = self.live_preview_chat()
                chat.conv.previewer.capture = mock.Mock(return_value=capture)
                result, (said,) = chat.say(LIVE_GLUE_CAPTION, base.JAR)
                self.assertEqual(result, 'proposed')
                code = chat.live()['draft_code']
                self.assertNotIn('yes ' + code, said)
                self.assertEqual(chat.cards, [])
                outcome, _ = chat.say('yes ' + code)
                self.assertEqual(outcome, 'no-target')
                self.assert_not_applied(chat)

    def test_failed_item_png_without_a_frozen_photo_is_text_only(self):
        for failure in ('semantic check', 'missing PNG after capture'):
            with self.subTest(failure=failure):
                chat = self.live_preview_chat()
                shot = self.fixture_item_view(chat)
                capture = chat.conv.previewer.capture.return_value
                if failure == 'semantic check':
                    capture.update(ok=False, error='check failed: noPageErrors')
                else:
                    capture['png'] = str(shot.with_name('missing-item.png'))
                # The renderer returns a path, but it cannot be used. The
                # separate frozen photo is unavailable in both cases.
                with mock.patch.object(chat.conv, '_listing_picture', return_value=None):
                    result, (said,) = chat.say(LIVE_GLUE_CAPTION, base.JAR)
                self.assertEqual(result, 'proposed')
                (sent,) = chat.out.sent
                self.assertEqual(chat.cards, [])
                code = chat.live()['draft_code']
                self.assertEqual(chat.say('yes ' + code)[0], 'no-target')
                self.assert_not_applied(chat)
                self.assertFalse(sent['attachments'])
                self.assertIn("This is a text preview only.", said)
                self.assertNotIn('The picture may not show', said)
                self.assertIn("Say '?' to try the website preview again. Nothing was published.", said)
                self.assertNotIn('yes ' + code, said)

    def test_simple_owner_can_use_the_advertised_retry_after_a_missing_item_card(self):
        from hass.tests.test_simple_brain import Brain, MILK, TWO
        for after_yes in (False, True):
            with self.subTest(after_yes=after_yes):
                chat = self.live_preview_chat()
                chat.conv.brain_mode = 'simple'
                chat.conv.simple_brain = Brain(MILK)
                self.assertEqual(chat.say('?')[0], 'help')
                self.fixture_item_view(chat)
                chat.conv.previewer.capture.return_value.update(ok=False, png=None, error='unavailable')
                with mock.patch.object(chat.conv, '_listing_picture', return_value=None):
                    result, (said,) = chat.say(TWO, base.JAR)
                self.assertEqual(result, 'proposed')
                self.assertIn("Say '?' to try the website preview again.", said)
                (draft,) = chat.drafts()
                if after_yes:
                    denied, (reason,) = chat.say('yes ' + draft['code'])
                    self.assertEqual(denied, 'no-target')
                    self.assertIn("Say '?' to get a fresh preview.", reason)
                self.assertEqual(chat.cards, [])
                self.assertEqual(chat.say('help')[0], 'help')
                self.fixture_item_view(chat)
                chat.mac = None
                retried, replies = chat.say('?')
                self.assertEqual(retried, 'proposed')
                self.assertEqual(replies, [item_card_caption(chat, draft['code'])])
                (card,) = chat.cards
                self.assertEqual(chat.store.receipt_for(card['outbox_id'])['state'], 'pending')
                self.assertEqual(chat.say('?')[0], 'help')
                self.assertEqual(chat.say('yes ' + draft['code'])[0], 'no-target')
                self.assert_not_applied(chat)
                chat.mac = 'sent'
                chat.conv.flush(chat.out)
                self.assertEqual(chat.store.receipt_for(card['outbox_id'])['state'], 'confirmed')
                self.assertEqual(chat.drafts(), [draft])
                self.assertEqual(chat.say('?')[0], 'help')
                self.assertEqual(len(chat.cards), 1)
                self.assertEqual(len(chat.conv.simple_brain.calls), 1)
                self.assert_not_applied(chat)

    def test_simple_missing_preview_retry_keeps_policy_and_deadline(self):
        from hass.tests.test_simple_brain import Brain, MILK, TWO
        chat = self.live_preview_chat()
        chat.conv.brain_mode = 'simple'
        chat.conv.simple_brain = Brain(MILK)
        self.fixture_item_view(chat)
        chat.conv.previewer.capture.return_value.update(ok=False, png=None, error='unavailable')
        self.assertEqual(chat.say(TWO, base.JAR)[0], 'proposed')
        (draft,) = chat.drafts()
        self.fixture_item_view(chat)
        chat.conv._live_reasons = lambda draft: ['protected sentences: contact']
        _, (refused,) = chat.say('?')
        self.assertIn("can't put this", refused)
        self.assertNotIn("yes " + draft['code'], refused)
        self.assertFalse(chat.cards)
        chat.now += timedelta(seconds=chat.conv.settings['approvalTtlSeconds'])
        self.assertEqual(chat.say('?')[0], 'help')
        self.assertEqual(chat.drafts(), [draft])
        self.assertFalse(chat.cards)
        self.assert_not_applied(chat)

    def test_live_listing_in_text_only_owner_chat_gets_the_summary_without_a_card(self):
        owner = 'text-owner@example.invalid'
        recipient = f'iMessage;-;{owner}'
        chat = self.live_preview_chat(settings={'gIsOwner': True, 'gSenders': [owner], 'gChat': recipient})
        self.fixture_item_view(chat)  # even a working renderer cannot deliver a card here
        chat.photos.files['text-owner-photo'] = base.JAR

        def receive(mid, text, photos=0):
            chat.now += timedelta(minutes=1)
            result = chat.conv.handle(conversation.Inbound(mid, recipient, owner, text, False, 'new',
                                                           chat.now.isoformat(), photos))
            chat.conv.flush(chat.out)
            return result

        self.assertEqual(receive('text-owner-photo', LIVE_GLUE_CAPTION, 1), 'proposed')
        (sent,) = chat.out.sent
        self.assertEqual(sent['chat'], recipient)
        self.assertFalse(sent['attachments'])
        code = chat.drafts()[0]['code']
        self.assertEqual(receive('text-owner-status', 'status'), 'status')
        self.assertEqual(receive('text-owner-yes', 'yes ' + code), 'no-target')
        _, status, refused = chat.out.sent
        for reply in (status, refused):
            self.assertEqual(reply['chat'], recipient)
            self.assertIn("This chat can't receive the website card.", reply['text'])
            self.assertNotIn('yes ' + code, reply['text'])
            self.assertFalse(reply['attachments'])
        self.assert_not_applied(chat)
        self.assertIn('This is a text preview only.', sent['text'])
        self.assertIn('$2', sent['text'])
        self.assertNotIn('yes ' + code, sent['text'])
        self.assertNotIn('retry', sent['text'])
        self.assertEqual(chat.cards, [])
        chat.conv.previewer.capture.assert_not_called()

    def test_live_preview_pending_or_failed_delivery_is_not_sent(self):
        # A queued card is not a delivery: pending and failed receipts never apply the draft.
        for mac in (None, 'failed'):
            with self.subTest(mac=mac):
                chat = self.live_preview_chat(mac=mac)
                shot = self.fixture_item_view(chat)
                result, said = chat.say(LIVE_GLUE_CAPTION, base.JAR)
                self.assertEqual(result, 'proposed', said)
                code = chat.live()['draft_code']
                self.assertEqual(said, [item_card_caption(chat, code)])
                (card,) = chat.cards
                self.assertEqual(card['digest'], hashlib.sha256(shot.read_bytes()).hexdigest())
                self.assertEqual(chat.store.receipt_for(card['outbox_id'])['state'], 'pending' if mac is None else 'failed')
                outcome, (refusal,) = chat.say('yes ' + code)
                self.assertEqual(outcome, 'no-target')
                self.assertNotIn(code, refusal)
                self.assert_not_applied(chat)

    def test_simple_listing_resend_requires_its_own_delivery_receipt(self):
        from hass.tests.test_simple_brain import Brain, MILK, TWO
        chat = self.live_preview_chat()
        chat.conv.brain_mode = 'simple'
        chat.conv.simple_brain = Brain(MILK)
        self.fixture_item_view(chat)
        self.assertEqual(chat.say(TWO, base.JAR)[0], 'proposed')
        draft, = chat.drafts()
        first, = chat.cards
        self.assertEqual(chat.store.receipt_for(first['outbox_id'])['state'], 'confirmed')
        chat.mac = None
        result, replies = chat.say('Show it again')
        self.assertEqual(result, 'proposed', replies)
        self.assertEqual(replies, [item_card_caption(chat, draft['code'])])
        self.assertEqual(chat.drafts(), [draft])
        _, repeat = chat.cards
        self.assertNotEqual(first['outbox_id'], repeat['outbox_id'])
        self.assertEqual(first['digest'], repeat['digest'])
        self.assertEqual(chat.store.receipt_for(repeat['outbox_id'])['state'], 'pending')
        self.assertEqual(chat.say('yes ' + draft['code'])[0], 'no-target')
        self.assert_not_applied(chat)
        chat.mac = 'sent'
        chat.conv.flush(chat.out)
        with self.assertRaises(self.ReachedLiveExecutor):
            chat.say('yes ' + draft['code'])

    def test_live_preview_confirmed_delivery_reaches_apply(self):
        # Pending first, then the Mac confirms the exact PNG: only now may the yes apply the draft.
        chat = self.live_preview_chat(mac=None)
        self.fixture_item_view(chat)
        chat.say(LIVE_GLUE_CAPTION, base.JAR)
        code = chat.live()['draft_code']
        self.assertEqual(chat.say('yes ' + code)[0], 'no-target')
        chat.mac = 'sent'
        chat.conv.flush(chat.out)
        (card,) = chat.cards
        self.assertEqual(chat.store.receipt_for(card['outbox_id'])['state'], 'confirmed')
        with self.assertRaises(self.ReachedLiveExecutor):
            chat.say('yes ' + code)

    def test_live_listing_reminder_waits_for_the_current_card_receipt(self):
        for case, mac, words in (('pending', None, 'ok'), ('render failed', 'sent', 'Looks good, yes please'),
                                 ('old draft', None, 'yes {code}?'), ('confirmed', 'sent', 'ok')):
            with self.subTest(case=case):
                chat = self.live_preview_chat(mac=mac)
                self.fixture_item_view(chat)
                if case == 'render failed':
                    chat.conv.previewer.capture.return_value = {'ok': False, 'png': None, 'error': 'capture failed'}
                self.assertEqual(chat.say(LIVE_GLUE_CAPTION, base.JAR)[0], 'proposed')
                (draft,) = chat.drafts()
                code = draft['code']
                if case == 'old draft':  # The proposal outlived its intake row.
                    chat.conv.requests.close_drafted(testkit.CHAT, chat.now)
                disposition, (reply,) = chat.say(words.format(code=code))
                self.assertEqual(disposition, 'near-approval')
                self.assertEqual([dict(row) for row in chat.drafts()], [dict(draft)])
                self.assert_not_applied(chat)
                self.assertNotIn('$1', reply)  # The typed purchase cost is private.
                if case == 'confirmed':
                    self.assertIn('yes ' + code, reply)
                else:
                    self.assertNotIn('yes ' + code, reply)
                    self.assertIn('website preview', reply)
                if case == 'pending':
                    for command, expected in (('status', 'status'), ('yes z9z9', 'no-target'),
                                              ('yes ' + code, 'paused'), ('resume changes', 'resume'),
                                              ('thanks', 'social')):
                        with self.subTest(command=command):
                            if expected == 'paused':
                                self.assertEqual(chat.say('pause changes')[0], 'pause')
                            if expected == 'social':  # Ordinary social routing, not an active intake turn.
                                chat.conv.requests.close_drafted(testkit.CHAT, chat.now)
                            outcome, (reply,) = chat.say(command)
                            self.assertEqual(outcome, expected)
                            self.assertIn('website preview', reply)
                            self.assertNotIn('yes ' + code, reply)
                            self.assertNotIn('waiting for your yes', reply.lower())
                    chat.mac = 'sent'
                    chat.conv.flush(chat.out)
                    _, (after_receipt,) = chat.say('ok')
                    self.assertIn('yes ' + code, after_receipt)
                    self.assertIn('yes ' + code, chat.say('status')[1][0])
                    self.assertNotIn('$1', after_receipt)
                    self.assertEqual([dict(row) for row in chat.drafts()], [dict(draft)])
                    self.assert_not_applied(chat)

    def test_late_listing_card_names_frozen_deadline_and_cannot_apply(self):
        # The Mac comes back after the draft expires. Its queued text must
        # not use relative dates, and the old approval must still be refused.
        chat = self.live_preview_chat(mac=None)
        self.fixture_item_view(chat)
        outcome, (queued,) = chat.say(LIVE_GLUE_CAPTION, base.JAR)
        self.assertEqual(outcome, 'proposed')
        code = chat.live()['draft_code']
        chat.now += timedelta(days=1)
        (card,) = chat.store.pull(10, chat.now.timestamp(), card_receipts=True)
        self.assertEqual(card['text'], queued)
        chat.store.acknowledge_receipt(card['id'], {'outcome': 'sent', 'png_sha256': card['shots'][0]['sha256'],
                                                   'provider_guid': 'fixture-guid-late'}, chat.now)
        outcome, (said,) = chat.say('yes ' + code)
        self.assertEqual(outcome, 'no-target')
        self.assertIn('timed out', said)
        self.assert_not_applied(chat)
        self.assertEqual(queued, f'Reply yes {code} to post it. This preview is good until Sunday, Nov 8 at 9:11 am Pacific time.')

    def test_live_preview_queued_yes_is_not_retargeted_after_ack(self):
        from hass.conversation import Inbound
        chat = self.live_preview_chat(mac=None)
        self.fixture_item_view(chat)
        chat.say(LIVE_GLUE_CAPTION, base.JAR)
        code = chat.live()['draft_code']
        chat.now += timedelta(seconds=2)
        chat.mac = 'sent'
        chat.conv.flush(chat.out)
        ack = chat.now
        tick = timedelta(microseconds=1)
        chat.now += timedelta(seconds=2)  # the worker processes the queued reply after the ACK
        for i, (sent, accepted) in enumerate(((ack-tick, ack+tick), (ack+tick, ack-tick),
                                              (ack, ack+tick), (ack+tick, ack), (None, ack+tick))):
            with self.subTest(i=i):
                msg = Inbound(f'queued-{i}', testkit.CHAT, testkit.OWNER, 'yes '+code,
                              received_at=sent.isoformat() if sent else '')
                self.assertEqual(chat.conv.handle(msg, forwarded_at=accepted), 'no-target')
                self.assert_not_applied(chat)
        # A fresh reply to the very same card is still usable. No resend or re-render needed.
        fresh = Inbound('after-ack', testkit.CHAT, testkit.OWNER, 'yes '+code, received_at=(ack+tick).isoformat())
        with self.assertRaises(self.ReachedLiveExecutor):
            chat.conv.handle(fresh, forwarded_at=ack+tick)

    def test_yes_before_live_proposal_only_names_code_after_card_confirmation(self):
        for mac in (None, 'sent'):
            with self.subTest(mac=mac):
                chat = self.live_preview_chat(mac=mac)
                self.fixture_item_view(chat)
                sent = chat.now - timedelta(seconds=1)
                self.assertEqual(chat.say(LIVE_GLUE_CAPTION, base.JAR)[0], 'proposed')
                (draft,) = chat.drafts()
                code = draft['code']
                (card,) = chat.cards
                receipt = chat.store.receipt_for(card['outbox_id'])
                self.assertEqual(receipt['state'], 'confirmed' if mac else 'pending')
                msg = conversation.Inbound('buffered-before-proposal', testkit.CHAT, testkit.OWNER,
                                           f'yes {code}', received_at=sent.isoformat())
                before = len(chat.out.sent)
                self.assertEqual(chat.conv.handle(msg, forwarded_at=sent), 'no-target')
                chat.conv.flush(chat.out)
                (reply,) = chat.out.sent[before:]
                self.assertEqual(reply['attachments'], [])
                self.assertEqual([dict(row) for row in chat.drafts()], [dict(draft)])
                self.assert_not_applied(chat)
                if mac:
                    self.assertIn(f'reply yes {code}', reply['text'])
                    self.assertIn('before I had written', reply['text'])
                else:
                    self.assertNotIn(f'yes {code}', reply['text'])
                    self.assertIn('website preview', reply['text'])

    def test_live_preview_yes_requires_exact_delivery(self):
        # Stale draft hash, wrong code, wrong chat, no attachment and STOP never apply the draft.
        chat = self.live_preview_chat()
        self.fixture_item_view(chat)
        chat.say(LIVE_GLUE_CAPTION, base.JAR)
        code = chat.live()['draft_code']
        original = dict(chat.conv.db.execute('SELECT * FROM listing_preview').fetchone())
        with mock.patch.object(chat.conv, 'flush', return_value=0):
            chat.say('add: Useful for furniture.')
            current = dict(chat.conv.db.execute('SELECT * FROM listing_preview').fetchone())
            self.assertNotEqual(original['draft_hash'], current['draft_hash'])
            self.assertEqual(chat.say('yes ' + code)[0], 'no-target')
        chat.conv.flush(chat.out)
        self.assertEqual(chat.store.receipt_for(current['outbox_id'])['state'], 'confirmed')
        self.assertEqual(chat.say('yes zzzzzzzz')[0], 'no-target')
        with chat.conv.db:
            chat.conv.db.execute('UPDATE listing_preview SET draft_hash = ? WHERE row_id = ?',
                                 (original['draft_hash'], current['row_id']))
        self.assertEqual(chat.say('yes ' + code)[0], 'no-target')
        with chat.conv.db:
            chat.conv.db.execute('UPDATE listing_preview SET draft_hash = ? WHERE row_id = ?',
                                 (current['draft_hash'], current['row_id']))
        for field, invalid in (('chat', 'different-owner-chat'), ('attachments', '[]')):
            with self.subTest(field=field):
                oid = current['outbox_id']
                with chat.conv.db:
                    before = chat.conv.db.execute(f'SELECT {field} FROM outbox WHERE id = ?', (oid,)).fetchone()[0]
                    chat.conv.db.execute(f'UPDATE outbox SET {field} = ? WHERE id = ?', (invalid, oid))
                self.assertEqual(chat.say('yes ' + code)[0], 'no-target')
                with chat.conv.db:
                    chat.conv.db.execute(f'UPDATE outbox SET {field} = ? WHERE id = ?', (before, oid))
        chat.say('stop')
        self.assertNotEqual(chat.say('yes ' + code)[0], 'approved')
        self.assert_not_applied(chat)

    def test_live_preview_unsendable_card_fails_closed(self):
        # P1F (TERRA-0535 #1): a queued live approval preview whose PNG is removed, unreadable or changed before flush,
        # or whose tracked card transport or listing_card marker is unavailable, is never sent as an ordinary
        # message, records no receipt, tells the owner plainly, and a following exact yes never applies.
        from PIL import Image

        def removed(chat, shot): shot.unlink()

        def unreadable(chat, shot):
            shot.chmod(0)
            self.addCleanup(shot.chmod, 0o600)

        def changed(chat, shot): Image.new('RGB', (390, 400), (10, 20, 30)).save(shot)

        def refused(chat, shot): chat.card_error = True

        def no_marker(chat, shot):
            with chat.conv.db:
                chat.conv.db.execute('DROP TABLE IF EXISTS listing_card')

        # A lost association at flush must not downgrade a live approval preview to an ordinary message.
        def no_association(chat, shot):
            with chat.conv.db:
                chat.conv.db.execute('DELETE FROM listing_preview')

        def no_preview_table(chat, shot):
            with chat.conv.db:
                chat.conv.db.execute('DROP TABLE listing_preview')

        def neither_table(chat, shot):
            no_preview_table(chat, shot)
            no_marker(chat, shot)

        def unreadable_association(chat, shot):
            with chat.conv.db:
                chat.conv.db.execute('ALTER TABLE listing_preview RENAME COLUMN outbox_id TO legacy_outbox_id')

        cases = (('png-removed', removed, True), ('png-unreadable', unreadable, True), ('png-changed', changed, True),
                 ('card-refused', refused, True), ('no-card-transport', None, False), ('marker-missing', no_marker, True),
                 ('association-missing', no_association, True), ('preview-table-missing', no_preview_table, True),
                 ('both-tables-missing', neither_table, True), ('association-unreadable', unreadable_association, True))
        for name, breaks, transport in cases:
            with self.subTest(case=name):
                chat = self.live_preview_chat(transport=transport)
                shot = self.fixture_item_view(chat)
                with mock.patch.object(chat.conv, 'flush', return_value=0):
                    self.assertEqual(chat.say(LIVE_GLUE_CAPTION, base.JAR)[0], 'proposed')
                code = chat.live()['draft_code']
                if breaks is not None:
                    breaks(chat, shot)
                start = len(chat.out.sent)
                chat.conv.outbox.add(testkit.CHAT, 'Here are the shop hours.')
                chat.conv.flush(chat.out)
                sent = chat.out.sent[start:]
                self.assertEqual(chat.cards, [])
                self.assertEqual(chat.store.db.execute('SELECT COUNT(*) FROM card_receipt').fetchone()[0], 0)
                self.assertEqual([s for s in sent if s['attachments']], [])  # no ordinary picture send
                product, draft = self.product(chat)
                notice = f"I couldn't show the preview for {product['name']}. Reply 'again {code}' to retry."
                self.assertEqual([m['text'] for m in sent], [notice, 'Here are the shop hours.'])
                chat.conv.flush(chat.out)
                self.assertEqual(chat.out.sent[start:], sent)  # no repeated failure notice
                outcome, _ = chat.say('yes ' + code)
                self.assertEqual(outcome, 'no-target')
                self.assert_not_applied(chat)
                if name == 'association-missing':
                    outcome, replies = chat.say('again ' + code)
                    self.assertEqual((outcome, replies), ('proposed', [item_card_caption(chat, code)]))
                    self.assertEqual(self.product(chat)[1]['draft_hash'], draft['draft_hash'])
                    (card,) = chat.cards
                    self.assertEqual(chat.store.receipt_for(card['outbox_id'])['state'], 'confirmed')
                    self.assert_not_applied(chat)

    def test_live_preview_absent_record_never_applies(self):
        # P1F (TERRA-0535 #2): a live listing approval with no confirmed preview record (record deleted, or a draft
        # from before the record existed) never reaches the live executor; the owner is told to get a fresh preview.
        for name, sql in (('record-deleted', ('DELETE FROM listing_preview',)),
                          ('pre-existing-draft', ('DROP TABLE listing_preview', 'DROP TABLE IF EXISTS listing_card'))):
            with self.subTest(case=name):
                chat = self.live_preview_chat()
                self.fixture_item_view(chat)
                chat.say(LIVE_GLUE_CAPTION, base.JAR)
                code = chat.live()['draft_code']
                (card,) = chat.cards
                self.assertEqual(chat.store.receipt_for(card['outbox_id'])['state'], 'confirmed')
                with chat.conv.db:
                    for statement in sql:
                        chat.conv.db.execute(statement)
                outcome, said = chat.say('yes ' + code)
                self.assertEqual(outcome, 'no-target')
                (reply,) = said
                self.assertIn('fresh preview', reply)
                self.assertIn('nothing was posted', reply)
                self.assert_not_applied(chat)

    def chat(self, details=DETAILS, settings=None):
        chat = base.Chat([base.JAR], None, {"itemIntake": True, **(settings or {})})
        chat.base_commits = int(base.testkit._git(chat.kit.wt, 'rev-list', '--count', 'HEAD'))
        chat.conv.labels, _ = reader(recorded(details))
        chat.conv.settings['liveSite'] = {'url': 'https://example.invalid'}
        # Real release predicate, sandbox writer: never connect to a live site.
        chat.conv._live_reasons = live_policy.check
        self.addCleanup(chat.close)
        return chat

    def product(self, chat):
        draft = chat.conv.editor.show(chat.drafts()[0]['change_id'])['draft']
        return next(r['after'] for r in draft['records'] if r['collection'] == 'products'), draft

    def real_previewer(self, chat):
        for rel in base.testkit._git(REPO_ROOT, 'ls-files', 'storefront-mockup').splitlines():
            if not rel.startswith('storefront-mockup/assets/') and not (chat.kit.wt / rel).exists():
                (chat.kit.wt / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(REPO_ROOT / rel, chat.kit.wt / rel)
        base.testkit._git(chat.kit.wt, 'add', '-A')
        base.testkit._git(chat.kit.wt, 'commit', '-s', '-m', 'Full fixture site')
        chat.base_commits = int(base.testkit._git(chat.kit.wt, 'rev-list', '--count', 'HEAD'))
        chat.conv.previewer = preview.Previewer(chat.kit.wt, viewports=('phone',))
        capture = chat.conv.previewer.capture
        def record(*args, **kwargs):
            chat.rendered_preview = capture(*args, **kwargs)
            return chat.rendered_preview
        chat.conv.previewer.capture = record


    def test_exact_glue_photo_then_price_label_allowed_and_one_yes_applies_exact_copy(self):
        chat = self.chat()
        chat.say('', base.JAR)
        disposition, said = chat.say('$2')
        self.assertEqual(disposition, 'proposed', said)
        product, draft = self.product(chat)
        self.assertEqual(live_policy.check(draft), [])
        self.assertEqual(product['labelSource']['source'], 'label')
        self.assertIn('Made in USA', product['description'])
        self.assertIn(product['description'], said[0])
        code = chat.live()['draft_code']
        self.assertIn('yes ' + code, said[0])
        self.assertNotIn("can't put this", said[0])
        chat.say('yes ' + code)
        self.assertEqual(chat.commits(), 1)
        saved = json.loads((chat.kit.wt / 'hass/content/products.json').read_text())['products'][-1]
        self.assertEqual(saved['description'], product['description'])
        self.assertEqual(saved['image'], product['image'])
        self.assertNotIn('labelSource', (chat.kit.wt / 'storefront-mockup/catalog-products.js').read_text())

    def test_exact_glue_caption_is_one_listing_and_each_updates_the_same_code(self):
        chat = self.chat()
        # The legacy reader can refuse the price if the finance caption leaks to it.
        chat.script(GLUE_CAPTION, {'question': PRICE_REPLY})
        disposition, said = chat.say(GLUE_CAPTION, base.JAR)
        self.assertEqual(disposition, 'proposed', said)
        code, = [row['code'] for row in chat.drafts()]
        for words, price in ((None, '2.00'), ('$2 each', '2.00 each')):
            if words:
                disposition, said = chat.say(words)
            self.assertEqual(disposition, 'proposed', said)
            reply, = said
            self.assertIn('Price: $' + price, reply.splitlines())
            self.assertIn('Private (not shown on the website): cost $1.00, quantity 50', reply)
            self.assertIn('yes ' + code, reply)
            self.assertTrue(chat.out.sent[-1]['attachments'])
            product, draft = self.product(chat)
            self.assertEqual(product['sellingPrice'], price)
            self.assertNotIn('$1', product['description'])
            self.assertEqual(live_policy.check(draft), [])
        self.assertEqual(chat.asked, [])
        self.assertEqual(len(chat.drafts()), 1)
        self.assertEqual(chat.commits(), 0)

    def test_photo_label_does_not_replace_an_older_unsent_reply(self):
        chat = self.chat()
        earlier = 'An earlier reply still waiting to go out.'
        chat.conv.outbox.add(testkit.CHAT, earlier)
        disposition, (first, listing) = chat.say(GLUE_CAPTION, base.JAR)
        self.assertEqual(disposition, 'proposed')
        self.assertEqual(first, earlier)
        self.assertIn("Here's the listing:", listing)

    def test_live_source_edit_changes_only_source_under_same_code(self):
        chat = self.chat()
        self.real_previewer(chat)
        _, (initial,) = chat.say(LIVE_GLUE_CAPTION, base.JAR)
        original, draft = self.product(chat)
        code = chat.live()['draft_code']
        self.assertEqual(initial, item_card_caption(chat, code))
        for text, supplier in ((SOURCE_EDIT, 'Miners'), ('source is North Farm', 'North Farm'),
                               ('we get it from Ridge Farm', 'Ridge Farm')):
            disposition, (said,) = chat.say(text)
            self.assertEqual(disposition, 'proposed', said)
            self.assertEqual(chat.live()['draft_code'], code)
            product, revised = self.product(chat)
            self.assertEqual({k: v for k, v in product.items() if k != 'labelSource'},
                             {**{k: v for k, v in original.items() if k != 'labelSource'}, 'supplier': supplier})
            self.assertCountEqual(product['labelSource']['text'], original['labelSource']['text'])
            self.assertNotEqual(revised['draft_hash'], draft['draft_hash'])
            self.assertEqual(live_policy.check(revised), [])
            self.assertEqual(said, item_card_caption(chat, code))
            self.assertIn(original['description'], chat.rendered_preview['cardText'])
            self.assertNotIn('Just change one thing', said)
        for text in ('change that line', 'this is from Miners or Ridge Farm'):
            disposition, (question,) = chat.say(text)
            self.assertEqual(disposition, 'question')
            self.assertTrue(question.endswith('?') and question.count('?') == 1, question)
            self.assertFalse(chat.out.sent[-1]['attachments'])
            self.assertEqual(self.product(chat)[1]['draft_hash'], revised['draft_hash'])
        disposition, (protected,) = chat.say('source is Organic Ridge Farm')
        self.assertEqual(disposition, 'claim-question', protected)
        self.assertNotIn('Reply yes ' + code, protected)
        self.assertEqual(self.product(chat)[1]['draft_hash'], revised['draft_hash'])
        self.assertEqual(chat.commits(), 0)

    def test_supplier_clarification_accepts_answer_on_same_draft(self):
        chat = self.chat()
        chat.say(LIVE_GLUE_CAPTION, base.JAR)
        original, draft = self.product(chat)
        code = chat.live()['draft_code']
        disposition, (question,) = chat.say('this is from Miners or Ridge Farm')
        self.assertEqual(disposition, 'question')
        self.assertEqual(question, 'What supplier name should the source line show?')
        self.assertEqual(self.product(chat)[1]['draft_hash'], draft['draft_hash'])
        disposition, (question,) = chat.say('Miners or Ridge Farm')
        self.assertEqual(disposition, 'question')
        self.assertEqual(question, 'What supplier name should the source line show?')
        self.assertEqual(self.product(chat)[1]['draft_hash'], draft['draft_hash'])
        disposition, (said,) = chat.say('Miners')
        self.assertEqual(disposition, 'proposed', said)
        self.assertEqual(chat.live()['draft_code'], code)
        product, revised = self.product(chat)
        self.assertEqual({k: v for k, v in product.items() if k != 'labelSource'},
                         {**{k: v for k, v in original.items() if k != 'labelSource'}, 'supplier': 'Miners'})
        self.assertIn('From Miners', said)
        self.assertEqual(live_policy.check(revised), [])
        self.assertEqual(len(chat.drafts()), 1)
        self.assertEqual(chat.commits(), 0)

    def test_listing_edit_during_supplier_clarification_changes_only_name(self):
        chat = self.chat()
        chat.say(LIVE_GLUE_CAPTION, base.JAR)
        original, draft = self.product(chat)
        code = chat.live()['draft_code']
        disposition, (question,) = chat.say('this is from Miners or Ridge Farm')
        self.assertEqual(disposition, 'question')
        self.assertEqual(question, 'What supplier name should the source line show?')
        disposition, (said,) = chat.say('name Super Glue')
        self.assertEqual(disposition, 'proposed', said)
        product, revised = self.product(chat)
        self.assertEqual(product['name'], 'Super Glue')
        self.assertEqual(product.get('supplier'), original.get('supplier'))
        self.assertNotIn('From name Super Glue', said)
        self.assertEqual(chat.live()['draft_code'], code)
        self.assertNotEqual(revised['draft_hash'], draft['draft_hash'])
        self.assertEqual(len(chat.drafts()), 1)
        self.assertEqual(chat.commits(), 0)

    def test_label_read_has_no_pending_reply_even_with_finance_fallback(self):
        from types import SimpleNamespace
        for text, model_calls in ((LIVE_GLUE_CAPTION, 0), ('$1/sell $2', 0),
                                  ('Bought 100 of these for $1 each. I plan to sell at two bucks', 1)):
            with self.subTest(text=text):
                chat = self.chat()
                finance = mock.Mock(return_value={'price_cents': 200, 'cost_cents': 100, 'quantity': 100})
                chat.conv.answer_reader = SimpleNamespace(fields=finance)
                label = chat.conv.labels.read
                def observe(*args, **kwargs):
                    self.assertEqual(chat.conv.flush(chat.out), 0)
                    return label(*args, **kwargs)
                # A callback exception is intentionally caught: Wood Glue plus a
                # real proposed disposition below prove that the callback completed.
                with mock.patch.object(chat.conv.labels, 'read', side_effect=observe):
                    disposition, (said,) = chat.say(text, base.JAR)
                self.assertEqual(disposition, 'proposed', said)
                self.assertIn('Wood Glue', said)
                self.assertNotIn('Not read yet', said)
                self.assertIn('cost $1.00', said)
                self.assertEqual(finance.call_count, model_calls)
                self.assertEqual(chat.asked, [])
                self.doCleanups()

    def test_food_organic_label_is_quoted_but_owner_health_phrase_dropped_only(self):
        chat = self.chat({'name': 'Jam', 'brand': 'Test kitchen', 'category': 'pantry',
                          'description': 'Raspberry jam in a jar.', 'printed_claims': ['Organic']})
        chat.say('sell for $2', base.JAR)
        code = chat.live()['draft_code']
        disposition, said = chat.say('add: cures cancer. Good on toast.')
        self.assertEqual(disposition, 'proposed', said)
        product, draft = self.product(chat)
        self.assertIn('Label says: “Organic”', product['description'])
        self.assertIn('Features: Label says: “Organic”', said[0])
        self.assertNotIn('Label says: “”', said[0])
        self.assertIn('Good on toast.', product['description'])
        self.assertNotIn('cures cancer', product['description'])
        self.assertIn('Dropped from the listing: cures cancer.', said[0])
        self.assertIn('yes ' + code, said[0])
        self.assertEqual(live_policy.check(draft), [])

    def test_nonfood_label_features_allowed_but_forged_or_bare_food_claims_not(self):
        evidence = {'source': 'label', 'photo': 'a' * 64, 'text': ['Made in USA', 'The strongest glue']}
        for category, allowed in [('flowers', True), ('pantry', False)]:
            product = {'category': category, 'labelSource': evidence}
            self.assertEqual(not product_claims.protected('Made in USA. The strongest glue.', product)[1], allowed)
        product = {'category': 'pantry', 'labelSource': evidence}
        self.assertFalse(product_claims.protected('Label says: “Made in USA”.', product)[1])
        self.assertTrue(product_claims.protected('Label says: “Organic”.', product)[1])
        self.assertTrue(product_claims.protected('Call 805-555-1234.', {'category': 'flowers', 'labelSource': evidence})[1])

    def test_nonfood_new_and_existing_claims_require_exact_label_wording(self):
        for category in ('hardware', 'flowers', 'general'):
            for before in (None, {'category': category, 'description': 'A product.'}):
                for claim in ('Cures cancer.', 'Made in USA.', 'Organic.', 'Award-winning.'):
                    with self.subTest(category=category, before=before, claim=claim):
                        product = {'category': category, 'description': claim}
                        draft = {'ops': [{'op': 'product.add' if before is None else 'product.edit', 'args': {}}],
                                 'records': [{'collection': 'products', 'key': 'fixture', 'before': before, 'after': product}]}
                        self.assertTrue(live_policy.check(draft))
                        # Exact admitted label wording is the only non-food exception.
                        product['labelSource'] = {'source': 'label', 'photo': 'a' * 64, 'text': [claim]}
                        self.assertEqual(live_policy.check(draft), [])
                        product['description'] += ' Made in Mexico.'
                        self.assertTrue(live_policy.check(draft))
                        product['description'] = claim.swapcase()
                        self.assertTrue(live_policy.check(draft))
                        product['description'] = claim
                        product['labelSource']['source'] = 'owner'
                        self.assertTrue(live_policy.check(draft))

    def test_styled_image_and_failed_card_send_exact_frozen_pixels(self):
        import io
        from PIL import Image
        picture = io.BytesIO()
        Image.new('RGB', (800, 800), '#aabbcc').save(picture, 'JPEG')
        wanted = picture.getvalue()
        chat = self.chat(settings={'houseRender': True})
        chat.conv.previewer.capture = mock.Mock(return_value={'ok': False, 'png': None, 'error': 'capture failed'})
        with mock.patch.object(photos, '_verdict', return_value={'ok': True, 'jpeg': wanted}):
            _, said = chat.say('sell for $2', base.JAR)
            product, draft = self.product(chat)
            rendered = chat.conv.editor.render_draft(draft['change_id'])
            self.assertEqual(rendered['assets']['storefront-mockup/' + product['image']], wanted)
            sha = chat.live()['slots']['photo']
            self.assertNotEqual(Path(media.web_copy(chat.conv.settings['mediaRoot'], sha)['path']).read_bytes(), wanted)
            self.assertEqual(Path(chat.out.sent[-1]['attachments'][0]).read_bytes(), wanted)
            self.assertIn("couldn't render the website card", said[0])
            self.assertIn('yes ' + chat.live()['draft_code'], said[0])
            chat.say('yes ' + chat.live()['draft_code'])
            self.assertEqual(chat.commits(), 1)
            self.assertEqual((chat.kit.wt / 'storefront-mockup' / product['image']).read_bytes(), wanted)

    def test_missing_or_changed_frozen_image_cannot_be_approved(self):
        chat = self.chat()
        chat.conv.previewer.capture = mock.Mock(return_value={'ok': False, 'png': None, 'error': 'capture failed'})
        with mock.patch.object(chat.conv, '_listing_picture', return_value=None):
            _, said = chat.say('sell for $2', base.JAR)
        code = chat.live()['draft_code']
        self.assertNotIn('yes ' + code, said[0])
        self.assertEqual(chat.say('yes ' + code)[0], 'no-target')
        self.assertEqual(chat.commits(), 0)
        product, draft = self.product(chat)
        rendered = chat.conv.editor.render_draft(draft['change_id'])
        rendered['assets']['storefront-mockup/' + product['image']] = b'different pixels'
        with mock.patch.object(chat.conv.editor, 'render_draft', return_value=rendered):
            self.assertIsNone(chat.conv._listing_picture(draft, product))
            self.assertFalse(chat.conv._capture(draft)['ok'])

    def test_unsent_new_version_does_not_reuse_old_delivered_picture(self):
        chat = self.chat()
        chat.say('sell for $2', base.JAR)
        code = chat.live()['draft_code']
        old_hash = chat.drafts()[0]['draft_hash']
        with mock.patch.object(chat.conv, 'flush', return_value=0):
            chat.say('add: Useful for furniture.')
            self.assertNotEqual(chat.drafts()[0]['draft_hash'], old_hash)
            self.assertEqual(chat.say('yes ' + code)[0], 'no-target')
            self.assertEqual(chat.commits(), 0)
        chat.conv.flush(chat.out)
        self.assertEqual(chat.say('yes ' + code)[0], 'approved')
        self.assertEqual(chat.commits(), 1)

    def test_forged_label_text_without_photo_read_is_refused_by_editor(self):
        chat = self.chat()
        chat.say('sell for $2', base.JAR)
        ops = json.loads(chat.drafts()[0]['ops_json'])
        ops[0]['args']['labelText'].append('Cures everything')
        result = chat.conv.editor.prepare(ops)
        self.assertEqual(result['result'], 'refused', result)
        self.assertEqual(chat.commits(), 0)

    def test_image_generation_failure_uses_exact_owner_web_photo_and_still_approves(self):
        chat = self.chat(settings={'houseRender': True, 'photo_polish': True})
        # Exercise the real scheduling and decision store; no provider/network.
        chat.conv.polish_transport = mock.Mock(return_value={'ok': False, 'code': 'auth'})
        with mock.patch.object(photos, '_verdict', side_effect=AssertionError('fallback must be the owner photo')):
            disposition, said = chat.say('sell for $2', base.JAR)
            self.assertEqual(disposition, 'proposed', said)
            product, draft = self.product(chat)
            sha = chat.live()['slots']['photo']
            rendered = chat.conv.editor.render_draft(draft['change_id'])
            wanted = Path(media.web_copy(chat.conv.settings['mediaRoot'], sha)['path']).read_bytes()
            key = 'storefront-mockup/' + product['image']
            self.assertEqual(rendered['assets'][key], wanted)
            self.assertIn('Picture: your photo (styled picture failed: sign-in unavailable)', said[0])
            chat.say('yes ' + chat.live()['draft_code'])
            self.assertEqual(chat.commits(), 1)
            self.assertEqual((chat.kit.wt / key).read_bytes(), wanted)
        chat.conv.polish_transport.assert_called_once()

    def test_styled_picture_finishes_before_freeze_and_is_reused_for_source_edit(self):
        from PIL import Image
        chat = self.chat(settings={'houseRender': True, 'photo_polish': True})
        transactions = []
        def edit(src, out, timeout):
            transactions.append(chat.conv.db.in_transaction)
            Image.new('RGB', (800, 800), '#e8d7b8').save(out, 'JPEG')
            return {'ok': True, 'code': 'ok'}
        chat.conv.polish_transport = mock.Mock(side_effect=edit)
        # Fidelity tests live in test_photo_polish. Here check which pixels the
        # actual Conversation/editor freeze and hand to the previewer.
        with mock.patch.object(photo_polish, 'gate', side_effect=lambda src, edited:
                               {'ok': True, 'jpeg': edited}) as gate:
            disposition, (said,) = chat.say(LIVE_GLUE_CAPTION, base.JAR)
            self.assertEqual(disposition, 'proposed', said)
            self.assertIn('Picture: styled from your photo.', said)
            original, styled = gate.call_args.args
            self.assertNotEqual(original, styled)
            _, (edited,) = chat.say(SOURCE_EDIT)
            self.assertIn('Picture: styled from your photo.', edited)
            gate.assert_called_once()
        chat.conv.polish_transport.assert_called_once()
        self.assertEqual(transactions, [False])
        product, draft = self.product(chat)
        assets = chat.conv.editor.render_draft(draft['change_id'])['assets']
        self.assertEqual(assets['storefront-mockup/' + product['image']], styled)

    def test_render_failure_answers_once_and_explicit_retry_rechecks_policy(self):
        chat = self.chat()
        chat.conv.previewer.capture = mock.Mock(return_value={'ok': False, 'png': None, 'error': "Cannot find module 'playwright'"})
        _, said = chat.say('This is a new inventory item. ' + LIVE_GLUE_CAPTION, base.JAR)
        self.assertIn("couldn't render the website card", said[0])
        self.assertIn("Clover inventory writes aren't connected here yet. Nothing was added to Clover.", said[0])
        self.assertTrue(chat.out.sent[-1]['attachments'])
        code, = [row['code'] for row in chat.drafts()]
        self.assertIn('yes ' + code, said[0])
        chat.now += base.timedelta(seconds=31)
        self.assertEqual(chat.conv.retry_previews(), 0)
        self.assertEqual(chat.conv.flush(chat.out), 0)
        chat.conv._live_reasons = lambda draft: ['protected sentences: contact']
        _, (retried,) = chat.say('?')
        self.assertIn("can't put this", retried)
        self.assertIn("Nothing was added to Clover.", retried)
        self.assertNotIn('yes ' + code, retried)

    def test_fallback_picture_survives_backup_verify_and_restore(self):
        chat = self.chat()
        chat.conv.previewer = mock.Mock()
        chat.conv.previewer.capture.return_value = {'ok': False, 'png': None, 'error': 'Please update your version of Node.js.'}
        disposition, (said,) = chat.say(GLUE_CAPTION, base.JAR)
        self.assertEqual(disposition, 'proposed')
        self.assertIn("couldn't render the website card", said)
        attached, = chat.out.sent[-1]['attachments']
        path = Path(attached)
        data = path.read_bytes()
        self.assertEqual(path.name, hashlib.sha256(data).hexdigest() + '.jpg')
        state = chat.conv.sdir
        out = state.parent / 'fallback-backups'
        out.mkdir(mode=0o700)
        backed = statebackup.create(state, out)
        self.assertEqual(backed['result'], 'ok', backed)
        backup = Path(backed['backup'])
        rel = path.relative_to(state)
        self.assertEqual((backup / rel).read_bytes(), data)
        self.assertEqual(statebackup.verify(backup)['result'], 'ok')
        drill = state.parent / 'fallback-drill'
        testkit._git(chat.kit.repo.main, 'worktree', 'add', '-b', 'hass/fallback-drill', str(drill))
        restored = state.parent / 'restored-state'
        result = statebackup.restore(backup, restored, drill)
        self.assertEqual(result['result'], 'ok', result)
        self.assertEqual((restored / rel).read_bytes(), data)

    def test_text_only_persimmons_generate_illustration_without_private_finances(self):
        chat = self.chat()
        from types import SimpleNamespace
        prompts = []
        def generate(prompt, out, timeout):
            prompts.append(prompt)
            from PIL import Image, ImageOps
            with Image.open(REPO_ROOT / base.JAR) as image:
                ImageOps.pad(image.convert('RGB'), (800, 800), color='ivory').save(out, 'JPEG')
            return {'ok': True, 'code': 'ok'}
        chat.conv.polish_transport = SimpleNamespace(generate=generate)
        text = 'add Fuyu persimmons'
        chat.script(text, base.reply(name='Fuyu persimmons', shelf='fruit',
                                    description='Fuyu persimmons are crisp and sweet. Slice and eat while firm.'))
        disposition, said = chat.say(text + '; bought 40 at $1.75, sell for $3.50')
        self.assertEqual(disposition, 'proposed', said)
        self.assertTrue(chat.live()['slots']['intake']['generated_picture'])
        self.assertEqual(len(prompts), 1)
        self.assertNotIn('1.75', prompts[0])
        self.assertNotIn('40', prompts[0])
        self.assertIn('generated illustration', said[0])
        self.assertTrue(chat.out.sent[-1]['attachments'])
        self.assertIn('yes ' + chat.live()['draft_code'], said[0])
        self.assertEqual(live_policy.check(self.product(chat)[1]), [])

    def test_text_only_generation_failure_offers_photo_without_confirmation(self):
        chat = self.chat()
        chat.script('add persimmons', base.reply(name='Persimmons', shelf='fruit'))
        disposition, said = chat.say('add persimmons; sell for $3.50')
        self.assertEqual(disposition, 'question', said)
        self.assertIn('Please send a photo', said[0])
        self.assertNotIn('yes ', said[0])
        self.assertEqual(chat.drafts(), [])

    def test_only_owner_typed_origin_or_organic_is_accepted_not_a_different_origin(self):
        owner = {'source': 'owner', 'photo': 'a' * 64, 'text': ['Organic', 'Made in USA']}
        product = {'category': 'fruit', 'ownerSource': owner}
        self.assertFalse(product_claims.protected('Organic persimmons. Made in USA.', product)[1])
        self.assertTrue(product_claims.protected('Made in Mexico.', product)[1])
        self.assertTrue(product_claims.protected('Cures cancer.', product)[1])
        self.assertTrue(product_claims.protected('Organic.', {'category': 'fruit'})[1])

    def test_exact_text_only_persimmon_units_generate_render_and_publish_frozen_picture(self):
        from types import SimpleNamespace
        from PIL import Image
        for unit, shown in (('lb', 'per lb'), ('each', 'each')):
            with self.subTest(unit=unit):
                chat = self.chat()
                self.real_previewer(chat)
                prompts = []
                def generate(prompt, out, timeout):
                    prompts.append(prompt)
                    # Offline transport fixture only; actual Codex route has a separate receipt.
                    Image.new('RGB', (800, 800), '#eab04a').save(out, 'JPEG')
                    return {'ok': True, 'code': 'ok'}
                chat.conv.polish_transport = SimpleNamespace(generate=generate)
                chat.script('add persimmons; Fuyu', base.reply(name='Persimmons', shelf='fruit',
                    description='Fuyu persimmons are sweet and crisp. Eat firm or let soften. Store in a cool place.'))
                disposition, said = chat.say('add persimmons, Fuyu, $3.50/' + unit + ', 40 lb in stock, cost $1.75')
                self.assertEqual(disposition, 'proposed', said)
                code = chat.live()['draft_code']
                self.assertEqual(said, [item_card_caption(chat, code)])
                self.assertIn('$3.50 ' + shown, chat.rendered_preview['cardText'])
                with Image.open(chat.out.sent[-1]['attachments'][0]) as image:
                    self.assertEqual(image.format, 'PNG')
                self.assertEqual(len(prompts), 1)
                self.assertNotIn('1.75', prompts[0])
                self.assertNotIn('40', prompts[0])
                product, draft = self.product(chat)
                self.assertEqual(product['description'], 'Fuyu persimmons are sweet and crisp. Eat firm or let soften. Store in a cool place.')
                self.assertIn(product['description'], chat.rendered_preview['cardText'])
                self.assertEqual(live_policy.check(draft), [])
                rendered = chat.conv.editor.render_draft(draft['change_id'])
                public = b'\n'.join(rendered['files'].values())
                self.assertNotIn(b'1.75', public)
                self.assertNotIn(b'40 lb', public)
                image_key = 'storefront-mockup/' + product['image']
                picture = rendered['assets'][image_key]
                chat.say('yes ' + code)
                self.assertEqual(chat.commits(), 1)
                self.assertEqual((chat.kit.wt / image_key).read_bytes(), picture)
                saved = json.loads((chat.kit.wt / 'hass/content/products.json').read_text())['products'][-1]
                self.assertEqual(saved['description'], product['description'])
                self.doCleanups()

    def test_photo_persimmon_typed_organic_and_origin_survive_real_claim_gate(self):
        chat = self.chat({'name': 'Persimmons', 'category': 'fruit', 'description': 'Sweet crisp Fuyu persimmons.'})
        chat.script('add persimmons; Fuyu; Organic; Made in USA', base.reply(name='Persimmons', shelf='fruit',
                    description='Organic Fuyu persimmons. Made in USA. Sweet and crisp.'))
        disposition, said = chat.say('add persimmons, Fuyu, Organic, Made in USA, $3.50/lb, 40 lb in stock, cost $1.75', base.JAR)
        self.assertEqual(disposition, 'proposed', said)
        product, draft = self.product(chat)
        self.assertIn('Organic', product['description'])
        self.assertIn('Made in USA', product['description'])
        self.assertEqual(product['ownerSource']['source'], 'owner')
        self.assertEqual(live_policy.check(draft), [])
        self.assertIn('Price: $3.50 per lb', said[0].splitlines())
        self.assertIn('yes ' + chat.live()['draft_code'], said[0])

    def test_generated_produce_prose_keeps_ordinary_copy_not_invented_claims_or_maker(self):
        chat = self.chat({})
        text = 'add Fuyu persimmons'
        chat.script(text, base.reply(name='Fuyu persimmons', shelf='fruit', maker='Invented Orchard',
                    description='Fuyu persimmons are sweet and crisp. Organic. Made in Spain. Cures cancer.'))
        disposition, said = chat.say(text + '; sell for $3.50', base.JAR)
        self.assertEqual(disposition, 'proposed', said)
        product, draft = self.product(chat)
        self.assertIn('sweet and crisp', product['description'])
        for phrase in ('Organic', 'Made in Spain', 'Cures cancer'):
            self.assertNotIn(phrase, product['description'])
            self.assertIn(phrase, said[0])  # explicitly disclosed as dropped, not silently lost
        self.assertEqual(product['brand'], 'Producer not identified')
        self.assertEqual(live_policy.check(draft), [])

    def test_real_generator_card_png_attached_and_edit_rerenders_same_code(self):
        chat = self.chat()
        self.real_previewer(chat)
        _, said = chat.say('sell for $2', base.JAR)
        code = chat.live()['draft_code']
        sent = chat.out.sent[-1]
        self.assertIn('yes ' + code, sent['text'])
        self.assertNotIn("couldn't render", sent['text'])
        self.assertEqual(sent['text'], item_card_caption(chat, code))
        self.assertTrue(chat.rendered_preview['checks']['itemPage'])
        attachment = Path(sent['attachments'][0])
        from PIL import Image
        with Image.open(attachment) as im:
            self.assertEqual(im.format, 'PNG')
            self.assertGreater(im.height, 200)
            self.assertEqual(im.width, 390)  # G 11-30: the real item page at phone width, not a tight card crop
        before = hashlib.sha256(attachment.read_bytes()).hexdigest()
        chat.say('add: Useful for furniture.')
        self.assertEqual(chat.live()['draft_code'], code)
        sent = chat.out.sent[-1]
        self.assertIn('Useful for furniture.', chat.rendered_preview['cardText'])
        self.assertNotEqual(hashlib.sha256(Path(sent['attachments'][0]).read_bytes()).hexdigest(), before)

    def test_inventory_request_with_real_card_explains_the_website_yes(self):
        chat = self.chat()
        self.real_previewer(chat)
        disposition, (said,) = chat.say('New inventory item. ' + LIVE_GLUE_CAPTION, base.JAR)
        self.assertEqual(disposition, 'proposed')
        self.assertEqual(Path(chat.out.sent[-1]['attachments'][0]).read_bytes()[:8], preview.PNG_SIGNATURE)
        code, = [row['code'] for row in chat.drafts()]
        self.assertEqual(said.splitlines(), [item_card_caption(chat, code),
                                             "Clover inventory writes aren't connected here yet. Nothing was added to Clover."])
        self.assertEqual(chat.commits(), 0)


if __name__ == '__main__':
    unittest.main()
