"""AVO-SPECIALS-1: weekly specials (store.specials, hass/specials.py, hass/ops/specials.py).

Ops run through editor.prepare + apply on a throwaway repo (test_store_ops.StoreRepo); the browser tests need
PLAYWRIGHT_MODULE. Run: python3 -m unittest hass.tests.test_specials -v
"""

import copy, json, os, re, subprocess, tempfile, unittest  # noqa: E401
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from hass import claims, live_policy, preview, sitegen, specials
from hass.content_model import REPO_ROOT, active_specials, load_content, shop_today, validate_store
from hass.ops import OpContext, Refused, load_registry
from hass.tests.test_store_ops import INDEX, REVERT, StoreTestCase, _req

ADD, EDIT, REMOVE, CLEAR = "specials.add", "specials.edit", "specials.remove", "specials.clear_expired"
CONTENT = load_content()
STORE = CONTENT.store
PRODUCT = CONTENT.active_products()[0]


def day(offset):
    return (shop_today() + timedelta(days=offset)).isoformat()


def special(n=1, start=-1, end=3, **extra):
    return {"id": f"sp-{n}", "title": f"Special {n}", "deal": f"{n} for $5", "start": day(start), "end": day(end), "order": n, **extra}


def problems(*items, store=STORE, ids=None):
    out = []
    validate_store(out, {**store, "specials": list(items)}, product_ids=ids or {PRODUCT["id"]})
    return out


def page(*items, today=None):
    content = copy.deepcopy(CONTENT)
    content.store["specials"] = list(items)
    return sitegen.render(content, today=today)[INDEX].decode("utf-8")


def result(repo, op, args):
    out = repo.prepare(_req((op, args)))
    return out["result"], out.get("reason")


class ModelTests(unittest.TestCase):
    def test_no_specials_is_valid_and_the_saved_page_is_unchanged(self):
        self.assertNotIn("specials", STORE)
        self.assertEqual(problems(), [])
        self.assertEqual(sitegen.main(["--check"]), 0)
        self.assertEqual(sitegen.render(CONTENT)[INDEX], (REPO_ROOT / INDEX).read_bytes())

    def test_a_good_special_and_every_optional_field(self):
        self.assertEqual(problems(special(), special(2, product=PRODUCT["id"], picture=True)), [])

    def test_end_date_is_required_and_not_before_start(self):
        no_end = {k: v for k, v in special().items() if k != "end"}
        self.assertTrue(any("missing field 'end'" in p for p in problems(no_end)))
        self.assertTrue(any("before the start date" in p for p in problems(special(start=2, end=1))))
        self.assertEqual(problems(special(start=2, end=2)), [])  # a one-day special
        self.assertTrue(any("must be a real date" in p for p in problems({**special(), "end": "2026-02-30"})))
        self.assertTrue(any("longer than 31 days" in p for p in problems(special(start=0, end=31))))

    def test_text_rules_no_html_links_contact_or_title_price(self):
        for field, bad in [("title", "<b>Sale</b>"), ("deal", "2 for <i>5</i>"), ("deal", "see www.example.com"),
                           ("deal", "visit shop.com now"), ("deal", "Visit example.dev for details"), ("title", "Visit example.edu for details"), ("deal", "http://x.org"), ("deal", "mail me@shack.example"),
                           ("deal", "call 805 555 0123"), ("deal", "call 8055550123"), ("title", "Eggs $3"),
                           ("title", "!!"), ("deal", "a" * 61), ("title", "a" * 61), ("title", "Two\nlines"),
                           ("deal", "&lt;b&gt;"), ("title", " padded"), ("deal", "x {{y}} z")]:
            with self.subTest(field=field, bad=bad):
                self.assertTrue(problems({**special(), field: bad}), (field, bad))
        for good in ("2 for $5", "Free sample Saturday", "$3.50 a bunch", "Buy 2, get 1 free", "Salt & pepper deal"):
            self.assertEqual(problems({**special(), "deal": good}), [], good)
        self.assertEqual(problems({**special(), "deal": "a" * 60, "title": "b" * 60}), [])

    def test_product_must_exist_and_picture_needs_a_product(self):
        self.assertTrue(any("not a product" in p for p in problems(special(product="no-such-thing"))))
        self.assertTrue(any("picture" in p for p in problems(special(picture=True))))
        self.assertTrue(any("picture" in p for p in problems(special(product=PRODUCT["id"], picture=False))))

    def test_shape_unknown_fields_ids_and_order(self):
        for bad in ({**special(), "price": 5}, {**special(), "id": "Bad Id"}, {**special(), "order": 100},
                    {**special(), "order": "1"}, {**special(), "order": True}, "text", None):
            with self.subTest(bad=bad):
                self.assertTrue(problems(bad))
        self.assertTrue(any("duplicate id" in p for p in problems(special(), special())))
        self.assertTrue(validate_problems_for("nope"))

    def test_at_most_six_active_at_once_and_expired_do_not_count(self):
        six = [special(n) for n in range(1, 7)]
        self.assertEqual(problems(*six), [])
        self.assertTrue(any("more than 6" in p for p in problems(*six, special(7))))
        old = [special(n, start=-10, end=-5) for n in range(7, 12)]
        self.assertEqual(problems(*six, *old), [])  # expired ones are kept without trouble
        later = special(7, start=10, end=12)  # starts after the six end: never more than six at once
        self.assertEqual(problems(*[special(n, end=3) for n in range(1, 7)], later), [])
        self.assertTrue(any("more than 6" in p for p in problems(*six, special(7, start=2, end=6))))  # overlaps from day 2
        self.assertTrue(any("at most 20" in p for p in problems(*[special(n, start=-40, end=-39) for n in range(21)])))

    def test_active_rule_edges_and_pacific_midnight(self):
        sp = {**special(), "start": "2026-11-10", "end": "2026-11-12"}
        store = {"specials": [sp]}
        for d, shown in ((date(2026, 11, 9), 0), (date(2026, 11, 10), 1), (date(2026, 11, 12), 1), (date(2026, 11, 13), 0)):
            self.assertEqual(len(active_specials(store, d)), shown, d)
        # 23:30 PST on the 12th is 07:30Z on the 13th: still the last day; 00:30 PST on the 13th is gone
        for utc, shown in ((datetime(2026, 11, 13, 7, 30, tzinfo=timezone.utc), 1), (datetime(2026, 11, 13, 8, 30, tzinfo=timezone.utc), 0)):
            self.assertEqual(len(active_specials(store, shop_today(utc))), shown, utc)
        # PDT: 23:30 PDT on 4 July is 06:30Z on the 5th
        store = {"specials": [{**sp, "start": "2026-07-01", "end": "2026-07-04"}]}
        self.assertEqual(len(active_specials(store, shop_today(datetime(2026, 7, 5, 6, 30, tzinfo=timezone.utc)))), 1)
        self.assertEqual(len(active_specials(store, shop_today(datetime(2026, 7, 5, 7, 30, tzinfo=timezone.utc)))), 0)


