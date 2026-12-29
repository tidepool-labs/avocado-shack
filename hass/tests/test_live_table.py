"""HASS-LIVE-PLAN-1: the live table (which chat changes may reach the website) on real operations and real content.

Real production ops prepared on a throwaway writer repo (hass.tests.test_editor.WriterRepo), then judged by hass.live_policy.
A change outside the table is refused in plain words and kept as a private proposal (one backlog row), never applied.
Run: python3 -m unittest hass.tests.test_live_table -v
"""
import json
import unittest
from datetime import datetime, timezone

from hass import conversation as conv, editor, live_policy as policy, voice
from hass.ops import load_registry
from hass.tests import fixture_ops
from hass.tests.test_conversation import CHAT, OWNER, SETTINGS, ConversationTestCase, _ops
from hass.tests.test_editor import WriterRepo
from hass.tests.test_live_policy import edit
from hass.tests.test_set_photo import ALT, FIXTURES, PhotoRepo

NOW = datetime(2026, 11, 8, 18, 0, tzinfo=timezone.utc)
SITE = "fixture.example.invalid"
PRODUCT = "photo-product-001"
PENDING_UNLISTED = {"product.set_restock"}  # in the registry, in neither table: refused like any unlisted op
# AGE-899 (G, 2026-12-05): the built website skills (hours, notice, banner, Questions, pages, home, story, makers), each with
# the exact arguments it may carry live (every argument the op takes: a missing one would leave the skill unusable from chat).
AGE_899 = {
    "store.add_newsletter": {"date", "paragraphs"},
    "store.set_hours": {"hours"}, "store.set_notice": {"text", "until", "from"}, "store.clear_notice": set(),
    "store.set_banner": {"text", "start", "end", "link"}, "store.clear_banner": set(),
    "store.set_faq": {"question", "answer"}, "store.remove_faq": {"question"},
    "store.set_page": {"page", "title", "intro", "paragraphs"}, "store.hide_page": {"page"},
    "store.set_headline": {"first", "second"}, "store.set_intro": {"text"}, "store.set_story": {"text"},
    "store.set_sections": {"order", "hidden"}, "store.reset_sections": set(),
    "store.set_home_image": {"photo", "imageAlt"}, "store.clear_home_image": set(),
    "maker.hide": {"key", "withProducts"}, "maker.restore": {"key"},
}


def op(opname, /, **args): return {"op": opname, "args": args}


class TableShape(unittest.TestCase):
    def test_every_real_operation_is_classified(self):
        """A new op fails this test until someone decides live or private for it (never silently live)."""
        names = set(load_registry())
        # AV1109-03: product.set_restock is pending an operator listing decision; until then it is refused as unlisted.
        self.assertEqual(names - set(policy.LIVE) - set(policy.PRIVATE), PENDING_UNLISTED)
        self.assertEqual(set(policy.LIVE) & set(policy.PRIVATE), set())
        self.assertEqual(set(policy.LIVE) - names, set())
        self.assertEqual(set(policy.PRIVATE) - names, set())

    def test_the_table_is_exactly_what_g_approved(self):
        self.assertEqual(sorted(policy.LIVE), sorted([
            "product.hide", "product.restore", "product.edit", "product.set_availability", "product.clear_availability",
            "store.confirm_selection", "specials.add", "specials.edit", "specials.remove", "specials.clear_expired",
            "hike.create", "hike.update", "hike.cancel", "maker.edit", "history.revert",
            "product.add", "maker.add", "product.set_photo",  # HASS-LIVE-ADD-1 (G, 2026-11-09); HASS-LIVE-ADD-2: a picture
            *AGE_899]))
        for name in ("store.set_phone", "store.clear_phone", "store.set_address", "club.set_intro", "hike.samples",
                     "product.set_availability_all", "route.add", "route.edit"):  # contact, trail and bulk changes stay private
            self.assertNotIn(name, policy.LIVE)
        registry = load_registry()
        for name, allowed in AGE_899.items():  # each new op lists exactly its own arguments: no wildcard, none left out
            with self.subTest(op=name):
                self.assertEqual(policy.LIVE[name], allowed)
                self.assertEqual(set(registry[name].args), allowed)
        self.assertEqual(policy.LIVE["product.edit"], {"id", "description", "category"})
        self.assertEqual(policy.LIVE["maker.edit"], {"key", "story"})
        self.assertEqual(policy.LIVE["product.add"], {"name", "brand", "category", "description", "photo", "imageAlt", "producerKey",
                                                      "displayBrand", "labelText", "ownerText", "sellingPrice", "supplier"})  # never `image`
        self.assertEqual(policy.LIVE["maker.add"], {"key", "name", "place", "story"})  # never `url`
        self.assertEqual(policy.LIVE["product.set_photo"], {"id", "photo", "imageAlt"})

    def test_every_private_reason_is_plain_and_passes_the_voice_check(self):
        for name in policy.PRIVATE:
            with self.subTest(op=name):
                text = policy.refusal([f"not live: {name}"])
                self.assertEqual(voice.check(text), [], text)
                self.assertIn("I've kept it on the list of changes to make by hand", text)
                self.assertNotIn("not live", text)
        for reasons in (["not live: product.edit.brand"], ["not live: made.up"], ["sign-up is on"], ["more than 10 records"]):
            self.assertEqual(voice.check(policy.refusal(reasons)), [])


