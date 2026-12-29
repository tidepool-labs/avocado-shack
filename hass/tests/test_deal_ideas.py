"""Private whole-message exercises. All prices, records, approvals and release targets are disposable fixtures."""
import json
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hass import deal_guard, deal_ideas as ideas, deal_sources as source
from hass.clover import cache, reads, reports, sales, sales_store
from hass.skills import item_intake
from hass.tests import test_clover_sales as orders, test_simple_brain as owner
from hass.tests.test_store_ops import INDEX

NOW = datetime(2026, 12, 28, 18, tzinfo=timezone.utc)
ITEM = "FAKEITEM00001"
ASK = "Any deal ideas?"


def item(**changes):
    return SimpleNamespace(**dict(dict(id=ITEM, available=True, hidden=False, price_type="FIXED"), **changes))


def receipts(**changes):
    return [orders.order("O1", orders.ms(2026, 12, 14, 8), *[orders.line("L" + str(i), 500) for i in range(4)]),
            orders.order("O2", orders.ms(2026, 12, 21, 8), orders.line("L4", 500, **changes))]


def history(**changes):
    return sales_store.Stored(sales.records(receipts(**changes)), (NOW - timedelta(days=16), NOW), NOW)


class OwnerIdeas(unittest.TestCase):
    chat, say, waiting = owner.Simple.chat, owner.Simple.say, owner.Simple.waiting

    def setUp(self):
        with patch.object(owner.testkit, "START", NOW):
            self.c, self.brain = self.chat()
        self.c.conv.settings["liveSite"] = "fixture.example.invalid"
        self.page = self.c.kit.wt / INDEX
        self.path = self.c.kit.wt / "hass/content/store.json"
        self.before = self.page.read_bytes(), self.path.read_bytes()

    def send(self, text, expected=None):
        result, replies = self.say(self.c, text)
        if expected:
            self.assertEqual(result, expected, (text, replies))
        return "\n".join(replies)

    def private(self):
        self.assertFalse(self.brain.calls)
        self.assertFalse(self.c.asked)
        self.assertEqual(self.before, (self.page.read_bytes(), self.path.read_bytes()))
        self.assertEqual(self.c.commits(), 0)
        self.assertFalse(self.waiting(self.c))

    def test_lot_correction_and_forget_never_invent_missing_evidence(self):
        answer = self.send(ASK, "deal-ideas")
        self.assertIn("unknown", answer)
        self.assertNotIn("$", answer)
        self.assertIn("Jan 4, 2027", self.send("milk expires Jan 4", "deal-note"))
        first = self.send(ASK)
        for detail in ("milk", "cost unknown", "sales unknown", "No price suggested"):
            self.assertIn(detail, first)
        self.assertNotIn("$", first)
        self.send("milk cost $12 for 5", "deal-note")
        self.send("milk received yesterday", "deal-note")
        answer = self.send(ASK, "deal-ideas")
        for detail in ("milk", "Short date", "Jan 4, 2027", "1 day on shelf", "sales unknown", "$12.00 for 5",
                       "Dec 28, 2026", "$3.00 each", "20.0% gross margin", "Usual price unknown"):
            self.assertIn(detail, answer)
        self.send("milk cost $1.00 each", "deal-note")
        self.assertIn("$1.25", self.send(ASK))
        self.send("clear milk cost", "deal-note")
        self.assertIn("cost unknown", self.send(ASK))
        self.send("clear milk expiry", "deal-note")
        self.send("clear milk received", "deal-note")
        self.assertIn("No eligible", self.send(ASK))
        self.private()

    def test_bad_lots_and_ambiguous_amounts(self):
        for text in ("milk expires yesterday", "milk expires 2026-12-23", "milk expires Jan 36", "milk received tomorrow",
                     "milk cost $0 each", "milk cost $1.234", "milk cost $2.00 for 0", "milk cost $2 or $3",
                     "milk cost $2 and bread costs $3", "milk expires Jan 1 and cream expires Jan 3"):
            self.send(text, "question")
        self.assertFalse(source.read(self.c.conv, self.c.now))
        self.private()

    def test_conversation_about_prices_or_receipts_is_not_a_note(self):
        """Do not eat another request, save a fragment or let a model turn the private amount into an offer."""
        messages = ("Avocados cost $2 each, put them on special for $3",
                    "Set the sale price of figs at $6 until Friday",
                    "Milk received yesterday, can you show me the listing?",
                    "Pears $4 until Friday, can you show me the listing?",
                    "Do we have $5 bags this week?")
        for words in messages:
            with self.subTest(words=words):
                self.brain.raws = [owner.act("ask_owner", say="Which listing do you mean?")]
                before = len(self.brain.calls)
                self.send(words, "question")
                self.assertEqual([p["message"]["text"] for p, _ in self.brain.calls[before:]], [words])
        self.brain.raws = [owner.act(playbook="special", action="add", title="Avocados",
                                     deal="$2 each", end="2027-01-03")]
        self.assertIn("one deal at a time", self.send(messages[0], "simple-reply"))
        self.assertEqual(self.brain.calls[-1][0]["message"]["text"], messages[0])
        self.assertFalse(source.read(self.c.conv, self.c.now))
        self.assertFalse(self.c.drafts())
        self.assertFalse(self.c.commits())

    def test_private_cost_connectives_and_two_complete_deals(self):
        for word, amount in (("is", "2"), ("me", "3"), ("was", "4")):
            with self.subTest(word=word):
                self.send(f"Milk cost {word} ${amount} each", "deal-note")
                self.assertIn(f"${amount}.00", self.send(ASK))
        for join in (" and ", "\n"):
            self.send("Pears $4 through Friday" + join + "Apples $5 through Sunday", "question")
        self.private()

    def test_owner_only_and_safe_replay(self):
        for index, (sender, text, echo, kind) in enumerate((
                ("someone else", ASK, False, "new"), ("someone else", "milk cost $2", False, "new"),
                (owner.testkit.OWNER, "milk expires Jan 2", True, "new"),
                (owner.testkit.OWNER, "milk cost $2", False, "edited"))):
            msg = owner.conversation.Inbound(f"fixture-{index}", owner.testkit.CHAT, sender, text, echo, kind,
                                            NOW.isoformat(), 0)
            self.assertNotIn(self.c.conv.handle(msg), ("deal-note", "deal-ideas"))
        self.assertFalse(source.read(self.c.conv, self.c.now))
        self.send("milk expires Jan 4", "deal-note")
        duplicate = owner.conversation.Inbound("sb-1", owner.testkit.CHAT, owner.testkit.OWNER, "milk expires Jan 1",
                                              False, "new", NOW.isoformat(), 0)
        self.assertEqual(self.c.conv.handle(duplicate), "duplicate")
        self.assertIn("Jan 4, 2027", self.send(ASK))
        self.private()

    def test_different_units_and_an_unreadable_private_store_before_yes(self):
        self.send("milk cost $1.71 each", "deal-note")
        preview = self.send("milk $1 per lb through Sunday", "proposed")
        self.assertIn("different units", preview)
        self.assertNotIn("below cost", preview)
        draft, = self.waiting(self.c)
        path = Path(self.c.conv.sdir) / item_intake.STORE
        path.write_text("PRIVATE-BROKEN-INTAKE\n")
        path.chmod(0o600)
        answer = self.send("yes " + draft["code"])
        self.assertIn(deal_guard.UNSAFE, answer)
        self.assertNotIn("PRIVATE-BROKEN", answer + self.send(ASK))
        self.assertEqual(self.before, (self.page.read_bytes(), self.path.read_bytes()))
        self.assertFalse(self.brain.calls)

    def test_date_only_change_at_approval_and_unchanged_pack_floor(self):
        self.send("milk cost $10 for 3", "deal-note")
        self.send("milk expires Jan 4")
        preview = self.send("milk 3 for 10 through Sunday", "proposed")
        self.assertNotIn("below cost", preview)
        draft, = self.waiting(self.c)
        self.send("milk expires Jan 5")
        self.assertIn("fresh preview", self.send("yes " + draft["code"]))
        self.assertEqual(self.before, (self.page.read_bytes(), self.path.read_bytes()))
        self.assertIn("below cost", self.send("milk 3 for 9.99 through Sunday", "proposed"))

    def test_below_cost_confirmed_price_only_then_undo(self):
        self.send("milk cost $8.57 for 4", "deal-note")
        self.send("milk expires Jan 4", "deal-note")
        card = self.send("milk 2 for 3 through Sunday", "proposed")
        draft, = self.waiting(self.c)
        self.assertIn("2 for 3", card)
        self.assertIn("below cost", card)
        self.assertIn("$8.57", card)
        self.assertLess(card.index("below cost"), card.index("yes " + draft["code"]))
        self.assertEqual(self.before[0], self.page.read_bytes())
        self.send("yes " + draft["code"])
        self.assertIn('<p class="special-deal">2 for 3</p>', self.page.read_text())
        for value in (draft["ops_json"], self.page.read_text(), self.path.read_text()):
            for marker in ("8.57", "below cost", "2027-01-04", "sales unknown", "gross margin"):
                self.assertNotIn(marker, value)
        self.send("undo")
        self.send("yes " + self.c.drafts()[-1]["code"])
        self.assertEqual(self.before, (self.page.read_bytes(), self.path.read_bytes()))
        self.assertFalse(self.brain.calls)

    def test_recheck_before_yes_and_last_day_limit(self):
        card = self.send("milk $3 each through Sunday", "proposed")
        self.assertIn("Cost unknown", card)
        draft, = self.waiting(self.c)
        self.send("milk cost $5 each")
        self.assertIn("fresh preview", self.send("yes " + draft["code"]))
        self.send("milk expires Jan 2")
        self.assertIn("shorten", self.send("milk $3 each through Jan 3", "question"))
        self.assertIn("shorten", self.send("yes " + draft["code"]))
        self.assertEqual(self.before, (self.page.read_bytes(), self.path.read_bytes()))
        self.assertIn("below cost", self.send("milk $3 each through Jan 2", "proposed"))

    def test_five_ranked_items_and_expired_lots(self):
        for name, day in zip(("test leeks", "test pears", "test plums", "test dates", "test figs", "test peaches"),
                             (4, 2, 1, 1, 3, 2)):
            self.send(f"{name} expires Jan {day}", "deal-note")
            self.send(f"{name} cost $2 each", "deal-note")
        self.send("treats expires today", "deal-note")
        self.c.now += timedelta(days=1)
        answer = self.send(ASK)
        self.assertEqual(answer.count("Try $"), 5, answer)
        self.assertNotIn("test leeks", answer)
        self.assertNotIn("treats", answer)
        self.assertLess(answer.index("dates"), answer.index("figs"))
        self.private()

    def test_catalog_cost_and_linked_history(self):
        self.send("Straus butter cost $2 each", "memory-saved")
        self.send("Straus butter received 2026-12-05", "deal-note")
        self.assertIn("sales unknown", self.send(ASK))
        product = next(p for p in ideas.products(self.c.conv) if p["name"] == "Straus butter")
        self.c.conv.till = SimpleNamespace(state=self.c.conv.sdir, identity="fake")
        links = {product["id"]: {"cloverId": ITEM}}
        snap = reads.Snapshot((item(),), NOW)
        with patch.object(cache, "read", return_value=(snap, True)) as cached, \
                patch.object(reports, "read_links", return_value=links), \
                patch.object(sales_store, "load", return_value=history()) as stored:
            answer = self.send(ASK)
            for detail in ("Slower sales", "23 days on shelf", "recorded sales 1", "prior 7", "$2.00", "$2.50",
                           "Dec 28, 2026", "gross margin"):
                self.assertIn(detail, answer)
            stored.return_value = None
            self.assertNotIn("Slower sales", self.send(ASK))
            stored.return_value = history()
            cached.return_value = (snap, False)
            self.assertNotIn("Slower sales", self.send(ASK))
            cached.return_value = (reads.Snapshot((item(hidden=True),), NOW), True)
            self.assertNotIn("Straus butter", self.send(ASK))
        self.private()

    def test_intake_is_private_and_undo_resolves_latest_approved_record(self):
        path = Path(self.c.conv.sdir) / item_intake.STORE
        product = next(p for p in ideas.products(self.c.conv) if p["name"] == "Straus butter")
        row = dict(schema=1, kind="item.intake", status="saved", product=product["id"], draft="one",
                   applied_at=NOW.isoformat(), answers=dict(best_by="2027-01-02", cost="3.20", sold_by="item"))
        second = dict(row, draft="two", answers=dict(row["answers"], cost="1.75", sold_by=None))
        def write(*rows):
            path.write_text("".join(json.dumps(r) + "\n" for r in rows))
            path.chmod(0o600)
        write(row, second)
        self.assertIn("cost unknown", self.send(ASK))
        write(row, second, dict(second, status="undone"))
        self.assertIn("$3.20", self.send(ASK))
        self.assertIn("best by Jan 2, 2027", self.send(ASK))
        self.send("Straus butter expires Jan 4")
        self.assertIn("expires Jan 4, 2027", self.send(ASK))
        path.chmod(0o644)
        self.assertIn(ideas.UNREADABLE, self.send(ASK))
        self.assertIn(deal_guard.UNSAFE, self.send("Straus butter 2 for $3 through Sunday", "question"))
        self.private()

    def test_real_local_sell_through_read_and_incomplete_facts(self):
        from hass.tests.test_clover_cache_diff import ITEM as example
        product = next(p for p in ideas.products(self.c.conv) if p["name"] == "Straus butter")
        state = Path(self.c.conv.sdir)
        identity = cache.Identity("production", "FAKEMERCH0001")
        self.c.conv.till = SimpleNamespace(state=state, identity=identity)
        cache.write_items(state, [dict(example, id=ITEM, unit_name="", stock="-900")], NOW, identity)
        path = state / "clover/links.json"
        path.write_text(json.dumps({product["id"]: {"cloverId": ITEM}}))
        path.chmod(0o600)

        def local(low, high, by):
            self.assertEqual(by, "modifiedTime")
            return [r for r in receipts() if low <= r[by] < high]

        sales_store.sync(state, identity, SimpleNamespace(orders=local), lambda: NOW, NOW - timedelta(days=15))
        first = self.send(ASK)
        for detail in ("Straus butter", "cost unknown", "receipt and expiry dates unknown", "No price suggested"):
            self.assertIn(detail, first)
        self.assertNotIn("Try $", first)
        self.send("Straus butter cost $2 each", "memory-saved")
        self.assertNotIn("Try $", self.send(ASK))
        self.send("Straus butter received 2026-12-11", "deal-note")
        full = self.send(ASK)
        self.assertIn("Slower sales", full)
        self.assertIn("Try $2.50 each", full)
        self.assertNotIn("-900", full)
        self.assertNotIn(ITEM, full)
        self.c.now += timedelta(hours=4)
        self.assertIn("sales unknown", self.send(ASK))
        self.private()

    def test_new_delivery_supersedes_old_cost_and_expiry(self):
        product = next(p for p in ideas.products(self.c.conv) if p["name"] == "Straus butter")
        self.send("Straus butter expires Jan 1")
        self.send("Straus butter cost $3.31 each")
        self.c.now += timedelta(minutes=2)
        record = item_intake.record("later", "Example", None, None, product["id"], None,
                                    dict(best_by="2027-01-03", cost="2.16", sold_by="item"), self.c.now)
        path = Path(self.c.conv.sdir) / item_intake.STORE
        path.write_text(json.dumps(dict(record, applied_at=self.c.now.isoformat())) + "\n")
        path.chmod(0o600)
        answer = self.send(ASK)
        self.assertIn("$2.16", answer)
        self.assertNotIn("$3.31", answer)
        self.assertIn("best by Jan 3", answer)
        self.send("Straus butter best by Jan 4")
        self.assertIn("best by Jan 4", self.send(ASK))
        self.private()

    def test_genuine_zero_revenue_is_not_a_purchase(self):
        for order in (history(priceWithModifiersAndItemAndOrderDiscounts=0), history(item={}),
                      history(priceWithModifiers=None, priceWithModifiersAndItemAndOrderDiscounts=None)):
            self.assertFalse(source.activity(order, (item(),), {"a": {"cloverId": ITEM}}, NOW))