def validate_problems_for(value):
    out = []
    validate_store(out, {**STORE, "specials": value})
    return out


def dated_special(n=1, *, start, end):
    return {**special(n), "start": start, "end": end}


class CalendarConsistencyTests(unittest.TestCase):
    def test_change_days_future_date_max_has_no_candidates(self):
        item = dated_special(start="9999-12-31", end="9999-12-31")
        self.assertEqual(problems(item), [])
        store = {**STORE, "specials": [item]}
        before = copy.deepcopy(store)
        self.assertEqual(specials.change_days(store, date(2026, 11, 9)), [])
        self.assertEqual(store, before)

    def test_change_days_date_max_today_and_prior_day(self):
        for start, expected in (("9999-12-31", []), ("9999-12-30", [date(9999, 12, 30)])):
            with self.subTest(start=start):
                store = {"specials": [dated_special(start=start, end="9999-12-31")]}
                before = copy.deepcopy(store)
                self.assertEqual(specials.change_days(store, date.max), expected)
                self.assertEqual(store, before)

    def test_change_days_calendar_min_and_ordinary_boundaries(self):
        cases = [
            ([dated_special(start="0001-01-01", end="0001-01-01")], date.min, []),
            ([dated_special(start="0001-01-01", end="0001-01-01")], date(1, 1, 3),
             [date.min, date(1, 1, 2)]),
            ([dated_special(start="2026-11-01", end="2026-11-03")], date(2026, 11, 9),
             [date(2026, 11, d) for d in (1, 2, 3, 4)]),
            ([dated_special(start="2026-11-08", end="2026-11-09")], date(2026, 11, 9),
             [date(2026, 11, 8)]),
            ([dated_special(start="2026-11-09", end="2026-11-10")], date(2026, 11, 9), []),
            ([dated_special(start="2026-11-03", end="2026-11-04"),
              dated_special(2, start="2026-11-01", end="2026-11-03")], date(2026, 11, 9),
             [date(2026, 11, d) for d in (1, 2, 3, 4, 5)]),
        ]
        for items, today, expected in cases:
            with self.subTest(items=items, today=today):
                store = {"specials": items}
                before = copy.deepcopy(store)
                self.assertEqual(specials.change_days(store, today), expected)
                self.assertEqual(store, before)

    def check_tree(self, damage=None):
        from unittest import mock
        from hass import notice

        content = copy.deepcopy(CONTENT)
        content.store["specials"] = [dated_special(start="9999-12-31", end="9999-12-31")]
        before_content = copy.deepcopy(content)
        today = date(2026, 11, 9)
        generated = sitegen.render(content, today=today)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "hass/content").mkdir(parents=True)
            (root / "hass/templates").symlink_to(REPO_ROOT / "hass/templates", target_is_directory=True)
            saved_store = root / "hass/content/store.json"
            saved_store.write_text(json.dumps(content.store), encoding="utf-8")
            store_bytes = saved_store.read_bytes()
            for rel, data in generated.items():
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            target = root / INDEX
            if damage == "changed":
                target.write_bytes(target.read_bytes() + b" ")
            elif damage == "missing":
                target.unlink()
            elif damage == "symlink":
                referent = root / "synthetic-index.html"
                referent.write_bytes(target.read_bytes())
                target.unlink()
                target.symlink_to(referent)
            before_files = {rel: (root / rel).read_bytes() for rel in generated if (root / rel).exists()}
            with mock.patch.object(sitegen, "shop_today", return_value=today):
                stale = notice.stale_paths(content, root)
            self.assertEqual(stale, [INDEX] if damage else [])
            self.assertEqual(saved_store.read_bytes(), store_bytes)
            self.assertEqual(content, before_content)
            for rel, data in before_files.items():
                self.assertEqual((root / rel).read_bytes(), data)
            if damage == "missing":
                self.assertFalse(target.exists())
            elif damage == "symlink":
                self.assertTrue(target.is_symlink())

    def test_stale_paths_consistent_tree_with_far_future_special(self):
        self.check_tree()

    def test_stale_paths_far_future_special_keeps_drift_visible(self):
        for damage in ("changed", "missing", "symlink"):
            with self.subTest(damage=damage):
                self.check_tree(damage)