class RealDrafts(unittest.TestCase):
    def setUp(self):
        self.repo = WriterRepo()
        self.addCleanup(self.repo.cleanup)

    def draft(self, *ops):
        out = editor.prepare({"ops": list(ops)}, state=str(self.repo.state), now=NOW)
        self.assertEqual(out["result"], "ok", out)
        return out["draft"]

    def refused(self, *ops):
        return policy.check(self.draft(*ops))

    def maker_key(self):
        return next(iter(json.loads((self.repo.wt / "hass/content/makers.json").read_text())["makers"]))

    def test_live_from_chat(self):
        for label, ops in {
            "hide": [op("product.hide", id=PRODUCT)],
            "edit description": [op("product.edit", id=PRODUCT, description="Soft, sweet and easy to slice.")],
            "edit category": [op("product.edit", id=PRODUCT, category="pantry")],
            "stock word": [op("store.confirm_selection"), op("product.set_availability", id=PRODUCT, available="limited")],
            "special without a price": [op("specials.add", title="Sample Saturday", deal="Free sample Saturday", end="2026-11-15")],
            "weekly deal with its price": [op("specials.add", title="Berries", deal="2 for $5", end="2026-11-15")],
            "hike, sign-up off": [op("hike.create", title="Mill Creek walk", date="2026-11-14", time="08:00",
                                     meetingPoint="Mill Creek trailhead", rsvpEnabled=False)],
        }.items():
            with self.subTest(label=label):
                self.assertEqual(self.refused(*ops), [])

    def test_maker_about_text_goes_live_but_not_place_or_link(self):
        makers = json.loads((self.repo.wt / "hass/content/makers.json").read_text())["makers"]
        key = next(k for k, m in makers.items() if not policy._protected(m["story"])[0])  # a story with no claim in it
        self.assertEqual(self.refused(op("maker.edit", key=key, story="A small family kitchen that cooks in careful batches.")), [])
        for field, value in (("place", "Somewhere, California"), ("url", "https://example.com/about"), ("name", "New Name")):
            with self.subTest(field=field):
                reasons = self.refused(op("maker.edit", key=key, **{field: value}))
                self.assertTrue(reasons, reasons)

    def test_a_product_name_is_private_and_named_in_plain_words(self):
        """G's list is description and category, and the maker's about text: not a product name."""
        self.assertEqual(self.refused(op("product.edit", id=PRODUCT, name="New plain name")), ["not live: product.edit.name"])
        self.assertIn("more than the part I can change from chat", policy.refusal(["not live: product.edit.name"]))

    def test_website_skills_keep_the_content_gates(self):
        """The table admits the op; claims and contact details in its words are still refused (the editor itself refuses a
        price in a banner before any draft exists)."""
        for label, ops in {
            "notice with a phone": [op("store.set_notice", text="Call 805 555 0123 to order.", until="2026-11-09")],
            "banner with a claim": [op("store.set_banner", text="Organic avocados all week", start="2026-11-08", end="2026-11-15")],
            "faq with a claim": [op("store.set_faq", question="Is it organic?", answer="Everything here is organic.")],
        }.items():
            with self.subTest(label=label):
                self.assertTrue(self.refused(*ops), label)
        priced = editor.prepare({"ops": [op("store.set_banner", text="Avocados 2 for 5 dollars", start="2026-11-08", end="2026-11-15")]},
                                state=str(self.repo.state), now=NOW)
        self.assertNotEqual(priced["result"], "ok", priced)
        extra = {"ops": [op("store.set_notice", text="Closed today.", until="2026-11-09", link="/x")], "records": []}
        self.assertEqual(policy.check(extra), ["not live: store.set_notice.link"])

    def test_undo_always_passes(self):
        self.assertEqual(policy.check(edit("old", "new", op="history.revert")), [])

    def test_restock_stays_unlisted_and_refused(self):
        """AV1109-03: no table lists product.set_restock, so a real draft of it is refused in plain words."""
        for name in PENDING_UNLISTED:
            self.assertNotIn(name, policy.LIVE)
            self.assertNotIn(name, policy.PRIVATE)
        reasons = self.refused(op("product.set_restock", id=PRODUCT, restock_on="2026-11-20"))
        self.assertEqual(reasons, ["not live: product.set_restock"])
        text = policy.refusal(reasons)
        self.assertIn("a kind of change I can't put on the website from chat yet", text)
        self.assertIn("I've kept it on the list of changes to make by hand", text)
        self.assertEqual(voice.check(text), [])

    def test_bulk_availability_stays_private(self):
        name = "product.set_availability_all"
        self.assertIn(name, policy.PRIVATE)
        self.assertNotIn(name, policy.LIVE)
        reasons = self.refused(op("store.confirm_selection"), op(name, shelf="vegetables", available="yes"))
        self.assertIn(f"not live: {name}", reasons)
        text = policy.refusal(reasons)
        self.assertIn("changes availability for a shelf or maker", text)
        self.assertIn("I've kept it on the list of changes to make by hand", text)
        self.assertEqual(voice.check(text), [])

    def test_private_only_never_goes_live(self):
        cases = {
            "product.edit brand": [op("product.edit", id=PRODUCT, brand="Someone Else")],
            "product.edit producer": [op("product.edit", id=PRODUCT, producerKey="Etto")],
            "product.edit name": [op("product.edit", id=PRODUCT, name="New plain name")],
            "new item with a picture file that is already on the site (image argument)": [op("product.add", name="Test jam", brand="Test Orchard", category="pantry", image="assets/products/photo-product-001.webp",
                            description="Sweet jam.")],
            "phone": [op("store.set_phone", phone="805 555 0123")],
            "address": [op("store.set_address", town="Somewhere")],
            "hike with trail": [op("hike.create", title="Walk", date="2026-11-14", time="08:00", meetingPoint="Trailhead",
                                   rsvpEnabled=False, trailId="idea-fiscalini-bluff")],
            "hike sign-up on": [op("hike.create", title="Walk", date="2026-11-14", time="08:00", meetingPoint="Trailhead", rsvpEnabled=True, capacity=8)],
            "price mixed with prose": [op("specials.add", title="Berries", deal="2 for $5 or $3", end="2026-11-15")],
        }
        for label, ops in cases.items():
            with self.subTest(label=label):
                self.assertTrue(self.refused(*ops), label)

    def test_a_hike_that_already_has_sign_up_is_private_to_change(self):
        draft = self.draft(op("hike.create", title="Walk", date="2026-11-14", time="08:00", meetingPoint="Trailhead", rsvpEnabled=False))
        self.assertEqual(policy.check(draft), [])
        for record in draft["records"]:
            if record["collection"] == "events": record["before"] = {**(record["after"] or {}), "rsvpEnabled": True}
        self.assertEqual(policy.check(draft), ["sign-up is on"])
        self.assertIn("sign-up", policy.refusal(["sign-up is on"]))

    def test_claims_still_block_inside_the_table(self):
        for text in ("Organic and grown in Paso Robles.", "Award-winning and good for your heart."):
            with self.subTest(text=text):
                self.assertTrue(self.refused(op("product.edit", id=PRODUCT, description=text)))

    def test_too_many_records_still_blocks(self):
        draft = self.draft(op("product.hide", id=PRODUCT))
        draft["records"] = draft["records"] * 11
        self.assertEqual(policy.check(draft), ["more than 10 records"])