class Evidence(unittest.TestCase):
    def test_private_note_and_existing_till_request_remain_distinct(self):
        """Only the existing 'costs us' sentence should open a till preview."""
        from hass.tests.test_clover_chat_writes import TillWriteChat
        chat = TillWriteChat()
        self.addCleanup(chat.doCleanups)
        chat.setUp()
        reads = len(chat.till.seen)
        self.assertEqual(chat.say("Hass avocado cost $0.75 each"), "memory-saved")
        self.assertNotIn("Reply yes", chat.replies()[0])
        self.assertEqual(len(chat.till.seen), reads)
        self.assertFalse(chat.journal())
        for join in (", ", " and ", " or "):
            words = "Hass avocado costs us $0.90 each" + join + "milk costs us $2"
            with self.subTest(join=join), patch.object(chat.desk, "parse", wraps=chat.desk.parse) as parse:
                self.assertNotIn(chat.say(words), ("deal-note", "memory-saved", "till-draft"))
                parse.assert_any_call(words)
                self.assertNotIn("Reply yes", "\n".join(chat.replies()))
        for sentence in ("Hass avocado costs us 0.90", "Hass avocado costs us $0.95 each"):
            self.assertEqual(chat.say(sentence), "till-draft")
            self.assertIn("Reply yes", chat.replies()[0])
        self.assertTrue(all(r.method == "GET" for r in chat.till.seen))
        self.assertEqual([f.cost.pack for f in source.read(chat.conv, chat.now).values() if f.cost], ["0.75"])

    def test_no_slow_inference_from_incomplete_or_ambiguous_inputs(self):
        store = history()
        links = {"a": {"cloverId": ITEM}}
        self.assertEqual(source.activity(store, (item(),), links, NOW), {"a": (4, 1)})
        for changed in (None, store._replace(as_of=NOW - timedelta(hours=4)),
                        store._replace(span=(NOW - timedelta(days=7), NOW)),
                        store._replace(records=store.records[:4]), store._replace(records=[{}]),
                        history(unitQty=250, unitName="lb")):
            self.assertEqual(source.activity(changed, (item(),), links, NOW), {})
        for fields in ({"currency": "CAD"}, {"source": "another-source"}, {"units": "1"},
                       {"at": NOW.replace(tzinfo=None)}, {"order": None}, {"merchandise_cents": -1},
                       {"customer": "fixture-private"}):
            records = [*store.records[:-1], dict(store.records[-1], **fields)]
            with self.subTest(fields=fields):
                self.assertEqual(source.activity(store._replace(records=records), (item(),), links, NOW), {})
        duplicate = store._replace(records=[*store.records, store.records[-1]])
        self.assertEqual(source.activity(duplicate, (item(),), links, NOW), {})
        for changed in (item(hidden=True), item(available=False), item(price_type="VARIABLE")):
            self.assertEqual(source.activity(store, (changed,), links, NOW), {})
        for changed in ({}, {"b": {"sku": ITEM}}, dict(links, b=links["a"])):
            self.assertEqual(source.activity(store, (item(),), changed, NOW), {})

    def test_cost_floor_and_held_items(self):
        today = date(2026, 12, 28)
        cost = source.Cost("2.99", "1", "each", today, "owner")
        fact = source.Facts(cost, expires=today)
        for flag in (dict(hold=True), dict(recalled=True), dict(available="no"), dict(status="archived")):
            self.assertIsNone(ideas._line("Test", dict({"status": "active"}, **flag), fact, today))
        for retail in ("2.98", "2.99", "3.00", "4.00 per lb"):
            self.assertIsNone(ideas._price(cost, dict(sellingPrice=retail))[0])
        self.assertIn("$3.60 each", ideas._price(cost, dict(sellingPrice="4.00 each"))[0])
        huge = source.Cost("100000.00", "1", "each", today, "owner")
        self.assertIn("limit", ideas._price(huge, None)[1])

    def test_two_valid_names_never_select_one_for_the_other(self):
        for catalog in ([{"name": "Milk", "id": "m1"}, {"name": "Milk", "id": "m2"}],
                        [{"name": "Milk", "id": "m2"}, {"name": "Milk", "id": "m1"}]):
            self.assertEqual(ideas.subject("MILK", catalog), (None, None))
            self.assertEqual(ideas.subject("m1", catalog)[0], "m1")
            self.assertEqual(ideas.subject("Dairy milk", catalog), ("name:dairy milk", None))