class RenderTests(unittest.TestCase):
    def test_zero_active_renders_nothing_at_all(self):
        for items in ((), (special(end=-1, start=-5),), (special(start=2, end=4),)):
            text = page(*items)
            self.assertEqual(text.encode(), (REPO_ROOT / INDEX).read_bytes(), items)
            for word in ("weekly-specials", "specials-heading", "This week", "SPECIALS_JS", "data-end"):
                self.assertNotIn(word, text)

    def test_one_special_section_sits_at_the_top_of_the_page_with_its_script(self):
        text = page(special(1, deal="2 for $5", title="Fresh strawberries"))
        self.assertEqual(text.count('class="weekly-specials"'), 1)
        self.assertEqual(text.count("This week’s specials"), 1)
        self.assertLess(text.index("weekly-specials"), text.index('class="hero"'))
        self.assertEqual(text.count(specials.SPECIALS_JS + "</body>"), 1)
        self.assertIn('<p class="special-deal">2 for $5</p>', text)
        self.assertEqual(text.count("<li data-start="), 1)
        self.assertIn("<h3>Fresh strawberries</h3>", text)
        self.assertIn(f'data-start="{day(-1)}" data-end="{day(3)}"', text)

    def test_deal_line_is_shown_exactly_as_typed_and_escaped(self):
        text = page({**special(), "deal": "2 for $5 & Free sample Saturday", "title": "Fish & chips"})
        self.assertIn('<p class="special-deal">2 for $5 &amp; Free sample Saturday</p>', text)
        self.assertIn("<h3>Fish &amp; chips</h3>", text)

    def test_six_specials_in_order_and_sort_ties_by_title(self):
        items = [special(n, order=10 - n) for n in range(1, 7)]
        text = page(*items)
        self.assertEqual(text.count("<li data-start="), 6)
        self.assertEqual(re.findall(r"<h3>(Special \d)</h3>", text), [f"Special {n}" for n in range(6, 0, -1)])

    def test_expired_special_never_renders_even_if_left_in_the_file(self):
        text = page(special(1, start=-9, end=-1), special(2))
        self.assertNotIn("Special 1", text)
        self.assertIn("Special 2", text)

    def test_end_day_shows_and_next_day_is_gone_in_the_generated_page(self):
        sp = {**special(), "start": "2026-11-10", "end": "2026-11-12"}
        self.assertIn("Special 1", page(sp, today=date(2026, 11, 12)))
        self.assertNotIn("weekly-specials", page(sp, today=date(2026, 11, 13)))
        self.assertNotIn("weekly-specials", page(sp, today=date(2026, 11, 9)))

    def test_picture_reuse_uses_the_products_own_picture_only_when_active(self):
        text = page(special(product=PRODUCT["id"], picture=True))
        self.assertIn(f'<img class="special-image" src="{PRODUCT["image"]}"', text)
        self.assertIn(f'href="?item={PRODUCT["id"]}#market"', text)
        self.assertNotIn("special-image", page(special(product=PRODUCT["id"])))  # linked, no picture asked for
        content = copy.deepcopy(CONTENT)
        content.products = [dict(p, status="hidden") if p["id"] == PRODUCT["id"] else p for p in content.products]
        content.store["specials"] = [special(product=PRODUCT["id"], picture=True)]
        hidden = sitegen.render(content)[INDEX].decode()
        self.assertNotIn("special-image", hidden)
        self.assertNotIn("?item=", hidden.split('class="hero"')[0])
        self.assertIn("Special 1", hidden)

    def test_no_price_field_and_no_price_outside_the_deal_line(self):
        text = page(special(deal="Free sample Saturday"))
        section = text[text.index("weekly-specials"):text.index('class="hero"')]
        self.assertNotIn("$", section)
        before = (REPO_ROOT / INDEX).read_text("utf-8")
        self.assertNotRegex(before, r"\$\s?\d")  # the site shows no prices today

    def test_publish_includes_the_section_and_script(self):
        content = copy.deepcopy(CONTENT)
        content.store["specials"] = [special(product=PRODUCT["id"], picture=True)]
        files = sitegen.publish_files(content, REPO_ROOT)
        self.assertIn(b"weekly-specials", files["index.html"])
        self.assertIn(PRODUCT["image"], files)
        self.assertNotIn(b"weekly-specials", files["hike/index.html"])

    def test_preview_target_lists_what_the_page_shows_today(self):
        record = {"collection": "store", "key": "store", "before": dict(STORE),
                  "after": {**STORE, "specials": [special(1), special(2, start=-9, end=-5)]}}
        self.assertEqual(preview.target_for(record)["specials"], [{"title": "Special 1", "deal": "1 for $5"}])
        same = {**record, "before": record["after"]}
        self.assertNotIn("specials", preview.target_for(same))

    def test_claims_and_live_policy_see_the_words(self):
        draft = {"ops": [{"op": ADD, "args": {}}], "records": [{"collection": "store", "key": "store", "before": dict(STORE),
                 "after": {**STORE, "specials": [special(title="Organic eggs", deal="Free sample Saturday")]}}]}
        hits = claims.unstated(draft, "add a special", {})
        self.assertTrue(any("specials.sp-1.title" in where for where, _ in hits), hits)
        self.assertEqual(claims.unstated(draft, "add a special: Organic eggs, free sample Saturday", {}), [])
        priced = {"ops": [{"op": ADD, "args": {}}], "records": [{"collection": "store", "key": "store", "before": dict(STORE),
                  "after": {**STORE, "specials": [special()]}}]}
        self.assertIn("protected sentences: prices", live_policy.check(priced))  # no matching typed operation


