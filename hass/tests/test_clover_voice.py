"""Till previews and refusals must pass the same guard as owner messages."""
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

from hass import voice
from hass.clover import admission, chat, drafts, inventory_undo, mapper
from hass.clover.config import from_settings
from hass.clover.apply import ApplyEngine
from hass.clover.client import CloverError


class TillVoice(unittest.TestCase):
    def test_till_does_not_consume_quote_end_or_hide_following_words(self):
        text = voice.till(voice.quote("Spray SKU bug") + " the word retry")
        self.assertIn("the word 'retry'", voice.check(text, long_ok=True))
        self.assertEqual(voice.plain(text), "Spray SKU bug the word retry")

    def test_full_sku_with_spaces_is_kept_in_preview_and_refusal(self):
        cfg = from_settings({"environment": "sandbox", "merchantId": "FAKEMERCH0001", "tokenFile": "/not-read"})
        item = mapper.parse_item({"id": "ITEM1", "name": "Soap", "sku": "A1 bug", "price": 123})
        preview = drafts.build_set_price(item, 124, cfg).render("a1b2c3d4")
        with self.assertRaises(drafts.DraftRefused) as caught:
            drafts.build_set_sku(item, [], cfg)
        for value in (preview, str(caught.exception)):
            delivered, broken = voice.guard(voice.till(value), long_ok=True)
            self.assertEqual(broken, [], voice.plain(value))
            self.assertIn("A1 bug", delivered)

    def test_receipt_keeps_item_name_and_code_through_guard(self):
        settings = {"environment": "sandbox", "merchantId": "FAKEMERCH0001", "tokenFile": "/not-read"}
        engine = MagicMock()
        engine.handle.return_value = "applied"
        row = {"kind": "set_price", "label": "Bug spray", "after": {"price": 124}, "site_ops": []}
        db = engine.journal.locked.return_value.__enter__.return_value
        db.execute.return_value.fetchone.return_value = [json.dumps(row)]
        desk = chat.TillDesk("/not-read", settings, engine=engine)
        message, ops = desk.approve("a1b2c3d4", sender="owner", chat="private")
        delivered, broken = voice.guard(message, long_ok=True)
        self.assertEqual(broken, [])
        self.assertEqual(ops, ())
        for fact in ("Bug spray", "$1.24", "undo a1b2c3d4"):
            self.assertIn(fact, delivered)

    def test_testitem_delete_replay_passes_owner_guard_without_writing(self):
        settings = {"environment": "sandbox", "merchantId": "FAKEMERCH0001", "tokenFile": "/not-read"}
        raw = {"id": "ITEM1", "name": "TESTITEM", "sku": "AS-GEN-TESTITEM-01", "price": 123,
               "priceType": "FIXED", "hidden": True}
        client = Mock()
        client.list_items.return_value = [raw]
        client.get_item.return_value = dict(raw, available=True, autoManage=False)
        engine = Mock()
        engine._preview_client.return_value = client
        engine.offer.side_effect = lambda draft, **kw: ("a1b2c3d4", draft.render("a1b2c3d4"))
        desk = chat.TillDesk("/not-read", settings, engine=engine)
        desk._created_hidden = lambda item: {"kind": "create_item", "result_item_id": item.id,
                                             "after": {"sku": item.sku, "hidden": True}}
        for _ in range(2):
            intent = desk.parse("delete TESTITEM from the till permanently")
            message = desk.answer(intent, None, sender="owner", chat="private")
            delivered, broken = voice.guard(message, long_ok=True)
            self.assertEqual(broken, [])
            for fact in ("TESTITEM", "AS-GEN-TESTITEM-01", "$1.23", "for good", "yes a1b2c3d4"):
                self.assertIn(fact, delivered)
        client.get_item.assert_called_with("ITEM1")
        for changed in ({"id": "OTHER"}, {"name": "Another item"}, {"sku": "OTHER"}, {"autoManage": None}):
            with self.subTest(changed=changed):
                client.get_item.return_value = {**raw, "available": True, "autoManage": False, **changed}
                message = desk.answer(intent, None, sender="owner", chat="private")
                self.assertEqual(voice.guard(message, long_ok=True)[1], [])
                self.assertNotIn("yes ", message)
        self.assertEqual(engine.offer.call_count, 2)
        client.write.assert_not_called()

    def test_rendered_builders_and_refusals(self):
        cfg = from_settings({"environment": "sandbox", "merchantId": "FAKEMERCH0001", "tokenFile": "/not-read"})
        item = mapper.parse_item({"id": "ITEM1", "name": "Bug spray", "sku": "AS-GEN-BUG-SPRAY-01", "price": 123,
                                  "priceType": "FIXED", "hidden": True, "available": True, "autoManage": False,
                                  "itemStock": {"quantity": 3}})
        created = {"kind": "create_item", "result_item_id": item.id, "after": {"sku": item.sku, "hidden": True}}
        built = [drafts.build_create_item("Bug spray", 123, None, [], cfg, hidden=True),
                 drafts.build_create_counted("Bug spray", "1.23", None, 3, [], cfg),
                 drafts.build_set_price(item, 124, cfg), drafts.build_set_stock(item, 4, cfg),
                 drafts.build_received(item, 2, cfg), drafts.build_set_hidden(item, False, cfg),
                 drafts.build_take_off(item, cfg), drafts.build_delete_item(item, created, cfg),
                 drafts.build_set_sku(replace(item, sku=""), [], cfg)]
        for draft in built:
            with self.subTest(kind=draft.kind):
                text = voice.till(draft.render("a1b2c3d4"))
                self.assertEqual(voice.guard(text, long_ok=True)[1], [], voice.plain(text))
        undos = [(built[2], replace(item, price_cents=124)), (built[3], replace(item, stock=4)),
                 (built[5], replace(item, hidden=False)),
                 (built[6], replace(item, hidden=True, available=False))]
        for draft, current in undos:
            with self.subTest(undo=draft.kind):
                undo = drafts.build_undo(draft.to_dict(), current, cfg)
                text = voice.till(undo.render("a1b2c3d4"))
                self.assertEqual(voice.guard(text, long_ok=True)[1], [], voice.plain(text))
        for text in (admission.TESTITEM_USED, admission.TESTITEM_DELETE_USED, admission.TESTITEM_PRICE_USED,
                     admission.TESTITEM_UNDO_USED):
            with self.subTest(text=text):
                self.assertEqual(voice.guard(voice.till(text), long_ok=True)[1], [])
        for resolve in (lambda: chat._one_named("Bug spray", [item, replace(item, id="ITEM2", sku="AS-GEN-BUG-SPRAY-02")]),
                        lambda: mapper.resolve_exact("Bug spray", [replace(item, hidden=False), replace(item, id="ITEM2", sku="", hidden=False)]),
                        lambda: drafts.build_received(replace(item, stock=None), 2, cfg)):
            with self.assertRaises(mapper.MapError) as caught:
                resolve()
            text = voice.till(str(caught.exception))
            self.assertEqual(voice.guard(text, long_ok=True)[1], [], voice.plain(text))
            self.assertNotIn("ITEM2", voice.plain(text))

    def test_builder_refusal_variants_keep_names_and_pass_guard(self):
        cfg = from_settings({"environment": "sandbox", "merchantId": "FAKEMERCH0001", "tokenFile": "/not-read"})
        item = mapper.parse_item({"id": "ITEM1", "name": "Bug spray", "sku": "AS-GEN-BUG-SPRAY-01", "price": 123,
                                  "priceType": "FIXED", "hidden": True, "itemStock": {"quantity": 3}})
        cases = (
            lambda: drafts.build_set_price(item, 123, cfg),
            lambda: drafts.build_set_price(replace(item, price_cents=None), 124, cfg),
            lambda: drafts.build_set_stock(item, 3, cfg),
            lambda: drafts.build_set_stock(item, 1.5, cfg),
            lambda: drafts.build_set_hidden(item, True, cfg),
            lambda: drafts.build_set_sku(item, [], cfg),
            lambda: drafts.build_delete_item(item, None, cfg),
            lambda: drafts.build_received(replace(item, stock=None), 2, cfg),
        )
        for case in cases:
            with self.subTest(case=case), self.assertRaises(drafts.DraftRefused) as caught:
                case()
            text = voice.till(str(caught.exception))
            delivered, broken = voice.guard(text, long_ok=True)
            self.assertEqual(broken, [], voice.plain(text))
            self.assertIn("Bug spray", delivered)

    def test_ambiguity_preserves_each_sku_and_hides_internal_id(self):
        first = mapper.parse_item({"id": "SECRETITEM1", "name": "Bug spray", "sku": "AS-GEN-BUG-SPRAY-01"})
        second = replace(first, id="SECRETITEM2", sku="AS-GEN-BUG-SPRAY-02")
        missing = replace(first, id="SECRETITEM3", sku="")
        for items in ([first, second], [first, second, missing], [missing, replace(missing, id="SECRETITEM4")]):
            with self.subTest(items=items):
                text, broken = voice.guard(voice.till(mapper.ambiguous_reply(items)), long_ok=True)
                self.assertEqual(broken, [])
                for item in items:
                    self.assertNotIn(item.id, text)
                    if item.sku:
                        self.assertIn(item.sku, text)
                if missing in items:
                    self.assertIn("no SKU yet", text)

    def test_undo_variants_and_malformed_item_pass_guard(self):
        cfg = from_settings({"environment": "sandbox", "merchantId": "FAKEMERCH0001", "tokenFile": "/not-read"})
        item = mapper.parse_item({"id": "ITEM1", "name": "Bug spray", "sku": "A1 bug", "price": 123})
        sku = drafts.build_set_sku(replace(item, sku=""), [], cfg)
        sku_undo = drafts.build_undo(sku.to_dict(), replace(item, sku=sku.after["sku"]), cfg)
        made = drafts.build_create_item("Bug spray", 123, None, [], cfg)
        made_entry = {**made.to_dict(), "result_item_id": item.id}
        made_undo = drafts.build_undo(made_entry, replace(item, sku=made.after["sku"]), cfg)
        for draft in (sku_undo, made_undo):
            text, broken = voice.guard(voice.till(draft.render("a1b2c3d4")), long_ok=True)
            self.assertEqual(broken, [])
            self.assertIn("Bug spray", text)
            self.assertIn("yes a1b2c3d4", text)
        for call in (lambda: mapper.parse_item({"name": "Bug spray"}),
                     lambda: drafts.build_undo({"kind": "delete_item", "change_id": "x"}, None, cfg)):
            with self.assertRaises(mapper.MapError) as caught:
                call()
            self.assertEqual(voice.guard(voice.till(str(caught.exception)), long_ok=True)[1], [])
        self.assertEqual(voice.guard(voice.till(inventory_undo.NOTHING), long_ok=True)[1], [])

    def test_owner_message_constants_pass_guard(self):
        messages = (chat.WRITE_REPLY, chat.HOW, chat.NOT_OWNER, chat.TILL_DOWN, chat.SITE_UNKNOWN,
                    *chat.NOT_DONE.values(), chat.SITE_NOT_YET, chat.SITE_MOVED, chat.HELP,
                    *chat.LINK_NO.values(), chat.STOCK_NO, chat.NEVER_READ, chat.DOWN_NO_DATA,
                    admission.ENDED, admission.BUSY, admission.MOVED, admission.EARLIER,
                    admission.TESTITEM_ONLY, admission.TESTITEM_USED, admission.TESTITEM_DELETE_ONLY,
                    admission.TESTITEM_DELETE_USED, admission.TESTITEM_PRICE_ONLY, admission.TESTITEM_PRICE_USED,
                    admission.TESTITEM_UNDO_USED, inventory_undo.CHANGED_AGAIN, inventory_undo.NOTHING)
        for message in messages:
            with self.subTest(message=message):
                self.assertEqual(voice.guard(voice.till(message), long_ok=True)[1], [], voice.plain(message))

    def test_shared_key_refusal_passes_guard_on_both_auth_statuses(self):
        cfg = from_settings({"environment": "sandbox", "merchantId": "FAKEMERCH0001", "tokenFile": "/not-read"})
        raw = {"id": "ITEM1", "name": "TESTITEM", "sku": "AS-GEN-TESTITEM-01", "price": 123}
        draft = drafts.build_set_price(mapper.parse_item(raw), 124, cfg)
        for status in (401, 403):
            with self.subTest(status=status):
                engine = ApplyEngine.__new__(ApplyEngine)
                engine.owners, engine.session = {("owner", "private")}, None
                engine.config, engine.clock = SimpleNamespace(single_key_testitem=True), lambda: 1
                engine.journal = MagicMock()
                engine._gate, engine._day = Mock(), Mock(return_value="day")
                engine._still_created_item = Mock(return_value=True)
                client = Mock()
                client.get_item.return_value = raw
                client.write.side_effect = CloverError("refused", status)
                engine._client = Mock(return_value=client)
                db = engine.journal.locked.return_value.__enter__.return_value
                db.execute.return_value.fetchone.return_value = {"status": "draft", "expires": 2, "code": "a1b2c3d4",
                                                                  "draft": json.dumps(draft.to_dict())}
                with self.assertRaises(drafts.DraftRefused) as caught:
                    engine.handle("yes a1b2c3d4", sender="owner", chat="private")
                text, broken = voice.guard(voice.till(str(caught.exception)), long_ok=True)
                self.assertEqual(broken, [])
                self.assertIn("Don't send it again", text)
                client.write.assert_called_once()