class WebsiteSkillsOnRealDrafts(unittest.TestCase):
    """AGE-899 (G, 2026-12-05): every built website op, with every argument it lists, prepares a real draft on real content
    (production registry, a stored photo) and passes the unchanged live gate. A clear, remove, hide, reset or restore runs on
    the state its set put there first, so each op is usable on the site, not only on the untouched fixture."""

    def setUp(self):
        self.repo = PhotoRepo()
        self.addCleanup(self.repo.cleanup)
        self.sha = self.repo.store((FIXTURES / "pixel.jpg").read_bytes())
        self.registry = load_registry()

    def draft(self, *ops):
        out = editor.prepare({"ops": list(ops)}, state=str(self.repo.state), registry=self.registry, now=NOW)
        self.assertEqual(out["result"], "ok", out)
        return out["draft"]

    def applied(self, *ops):
        draft = self.draft(*ops)
        out = editor.apply(draft["change_id"], draft["draft_hash"], state=str(self.repo.state), registry=self.registry, now=NOW)
        self.assertEqual(out["result"], "applied", out)

    def maker_key(self):
        return next(iter(json.loads((self.repo.wt / "hass/content/makers.json").read_text())["makers"]))

    def test_each_op_with_every_live_argument_passes_the_live_gate(self):
        from hass.tests.test_writer_newsletter import add_archive
        add_archive(self.repo.wt)
        notice = op("store.set_notice", text="We close at 3 today.", **{"from": "2026-11-08"}, until="2026-11-09")
        banner = op("store.set_banner", text="Fresh bread on Saturday", start="2026-11-08", end="2026-11-15", link="visit")
        faq = op("store.set_faq", question="Do you take cards?", answer="Yes, every card.")
        page = op("store.set_page", page="about", title="About the shop", intro="A small shop on the corner.",
                  paragraphs=["We stock what our neighbours make.", "Come in and say hello."])
        sections = op("store.set_sections", order=["visit", "market", "our-way", "newsletter"], hidden=["newsletter"])
        home_image = op("store.set_home_image", photo=self.sha, imageAlt=ALT)
        key = self.maker_key()
        hide = op("maker.hide", key=key, withProducts=True)
        cases = (  # (op under test, apply it after the check so the next op has something to clear, remove, hide, reset or restore)
            (op("store.add_newsletter", date="2026-11-08", paragraphs=["Hello, neighbours.", "Thank you for visiting."]), False),
            (op("store.set_hours", hours=["Monday–Friday 9am–6pm", "Saturday 9am–4pm · Closed Sunday"]), False),
            (notice, True), (op("store.clear_notice"), False),
            (banner, True), (op("store.clear_banner"), False),
            (faq, True), (op("store.remove_faq", question="Do you take cards?"), False),
            (page, True), (op("store.hide_page", page="about"), False),
            (op("store.set_headline", first="Fresh food", second="for the neighborhood"), False),
            (op("store.set_intro", text="Good food from the people next door."), False),
            (op("store.set_story", text="A small shop that stocks what our neighbours make."), False),
            (sections, True), (op("store.reset_sections"), False),
            (home_image, True), (op("store.clear_home_image"), False),
            (hide, True), (op("maker.restore", key=key), False),
        )
        self.assertEqual(sorted(case["op"] for case, _ in cases), sorted(AGE_899))  # every new op, once
        for case, then_apply in cases:
            with self.subTest(op=case["op"]):
                self.assertEqual(set(case["args"]), AGE_899[case["op"]])  # the draft carries every argument the table lists
                self.assertEqual(policy.check(self.draft(case)), [])
            if then_apply:
                self.applied(case)