class OwnerOffers(unittest.TestCase):
    from hass.tests.test_simple_brain import Simple as _Owner
    chat, say, waiting = _Owner.chat, _Owner.say, _Owner.waiting

    def test_whole_owner_offer_approval_expiry_and_undo(self):
        chat, brain = self.chat()
        chat.now += timedelta(days=1)  # Monday
        chat.conv.settings["liveSite"] = "fixture.example.invalid"
        page = chat.kit.wt / INDEX
        before = page.read_bytes()
        result, replies = self.say(chat, "strawberries 2 for 7 through Sunday")
        self.assertEqual(result, "proposed", replies)
        card, = self.waiting(chat)
        for phrase in ("strawberries", "2 for 7", "2026-11-15", "yes " + card["code"]):
            self.assertIn(phrase, " ".join(replies))
        self.assertEqual(page.read_bytes(), before)
        self.say(chat, "yes " + card["code"])
        self.assertIn('<p class="special-deal">2 for 7</p>', page.read_text())
        self.assertIn('Through <time datetime="2026-11-15">', page.read_text())
        store = json.loads((chat.kit.wt / "hass/content/store.json").read_text())
        self.assertEqual(len(active_specials(store, date(2026, 11, 15))), 1)
        self.assertFalse(active_specials(store, date(2026, 11, 16)))
        self.say(chat, "undo")
        self.say(chat, "yes " + chat.drafts()[-1]["code"])
        self.assertEqual(page.read_bytes(), before)
        self.assertFalse(brain.calls)

    def test_no_invented_price_end_or_second_deal(self):
        chat, brain = self.chat()
        for text in ("plums 2 for $5 and pears 3 for $8 until Sunday", "pears 2 for 7 through yesterday",
                     "I paid $3 for these. Special pears $4 through Sunday", "pears 2 for 7 through 2026-01-01",
                     "pears 2 for 7"):
            disposition, said = self.say(chat, text)
            self.assertEqual(disposition, "question", (text, said))
            self.assertFalse(self.waiting(chat))
        self.assertIn("last day", said[0])
        self.assertEqual(self.say(chat, "Saturday")[0], "proposed")
        self.assertIn("2 for 7", self.waiting(chat)[0]["ops_json"])
        self.assertFalse(brain.calls)

    def test_one_price_is_bound_to_the_frozen_deal_only(self):
        from hass import weekly
        chat, _ = self.chat()
        text = "Weekly deal: pears $3.50 each until Nov 14"
        result, said = self.say(chat, text)
        self.assertEqual(result, "proposed", said)
        card, = self.waiting(chat)
        draft = chat.conv.editor.show(card["change_id"])["draft"]
        self.assertEqual(live_policy.check(draft), [])
        self.assertIn("$3.50 each", " ".join(said))
        self.assertTrue(weekly.as_typed(draft["ops"], text, date(2026, 11, 8)))
        self.assertFalse(weekly.as_typed(draft["ops"], text.replace("3.50", "4.50"), date(2026, 11, 8)))
        record, = draft["records"]
        sp, = record["after"]["specials"]
        for key, value in (("deal", "$5.50 each"), ("title", "Organic pears"), ("end", "2026-11-13")):
            with self.subTest(key=key):
                record["after"]["specials"] = [{**sp, key: value}]
                self.assertTrue(live_policy.check(draft))
        record["after"]["specials"] = [sp]
        record["after"]["intro"] = "Prices start at $4."
        self.assertTrue(live_policy.check(draft))

    def test_purchase_and_missing_evidence_cannot_be_used_as_offers(self):
        from hass.simple.executors import store_special
        from hass import weekly
        today = date(2026, 12, 28)
        fields = {"title": "milk", "action": "add", "deal": "2 for $7", "end": "2027-01-03"}
        for said in ("", "Got milk 2 for $7 through Sunday", "milk 2 for $9 through Sunday",
                     "milk 2 for $7", "milk 2 for $7 through Sunday, my cost is private"):
            self.assertNotIn("ops", store_special(fields, {"said": said, "today": today}))
        words = "milk 2 for $7 through Sunday"
        self.assertEqual(weekly.read(words, today), fields)
        self.assertIsNone(weekly.read("New listing. Bought 50 for $2 each. Sell for $4 each.", today))
        self.assertEqual(weekly.read("milk 2 for $7 each", today), weekly.ASK_ONE)
        self.assertEqual(weekly.read("Bought 50 for $2 each. Deal milk $4 through Sunday", today),
                         weekly.ASK_ONE)
        self.assertIn("reply", store_special({**fields, "end": None}, {"said": words, "today": today}))
        self.assertIn("reply", weekly.product("milk", [{"name": "Milk", "status": "held"}]))
        for variant in ("Whole milk", "Half gallon milk", "Organic whole milk"):
            self.assertIsNone(weekly.product("milk", [{"id": "milk", "name": variant, "status": "active"}]))
        products = [{"id": "milk", "name": "Whole milk", "status": "active"},
                    {"id": "other", "name": "Tall whole milk", "status": "active"}]
        for items in (products, products[::-1]):
            self.assertEqual(weekly.product("whole milk", items), {"product": "milk", "picture": True})
            self.assertIsNone(weekly.product("milk", items))

    def test_remove_one_and_clear_expired_owner_offers(self):
        chat, brain = self.chat()
        chat.conv.settings["liveSite"] = "fixture.example.invalid"
        saved = chat.kit.wt / "hass/content/store.json"
        original = json.loads(saved.read_text())
        def item(n, end, deal):
            return dict(id=f"case-{n}", title=("Cherries", "Oranges", "Pears")[n], order=n,
                        start="2026-11-01", end=end, deal=deal)
        expired = item(0, "2026-11-07", "2 for $5")
        plain = item(1, "2026-11-06", "Free sample")
        live = item(2, "2026-11-08", "$3 each")
        rows = [expired, live, plain]
        self.seed(chat, original, rows)
        for words, left in (("clear expired deals", [live]), ("remove the Pears deal", [expired, plain])):
            disposition, replies = self.say(chat, words)
            self.assertEqual(disposition, "proposed", replies)
            card, = self.waiting(chat)
            draft = chat.conv.editor.show(card["change_id"])["draft"]
            self.assertEqual(live_policy.check(draft), [])
            for row in rows:
                if row not in left:
                    self.assertIn(row["deal"], " ".join(replies))
            self.assertEqual(json.loads(saved.read_text())["specials"], rows)
            wrong = copy.deepcopy(draft)
            wrong["ops"][0]["args"] = {"id": "other"}
            self.assertTrue(live_policy.check(wrong))
            if words.startswith("clear"):
                for bad in ([], [live, plain], [expired, live], [dict(live, deal="$8")]):
                    changed = copy.deepcopy(draft)
                    changed["records"][0]["after"]["specials"] = bad
                    self.assertTrue(live_policy.check(changed))
            self.say(chat, "yes " + card["code"])
            self.assertEqual(json.loads(saved.read_text()).get("specials"), left)
            self.say(chat, "undo")
            self.say(chat, "yes " + chat.drafts()[-1]["code"])
            self.assertEqual(json.loads(saved.read_text())["specials"], rows)
        self.assertFalse(brain.calls)

    def seed(self, chat, original, rows):
        from hass.tests.test_editor import git
        saved = chat.kit.wt / "hass/content/store.json"
        saved.write_text(json.dumps({**original, "specials": rows}, ensure_ascii=False, indent=2) + "\n")
        content = load_content(chat.kit.wt / "hass/content")
        (chat.kit.wt / INDEX).write_bytes(sitegen.render(content, today=shop_today(chat.now))[INDEX])
        git(chat.kit.wt, "commit", "-qam", "Fixture specials")

    def test_twenty_finished_offers_leave_room_for_next_week(self):
        chat, _ = self.chat()
        chat.conv.settings["liveSite"] = "fixture.example.invalid"
        saved = chat.kit.wt / "hass/content/store.json"
        rows = [dict(id=f"old-{n}", title=f"Fruit {n}", order=n, start="2026-11-01", end="2026-11-05",
                     deal="2 for $5" if n % 2 else "Free sample") for n in range(20)]
        self.seed(chat, json.loads(saved.read_text()), rows)
        status, replies = self.say(chat, "milk 2 for 7 through Friday")
        self.assertEqual(status, "proposed", replies)
        card, = self.waiting(chat)
        self.assertIn("2 for 7", " ".join(replies))
        self.assertIn("Fruit 19", " ".join(replies))
        self.assertFalse(any(k in card["ops_json"] for k in ('"product"', '"picture"')))
        self.say(chat, "yes " + card["code"])
        new, = json.loads(saved.read_text())["specials"]
        self.assertEqual(new["deal"], "2 for 7")
        self.say(chat, "undo")
        self.say(chat, "yes " + chat.drafts()[-1]["code"])
        self.assertEqual(json.loads(saved.read_text())["specials"], rows)

    def test_rollover_is_not_an_operation_argument_and_cannot_drop_today(self):
        from hass import weekly
        args = dict(title="milk", deal="2 for 7", end="2026-11-10")
        self.assertNotIn("clearExpired", load_registry()["specials.add"].args)
        old = [dict(id=f"previous-{n}", order=n, title=f"Fruit {n}", deal="2 for 5",
                    start="2026-11-01", end="2026-11-08" if n == 1 else "2026-11-07") for n in range(20)]
        offer = dict(args, id="milk", order=2, start="2026-11-08")
        ops = [{"op": "specials.add", "args": args}]
        def screen(before, after):
            return weekly.screen(before, after, ops, False, "2026-11-08T17:00:00+00:00")
        screen(old, [old[1], offer])
        screen(old[:-1], [*old[:-1], offer])
        for before, after in ((old, [offer]), (old[:-1], [old[1], offer])):
            with self.assertRaises(ValueError):
                screen(before, after)

    @unittest.skipUnless(os.environ.get("PLAYWRIGHT_MODULE"), "requires installed browser")
    def test_preview_on_the_new_opening_reads_the_offer_and_last_day(self):
        chat, _ = self.chat()
        self.say(chat, "strawberries 2 for 7 through Friday")
        card, = self.waiting(chat)
        rendered = chat.conv.editor.render_draft(card["change_id"])
        record = rendered["records"][0]
        target = preview.target_for(record, today=shop_today(chat.now))
        self.assertEqual(target.get("specialDays"), ["2026-11-13"])
        mixed = {**record, "after": {**record["after"], "intro": "Another introduction."}}
        self.assertNotIn("specialDays", preview.target_for(mixed, today=shop_today(chat.now)))
        original = rendered["files"][INDEX]
        opening = b'<section class="welcome-hero"><h1>Shop opening</h1></section>'
        files = {**rendered["files"], INDEX: re.sub(rb'<section class="hero".*?</section>', opening, original, count=1, flags=re.S)}
        self.assertIn(b'class="welcome-hero"', files[INDEX])
        # The editor fixture has no stylesheet. Use the actual site's tracked assets under the draft overlay.
        run = preview.Previewer(REPO_ROOT).capture
        out = chat.kit.repo.state / "private.png"
        result = run(files, target, out)
        self.assertTrue(result["ok"], result)
        for key in ("specialsShown", "specialDates", "specialPictures", "noPosts", "noHorizontalOverflow"):
            self.assertTrue(result["checks"][key] and result["checks"]["desktop:" + key])
        for change, check in (({**target, "specialDays": ["2026-11-12"]}, "specialDates"),
                              ({**target, "specials": [{"title": "strawberries", "deal": "2 for 8"}]}, "specialsShown")):
            result = run(files, change, out, viewports=("phone",))
            self.assertFalse(result["ok"])
            self.assertFalse(result["checks"][check])
        empty = preview.target_for({**record, "before": record["after"], "after": record["before"]}, today=shop_today(chat.now))
        self.assertEqual(empty["specialDays"], [])
        self.assertFalse(run(files, empty, out, viewports=("phone",))["ok"])
        self.assertTrue(run({}, empty, out, viewports=("phone",))["ok"])


class OpTests(StoreTestCase):
    def test_add_edit_remove_and_undo_round_trip_returns_the_identical_page(self):
        repo = self.repo()
        original, store = repo.read(INDEX), repo.store()
        added = repo.run((ADD, {"title": "Fresh strawberries", "deal": "2 for $5", "end": day(3)}))
        self.assertEqual(repo.store()["specials"], [{"id": "fresh-strawberries", "title": "Fresh strawberries", "deal": "2 for $5",
                                                    "start": day(0), "end": day(3), "order": 0}])
        self.assertIn('<p class="special-deal">2 for $5</p>', repo.text(INDEX))
        edited = repo.run((EDIT, {"id": "fresh-strawberries", "deal": "3 for $10", "end": day(4)}))
        self.assertIn('<p class="special-deal">3 for $10</p>', repo.text(INDEX))
        self.assertEqual(repo.store()["specials"][0]["end"], day(4))
        repo.run((REVERT, {"changeId": edited["change_id"]}))  # undo the edit: the add is back
        self.assertEqual(repo.store()["specials"][0]["deal"], "2 for $5")
        self.assertIn('<p class="special-deal">2 for $5</p>', repo.text(INDEX))
        repo.run((REVERT, {"changeId": added["change_id"]}))  # undo the add: the saved files are as they started
        self.assertEqual((repo.store(), repo.read(INDEX), repo.status()), (store, original, ""))

    def test_remove_then_undo_and_unknown_id(self):
        repo = self.repo()
        repo.run((ADD, {"title": "Honey sticks", "deal": "Buy 2, get 1 free", "end": day(2)}))
        self.assertEqual(result(repo, REMOVE, {"id": "nope"}), ("refused", "there is no special nope"))
        removed = repo.run((REMOVE, {"id": "honey-sticks"}))
        self.assertNotIn("specials", repo.store())
        self.assertNotIn("weekly-specials", repo.text(INDEX))
        repo.run((REVERT, {"changeId": removed["change_id"]}))
        self.assertEqual(repo.store()["specials"][0]["id"], "honey-sticks")

    def test_clear_expired_removes_only_finished_ones_and_undo_brings_them_back(self):
        repo = self.repo()
        repo.run((ADD, {"title": "Live one", "deal": "Free sample", "end": day(2)}))
        content_store = repo.store()
        content_store["specials"].insert(0, special(9, start=-9, end=-2))  # an old one nobody removed
        (repo.wt / "hass/content/store.json").write_text(json.dumps(content_store, ensure_ascii=False, indent=2) + "\n")
        from hass.tests.test_editor import git
        git(repo.wt, "commit", "-qam", "an old special")
        cleared = repo.run((CLEAR, {}))
        self.assertEqual([s["id"] for s in repo.store()["specials"]], ["live-one"])
        self.assertEqual(result(repo, CLEAR, {}), ("refused", "there are no finished specials to clear"))
        repo.run((REVERT, {"changeId": cleared["change_id"]}))
        self.assertEqual([s["id"] for s in repo.store()["specials"]], ["sp-9", "live-one"])

    def test_clear_expired_with_nothing_saved_is_refused(self):
        self.assertEqual(result(self.repo(), CLEAR, {}), ("refused", "there are no finished specials to clear"))

    def test_add_refusals_leave_no_draft(self):
        repo = self.repo()
        head = repo.head()
        cases = [({"title": "Eggs", "deal": "2 for $5", "end": day(-1)}, "the last day"),
                 ({"title": "Eggs", "deal": "2 for $5", "start": day(3), "end": day(1)}, "is before the first day"),
                 ({"title": "Eggs", "deal": "2 for $5", "end": day(40)}, "runs at most 31 days"),
                 ({"title": "Eggs", "deal": "2 for $5", "end": day(1), "picture": True}, "name the product too"),
                 ({"title": "Eggs", "deal": "2 for $5", "end": day(1), "product": "no-such-thing"}, "is not a product"),
                 ({"title": "Eggs", "deal": "2 for $5", "end": day(1), "order": 100}, "the order is 0 to 99"),
]
        for args, why in cases:
            with self.subTest(why=why):
                outcome, reason = result(repo, ADD, args)
                self.assertIn(outcome, ("refused", "not_found", "invalid"))
                self.assertIn(why, reason or "")
        for args in ({"title": "<b>Eggs</b>", "deal": "x y z", "end": day(1)}, {"title": "Eggs $3", "deal": "2 for $5", "end": day(1)},
                     {"title": "Eggs", "deal": "2 for <b>5</b>", "end": day(1)}, {"title": "Eggs", "deal": "see www.eggs.com", "end": day(1)}):
            self.assertEqual(result(repo, ADD, args)[0], "invalid", args)
        self.assertEqual(result(repo, ADD, {"title": "Eggs", "deal": "2 for $5"})[0], "needs-details")  # the end date is required
        self.assertEqual((repo.head(), repo.drafts(), repo.status()), (head, [], ""))

    def test_seventh_overlapping_special_is_refused_but_a_later_one_is_fine(self):
        repo = self.repo()
        for n in range(6):
            repo.run((ADD, {"title": f"Deal number {n}", "deal": "Free sample", "end": day(3)}))
        outcome, reason = result(repo, ADD, {"title": "One too many", "deal": "Free sample", "end": day(3)})
        self.assertEqual(outcome, "refused")
        self.assertIn("at most 6 specials can show at once", reason)
        repo.run((ADD, {"title": "After the rest", "deal": "Free sample", "start": day(4), "end": day(6)}))
        self.assertEqual(len(repo.store()["specials"]), 7)

    def test_duplicate_title_edit_to_the_past_and_noop_edit_are_refused(self):
        repo = self.repo()
        repo.run((ADD, {"title": "Honey sticks", "deal": "Free sample", "end": day(2)}))
        self.assertIn("already a special called", result(repo, ADD, {"title": "honey  sticks", "deal": "x y z", "end": day(2)})[1])
        self.assertIn("already past", result(repo, EDIT, {"id": "honey-sticks", "end": day(-1)})[1])
        self.assertEqual(result(repo, EDIT, {"id": "honey-sticks", "deal": "Free  sample"}), ("refused", "that special already says that"))
        self.assertEqual(result(repo, EDIT, {"id": "honey-sticks"})[0], "needs-details")

    def test_product_link_picture_and_clear_product(self):
        repo = self.repo()
        repo.run((ADD, {"title": "Tasting", "deal": "Free sample", "end": day(2), "product": PRODUCT["id"], "picture": True}))
        self.assertIn("special-image", repo.text(INDEX))
        repo.run((EDIT, {"id": "tasting", "picture": False}))
        self.assertNotIn("special-image", repo.text(INDEX))
        self.assertIn(f'?item={PRODUCT["id"]}', repo.text(INDEX))
        repo.run((EDIT, {"id": "tasting", "clearProduct": True}))
        self.assertNotIn("product", repo.store()["specials"][0])

    def test_pacific_midnight_boundary_for_add(self):
        apply, content = load_registry()[ADD].apply, load_content()
        end = "2026-11-26"
        at = lambda utc: apply(content, {"title": "Pie day", "deal": "Free slice", "end": end}, OpContext(utc, REPO_ROOT, {}))  # noqa: E731
        self.assertNotIsInstance(at(datetime(2026, 11, 27, 7, 30, tzinfo=timezone.utc)), Refused)  # 23:30 PST on the 26th
        self.assertEqual(at(datetime(2026, 11, 27, 8, 30, tzinfo=timezone.utc)), Refused("the last day 2026-11-26 is already past"))

    def test_the_page_consistency_check_survives_the_last_day_passing(self):
        from unittest import mock
        repo = self.repo()
        repo.run((ADD, {"title": "Fresh strawberries", "deal": "2 for $5", "end": day(0)}))
        before = repo.read(INDEX)
        with mock.patch.object(sitegen, "shop_today", return_value=shop_today() + timedelta(days=1)):
            self.assertEqual(sitegen.main(["--check", "--repo", str(repo.wt)]), 0)  # the exact pre-expiry page is accepted
            (repo.wt / INDEX).write_bytes(before.replace(b"2 for $5", b"9 for $9"))
            self.assertEqual(sitegen.main(["--check", "--repo", str(repo.wt)]), 1)  # real drift is not
        self.assertNotIn(b"Fresh strawberries", sitegen.render(load_content(repo.wt / "hass/content"),
                         repo.wt / "hass/templates", today=shop_today() + timedelta(days=1))[INDEX])

    def test_ops_layer_names(self):
        self.assertTrue({ADD, EDIT, REMOVE, CLEAR} <= set(load_registry()))


@unittest.skipUnless(os.environ.get("PLAYWRIGHT_MODULE"), "PLAYWRIGHT_MODULE is not set")
class BrowserTests(unittest.TestCase):
    def test_script_hides_a_card_after_its_last_day_and_the_section_with_it(self):
        out = subprocess.run(["node", str(Path(__file__).with_name("specials_expiry.cjs"))], input="<script>" + (REPO_ROOT / "storefront-mockup/specials.js").read_text("utf-8") + "</script>",
                             text=True, capture_output=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        print(out.stdout.strip())

    def test_full_page_shows_the_section_on_a_phone_and_hides_it_once_expired(self):
        from hass.preview import VIEWPORTS  # noqa: F401
        shot = os.environ.get("SPECIALS_SCREENSHOT_DIR")
        out = subprocess.run(["node", str(Path(__file__).with_name("specials_page.cjs"))],
                             input=json.dumps({"html": page(special(1, product=PRODUCT["id"], picture=True), special(2, title="Sample Saturday", deal="Free sample Saturday")),
                                               "root": str(REPO_ROOT / "storefront-mockup"), "shots": shot, "today": day(0)}),
                             text=True, capture_output=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        print(out.stdout.strip())


if __name__ == "__main__":
    unittest.main()