class RefusedIsSavedPrivately(ConversationTestCase):
    """A refused live change is explained in plain words and kept, once, as a private proposal."""

    def setUp(self):
        super().setUp()
        fixture_ops.allow_live(self)
        self.conv.db.close()
        self.set_settings({**SETTINGS, "liveSite": SITE, "approvalNeedsCode": True})
        self.interp = conv.FixtureInterpreter({"organic": _ops(("test.set_product_description", {"id": PRODUCT, "description": "Organic fruit"}))})
        self.conv = self.open()
        self.addCleanup(lambda: self.conv.db.close())

    def backlog(self):
        if not self.conv.db.execute("SELECT 1 FROM sqlite_master WHERE name = 'backlog'").fetchone(): return []
        return [dict(r) for r in self.conv.db.execute("SELECT * FROM backlog")]

    def test_refusal_is_plain_saved_once_and_nothing_is_applied(self):
        self.assertEqual(self.say("organic"), "proposed")
        [reply] = self.replies()
        self.assertIn("I can't put this on the website from chat", reply)
        self.assertIn("I've kept it on the list of changes to make by hand", reply)
        self.assertNotIn("Reply yes", reply)
        [row] = self.backlog()
        self.assertEqual((row["reason"], row["state"]), ("policy", "open"))
        code = self.drafts()[0]["code"]
        self.assertTrue(row["summary"].startswith(f"[{code}]"))
        self.assertIn("test.set_product_description", row["text"])
        self.assertEqual(self.say(f"yes {code}"), "no-target")  # a yes cannot get around it
        self.assertIn("I've kept it on the list of changes to make by hand", self.replies()[0])
        self.assertEqual(len(self.backlog()), 1)  # once, not once per try
        self.assertEqual((self.editor.applies, self.commits()), (0, 0))
        self.assertEqual(self.conv.db.execute("SELECT count(*) FROM approvals").fetchone()[0], 0)

    def test_an_allowed_change_leaves_no_backlog_row(self):
        self.interp.mapping["hours"] = _ops(("test.set_store_hours", {"hours": ["Monday 9am-5pm"]}))
        self.assertEqual(self.say("hours"), "proposed")
        self.replies()
        self.assertEqual(self.backlog(), [])


if __name__ == "__main__":
    unittest.main()
