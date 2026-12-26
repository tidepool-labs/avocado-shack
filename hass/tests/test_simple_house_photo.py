"""AGE-2408: on the simple path a new product photo goes through the house-style pipeline before its card is made.

G 12-09: "We should send the pic through the same style pipeline to ensure every new item is presented on the website in
the same way as the others in the gallery". With ``houseRender`` + ``photo_polish`` on:
- a new product card waits (bounded) for the photo's styled picture, so yes publishes the styled JPEG, not the phone photo
  (before: the clean-up started only after the card was made, so it was always settled "not ready in time");
- a change-photo card for a product whose phone photo is already live publishes the styled picture under its own name
  (before: refused, "already on the website the way it came"); the raw file stays, undo puts the old picture back.
The image model is a stub transport and the fidelity gate a stub verdict; everything else is the real Conversation,
simple route, editor and photos.install on the throwaway repo (hass.tests.test_simple_brain harness). No network.
Run: python3 -B -m unittest hass.tests.test_simple_house_photo -v
"""
import hashlib
import io
import json
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from hass import media, photo_polish
from hass.ops import photos
from hass.simple import route
from hass.tests import test_item_add_dispatch as base
from hass.tests.test_simple_brain import ASK_PRICE, BOUILLON, JAR_PANEL, MILK, NAME, TWO, Brain, Photos, act
from hass.skills import testkit

try:
    from PIL import Image
    HAVE_PIL = True
except ImportError:  # pragma: no cover
    HAVE_PIL = False

ON = {"houseRender": True, "photo_polish": True}


def styled_jpeg():
    out = io.BytesIO()
    Image.new("RGB", (800, 800), (245, 240, 230)).save(out, "JPEG", quality=90)
    return out.getvalue()


class SlowEdit:
    """The image edit: answers after ``delay`` seconds (the real one takes about a minute), as the Hermes transport does."""

    def __init__(self, delay=1.0):
        self.delay, self.calls = delay, 0

    def __call__(self, src, out, timeout=photo_polish.TIMEOUT_S):
        self.calls += 1
        time.sleep(self.delay)
        with open(out, "wb") as fh:
            fh.write(b"edited")
        return {"ok": True, "code": "ok"}


@unittest.skipUnless(HAVE_PIL, "Pillow is not installed")
class HousePhoto(unittest.TestCase):
    def setUp(self):
        self.styled = styled_jpeg()
        patcher = mock.patch.object(photo_polish, "gate", return_value={"ok": True, "code": "ok", "jpeg": self.styled})
        patcher.start()
        self.addCleanup(patcher.stop)

    def chat(self, *raws, settings=None):
        chat = base.Chat([base.JAR, base.BAG], None, {"itemIntake": True, "approvalNeedsCode": True, **(settings or {})})
        chat.base_commits = int(testkit._git(chat.kit.wt, "rev-list", "--count", "HEAD"))
        chat.conv.photos = chat.photos = Photos()
        chat.conv.simple_brain = brain = Brain(*raws)
        chat.conv.brain_mode = "simple"
        chat.conv.polish_transport = self.edit = SlowEdit()
        self.addCleanup(chat.close)
        return chat, brain

    def say(self, chat, text, *photos):
        from hass.tests.test_simple_brain import Simple
        return Simple.say(self, chat, text, *photos)

    def product(self, chat, name):
        products = json.loads((chat.kit.wt / "hass/content/products.json").read_text())["products"]
        return next(p for p in products if p["name"] == name)

    def picture(self, chat, product):
        return (chat.kit.wt / "storefront-mockup" / product["image"]).read_bytes()

    def card(self, chat):
        (card,) = [d for d in chat.drafts() if d["state"] == "proposed"]
        return card

    def test_new_product_card_waits_for_the_styled_picture_and_yes_publishes_it(self):
        chat, _ = self.chat(MILK, settings=ON)
        disposition, said = self.say(chat, TWO, base.JAR)
        self.assertEqual(disposition, "proposed", said)
        self.assertEqual(self.edit.calls, 1)
        self.assertIn("Picture: styled from your photo.", "\n".join(said))
        self.say(chat, "yes " + self.card(chat)["code"])
        self.assertEqual(chat.commits(), 1)
        self.assertEqual(self.picture(chat, self.product(chat, "Whole milk")), self.styled)

    def copy_chat(self, words, correction, *, cap=3, evidence=TWO):
        """A real simple brain with a scripted response. Record exactly what any copy repair saw."""
        from hass.simple.brain import Brain as Model
        chat, scripted = self.chat(settings={**ON, "interpreterDailyCap": cap})
        self.edit.delay = 0
        first = json.loads(MILK)
        first["evidence"] = evidence
        first["fields"]["description"] = words
        calls = []

        def runner(request):
            calls.append(request)
            if len(calls) > 1 and isinstance(correction, str):
                return {"ok": True, "text": correction}
            return {"ok": True, "text": json.dumps(first if len(calls) == 1 else correction)}

        chat.conv.simple_brain = Model("fixture", scripted.playbooks, runner=runner, profile="fixture")
        return chat, calls

    def test_only_description_is_repaired_before_showing_the_card(self):
        good = json.loads(MILK)["fields"]["description"]
        for text in ("A glass of milk for breakfast.", "Milk in a 3 litre bottle. Pour it into cereal or serve with cookies.",
                     "Keep this milk in the fridge for when you're making hot chocolate or whisking up a pancake batter. "
                     "Enjoy it with a bowl of cereal or a slice of toast at breakfast. "
                     "This milk is also handy when it is time to make a creamy sauce for pasta."):
            with self.subTest(text=text):
                chat, calls = self.copy_chat(text, {"description": good})
                outcome, replies = self.say(chat, TWO, base.JAR)
                self.assertEqual(outcome, "proposed", replies)
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[1]["profile"], calls[0]["profile"])
                self.assertEqual(calls[1]["images"], [])
                self.assertEqual(json.loads(calls[1]["text"]), {"name": "Whole milk", "description": text})
                card = self.card(chat)
                (op,) = json.loads(card["ops_json"])
                self.assertEqual(op["args"]["description"], good)
                self.assertEqual(op["args"]["sellingPrice"], "4.00 each")
                self.assertEqual(route._load(chat.conv, testkit.CHAT, chat.now)["fields"]["description"], good)
                self.assertEqual(self.say(chat, "show me the preview")[0], "proposed")
                self.assertEqual(self.card(chat), card)
                self.assertEqual((len(calls), self.edit.calls, chat.commits()), (2, 1, 0))

    def test_bad_or_over_budget_copy_never_gets_an_approval(self):
        good = json.loads(MILK)["fields"]["description"]
        for fix, cap in (({"description": good, "price": "1.00"}, 3),
                         ("not a JSON object", 3),
                         ({"description": "Still just one sentence."}, 3),
                         ({"description": "Certified organic milk for breakfast. Pour it over cereal or add to coffee."}, 3),
                         ({"description": "Milk for a big breakfast. The store has fifty cartons in the fridge."}, 3),
                         ({"description": good}, 1)):
            with self.subTest(fix=fix, cap=cap):
                chat, calls = self.copy_chat("A carton of milk.", fix, cap=cap)
                result, replies = self.say(chat, TWO, base.JAR)
                self.assertEqual(result, "question", replies)
                self.assertIn("description", " ".join(replies))
                self.assertNotIn("yes ", " ".join(replies))
                self.assertFalse(chat.drafts())
                state = route._load(chat.conv, testkit.CHAT, chat.now)
                self.assertEqual(state["fields"]["price"], "4.00")
                self.assertEqual(len(state["photos"]), 1)
                self.assertEqual(len(calls), min(2, cap))
                self.assertEqual(chat.commits(), 0)

    def test_try_again_after_a_failed_rewrite_keeps_the_sale_and_photo(self):
        chat, calls = self.copy_chat("A carton of milk.", None)
        self.assertEqual(self.say(chat, TWO, base.JAR)[0], "question")
        retry = json.loads(MILK)
        for field in ("price", "cost", "qty"):
            retry["fields"].pop(field)
        chat.conv.simple_brain = Brain(json.dumps(retry))
        result, replies = self.say(chat, "try again")
        self.assertEqual(result, "proposed", replies)
        (op,) = json.loads(self.card(chat)["ops_json"])
        self.assertEqual(op["args"]["sellingPrice"], "4.00 each")
        state = route._load(chat.conv, testkit.CHAT, chat.now)
        original = json.loads(MILK)["fields"]
        self.assertEqual((state["fields"]["qty"], state["fields"]["cost"]), (original["qty"], original["cost"]))
        self.assertEqual(state["photos"], [op["args"]["photo"]])
        self.assertEqual((len(calls), self.edit.calls, chat.commits()), (2, 1, 0))

    def test_coffee_description_replaces_the_approval_and_preserves_the_verified_purchase(self):
        coffee = dict(name="Dark roast whole bean coffee", brand="Sample Coffee", category="pantry",
                      photo=1, price="5.00", unit="each", image_alt="Dark roast coffee bag")
        original = ("Whole bean coffee with a deep, dark roast for grinding at home. "
                    "Brew a strong pot to start the morning or enjoy a cup after dinner.")
        revised = ("Dark roast whole bean coffee to grind fresh at home. "
                   "It tastes nice with a splash of milk, so try it in your morning cup.")
        for omit, availability in ((False, None), (True, None), (False, "yes"), (True, "limited")):
            with self.subTest(model_omitted_optional_fields=omit, availability=availability):
                purchase = dict(cost="1.00", qty=24, supplier="Sample Wholesale")
                full = {**coffee, **purchase, "availability": availability}
                start = act(playbook="add_product", **full, description=original)
                fields = {k: v for k, v in coffee.items() if k not in ("brand", "image_alt")} if omit else full
                edit = act(playbook="add_product", **fields, description=revised)
                chat, brain = self.chat(start, edit, settings=ON)
                self.edit.delay = 0

                def record(card):
                    row = chat.conv.db.execute("SELECT record_json FROM intake_pending WHERE code = ?", (card["code"],)).fetchone()
                    return json.loads(row[0])

                words = "New item. Got 24 of these from Sample Wholesale at $1 each, selling for $5 each"
                self.assertEqual(self.say(chat, words, base.JAR, JAR_PANEL)[0], "proposed")
                old = self.card(chat)
                previous = record(old)
                self.assertTrue(previous["supporting_photos"])
                update = "can you change the description on it to mention it tastes nice with milk as well"
                outcome, (line,) = self.say(chat, update)
                self.assertEqual(outcome, "proposed", line)
                new = self.card(chat)
                self.assertNotEqual(new["code"], old["code"])
                self.assertNotEqual(new["draft_hash"], old["draft_hash"])
                state = route._load(chat.conv, testkit.CHAT, chat.now)
                self.assertEqual(state["fields"].get("availability"), availability)
                self.assertEqual([op["op"] for op in json.loads(new["ops_json"])], ["product.add"])
                if availability:
                    self.assertIsNone(route._card_purchase(chat.conv, state, new))
                self.assertEqual(json.loads(new["ops_json"])[0]["args"],
                                 {**json.loads(old["ops_json"])[0]["args"], "description": revised})
                self.assertIn("yes " + new["code"], line.lower())
                self.assertFalse(any(word in line.lower() for word in ("contact details", "can't be posted", "sample wholesale")))
                retired = chat.drafts()[0]
                self.assertEqual((retired["state"], retired["reason"], retired["replaced_by"]), ("rejected", "revised", new["code"]))
                current = record(new)
                for key in ("photo", "answers", "supplier", "supporting_photos"):
                    self.assertEqual(current[key], previous[key])
                self.assertEqual(self.say(chat, "yes " + old["code"])[0], "no-target")
                self.assertEqual(self.say(chat, "Show it again")[0], "proposed")
                self.assertEqual(self.card(chat), new)
                self.assertEqual((len(brain.calls), chat.commits()), (2, 0))

    def test_copy_edit_cannot_change_the_sale_or_recreate_an_unverified_purchase(self):
        for changed in ("price", "qty", "brand", "image_alt", "availability", "new availability", "discard-only", "record"):
            with self.subTest(changed=changed):
                fields = json.loads(MILK)["fields"]
                fields["description"] = "Try this fresh whole milk over cereal. It also tastes nice in your morning coffee."
                if changed == "price":
                    fields["price"] = "2.00"
                if changed == "qty":
                    fields["qty"] = 37
                if changed in ("brand", "image_alt"):
                    fields[changed] = "A different farm"
                first = MILK
                if changed == "availability":
                    first = act(playbook="add_product", **{**json.loads(MILK)["fields"], "availability": "limited"})
                if changed in ("availability", "new availability"):
                    fields["availability"] = "yes"
                chat, _ = self.chat(first, act(playbook="add_product", **fields), settings=ON)
                self.edit.delay = 0
                self.assertEqual(self.say(chat, TWO, base.JAR)[0], "proposed")
                old = self.card(chat)
                if changed == "record":
                    chat.conv.db.execute("UPDATE intake_pending SET record_json = '{}' WHERE code = ?", (old["code"],))
                if changed == "discard-only":
                    state = route._load(chat.conv, testkit.CHAT, chat.now)
                    state["listing_revisions"][old["code"]].append("discard-only")
                    route._save(chat.conv, testkit.CHAT, state, chat.now)
                before = chat.conv.db.execute("SELECT code, record_json FROM intake_pending").fetchall()
                result, (line,) = self.say(chat, "Mention cereal in the description.")
                self.assertEqual(result, "not-drafted", line)
                self.assertIn("unchanged", line)
                self.assertEqual((chat.drafts(), chat.commits()), ([old], 0))
                self.assertEqual(chat.conv.db.execute("SELECT code, record_json FROM intake_pending").fetchall(), before)

    def test_bad_rewrite_keeps_the_previous_preview_intact(self):
        edit = "Can you shorten that description?"
        chat, calls = self.copy_chat("Milk for breakfast.", None, evidence=edit)
        brain = chat.conv.simple_brain
        chat.conv.simple_brain = Brain(MILK)
        self.assertEqual(self.say(chat, TWO, base.JAR)[0], "proposed")
        original = self.card(chat)
        chat.conv.simple_brain = brain
        outcome, replies = self.say(chat, edit)
        self.assertEqual(outcome, "not-drafted", replies)
        self.assertIn("earlier preview is unchanged", " ".join(replies))
        self.assertNotIn("yes ", " ".join(replies))
        self.assertEqual(self.card(chat), original)
        self.assertEqual(self.say(chat, "show me the preview")[0], "proposed")
        self.assertEqual(self.card(chat), original)
        self.assertEqual((len(calls), self.edit.calls, chat.commits()), (2, 1, 0))

    def test_copy_repair_cannot_clear_an_existing_content_refusal(self):
        from hass import live_policy
        good = json.loads(MILK)["fields"]["description"]
        chat, calls = self.copy_chat("Certified organic.", {"description": good})
        self.say(chat, TWO, base.JAR)
        self.assertEqual(len(calls), 1)
        draft = chat.conv.editor.show(self.card(chat)["change_id"])["draft"]
        self.assertIn("protected sentences: origin/organic", live_policy.check(draft))
        self.assertEqual(chat.commits(), 0)

    def test_valid_and_private_descriptions_do_not_get_a_rewrite(self):
        good = json.loads(MILK)["fields"]["description"]
        for words, expected in ((good, "proposed"), ("We bought fifty cartons.", "not-drafted")):
            with self.subTest(words=words):
                chat, calls = self.copy_chat(words, {"description": good})
                outcome, _ = self.say(chat, TWO, base.JAR)
                self.assertEqual(outcome, expected)
                self.assertEqual(len(calls), 1)
                self.assertEqual(len(chat.drafts()), int(expected == "proposed"))

    def test_new_item_preserves_the_front_without_changing_the_shared_edit(self):
        chat, _ = self.chat(MILK, settings=ON)
        chat.conv.polish_transport = None
        seen = []

        def edit(src, out, prompt, timeout):
            seen.append(prompt)
            return SlowEdit(0)(src, out, timeout)

        with mock.patch.object(photo_polish.HermesTransport, "_invoke", side_effect=edit):
            disposition, said = self.say(chat, TWO, base.JAR)
        self.assertEqual(disposition, "proposed", said)
        self.assertEqual(len(seen), 1)
        self.assertIn("camera angle, visible face", seen[0])
        self.assertNotEqual(seen[0], photo_polish.PROMPT)

    def test_switch_off_publishes_the_phone_photo_and_never_calls_the_image_model(self):
        chat, _ = self.chat(MILK)
        self.say(chat, TWO, base.JAR)
        self.say(chat, "yes " + self.card(chat)["code"])
        self.assertEqual(self.edit.calls, 0)
        self.assertNotEqual(self.picture(chat, self.product(chat, "Whole milk")), self.styled)

    def test_explicit_preview_can_improve_a_local_render_without_extending_approval(self):
        chat, brain = self.chat(MILK, settings={**ON, "photoOwnerCheck": True})
        chat.conv.polish_transport = NoSignIn()
        self.assertEqual(self.say(chat, TWO, base.JAR)[0], "proposed")
        before = self.card(chat)
        pending = "SELECT record_json FROM intake_pending"
        private = chat.conv.db.execute(pending).fetchone()[0]
        edit = chat.conv.polish_transport = SlowEdit(0)
        self.assertEqual(self.say(chat, "use the existing photos")[0], "proposed")
        after = self.card(chat)
        self.assertNotEqual(before["draft_hash"], after["draft_hash"])
        for field in ("code", "row_id", "ops_json", "expires_at"):
            self.assertEqual(before[field], after[field])
        self.assertEqual(chat.conv.db.execute(pending).fetchone()[0], private)
        self.assertEqual(self.say(chat, "show me the preview")[0], "proposed")
        self.assertEqual(self.card(chat), after)
        self.assertEqual((len(brain.calls), edit.calls, chat.commits()), (1, 1, 0))
        self.assertEqual(self.say(chat, "yes " + after["code"])[0], "approved")
        self.assertEqual(self.picture(chat, self.product(chat, "Whole milk")), self.styled)

    def test_retry_between_prepare_and_propose_cannot_change_the_earlier_approval(self):
        """One original, two genuine editor drafts, a successful retry while the first is still in memory."""
        chat, _ = self.chat(MILK, settings={**ON, "photoOwnerCheck": True})
        chat.conv.polish_transport = NoSignIn()
        ed, root = chat.conv.editor, chat.conv.settings["mediaRoot"]
        prepare, seen = ed.prepare, {}

        def picture(draft):
            out = ed.render_draft(draft["change_id"])
            self.assertEqual(out["result"], "ok")
            (image,) = out["assets"].values()
            (digest,) = draft["assets"].values()
            self.assertEqual("sha256:" + hashlib.sha256(image).hexdigest(), digest)
            return image

        def interleave(ops):
            first = prepare(ops)
            a = first["draft"]
            sha = ops[0]["args"]["photo"]
            seen["a"] = picture(a)
            self.assertNotIn("photo_attempts", a)
            self.assertFalse(chat.drafts())
            worker = photo_polish.start(root, sha, new_item=True, transport=SlowEdit(0))
            worker.join(5)
            b = prepare(ops)["draft"]
            self.assertEqual(b["photo_attempts"], {sha: 1})
            self.assertNotEqual(a["draft_hash"], b["draft_hash"])
            self.assertNotEqual(seen["a"], self.styled)
            self.assertEqual(picture(b), self.styled)
            self.assertEqual(picture(a), seen["a"])
            return first

        with mock.patch.object(ed, "prepare", side_effect=interleave):
            result, said = self.say(chat, TWO, base.JAR)
        self.assertEqual(result, "proposed", said)
        self.assertEqual(self.say(chat, "yes " + self.card(chat)["code"])[0], "approved")
        self.assertEqual(chat.commits(), 1)
        self.assertEqual(self.picture(chat, self.product(chat, "Whole milk")), seen["a"])

    def test_resending_the_same_listing_during_outages_has_two_retries(self):
        chat, brain = self.chat(MILK, settings={**ON, "photoOwnerCheck": True, "interpreterDailyCap": 10})
        edit = chat.conv.polish_transport = NoSignIn()
        self.assertEqual(self.say(chat, TWO, base.JAR)[0], "proposed")
        before = self.card(chat)
        used = chat.conv._calls(chat.now)[1]
        for calls, charged in ((2, 1), (3, 2), (3, 2)):  # no call left, so nothing counted against the day
            self.assertEqual(self.say(chat, "show me the preview")[0], "proposed")
            self.assertEqual(edit.calls, calls)
            self.assertEqual(chat.conv._calls(chat.now)[1], used + charged)
            self.assertEqual(self.card(chat), before)
        self.assertEqual(len(brain.calls), 1)

    def test_a_picture_finished_on_the_last_retry_reaches_the_preview_without_a_charge(self):
        chat, _ = self.chat(MILK, settings={**ON, "interpreterDailyCap": 10})
        outage = chat.conv.polish_transport = NoSignIn()
        self.assertEqual(self.say(chat, TWO, base.JAR)[0], "proposed")
        before = self.card(chat)
        sha = chat.conv.editor.show(before["change_id"])["draft"]["ops"][0]["args"]["photo"]
        for transport in (NoSignIn(), SlowEdit(0)):
            worker = photo_polish.start(chat.conv.settings["mediaRoot"], sha, new_item=True, transport=transport)
            self.assertIsNotNone(worker)
            worker.join(5)
            self.assertFalse(worker.is_alive())
        used = chat.conv._calls(chat.now)[1]
        self.assertEqual(self.say(chat, "show me the preview")[0], "proposed")
        self.assertEqual((outage.calls, chat.conv._calls(chat.now)[1]), (1, used))
        card = self.card(chat)
        self.assertNotEqual(card["change_id"], before["change_id"])
        self.assertEqual(self.say(chat, "yes " + card["code"])[0], "approved")
        self.assertEqual(self.picture(chat, self.product(chat, "Whole milk")), self.styled)

    def test_replacement_from_an_outage_uses_only_the_ordinary_edit(self):
        chat, brain = self.chat(MILK, settings=ON)
        self.assertEqual(self.say(chat, TWO, base.JAR)[0], "proposed")
        self.assertEqual(self.say(chat, "yes " + self.card(chat)["code"])[0], "approved")
        product = self.product(chat, "Whole milk")
        root = chat.conv.settings["mediaRoot"]
        original = media.store_original(root, (base.REPO_ROOT / base.BAG).read_bytes(),
                                        received_at=chat.now.isoformat(), source="fixture")
        sha = original["sha256"]
        outage = NoSignIn()
        first = photo_polish.start(root, sha, transport=outage)
        self.assertIsNotNone(first)
        first.join(5)
        self.assertFalse(first.is_alive())
        self.assertEqual(outage.calls, 1)

        edit = chat.conv.polish_transport = SlowEdit(0)
        for method in ("listing_edit", "retry_edit", "colour_edit"):
            setattr(edit, method, mock.Mock(return_value={"ok": False, "code": "auth"}))
        brain.raws.append(act(playbook="change_photo", product=product["id"], photo=1, image_alt="Milk carton portrait"))
        result, said = self.say(chat, "replace the milk photo", base.BAG)
        self.assertEqual((result, edit.calls), ("proposed", 1), said)
        for method in ("listing_edit", "retry_edit", "colour_edit"):
            getattr(edit, method).assert_not_called()
        self.assertEqual(photo_polish.decision(root, sha, attempt=0)["code"], "auth")
        self.assertEqual(photo_polish.decision(root, sha, attempt=1)["code"], "ok")
        card = self.card(chat)
        draft = chat.conv.editor.show(card["change_id"])["draft"]
        self.assertEqual(draft["photo_attempts"], {sha: 1})
        self.assertEqual(self.say(chat, "yes " + card["code"])[0], "approved")
        self.assertEqual(self.picture(chat, self.product(chat, "Whole milk")), self.styled)
        self.assertEqual(edit.calls, 1)

    def test_change_photo_of_a_raw_live_photo_publishes_the_styled_picture_under_its_own_name(self):
        chat, _ = self.chat(MILK)  # the 12-09 milk: published as it came, before the switch was on
        self.say(chat, TWO, base.JAR)
        self.say(chat, "yes " + self.card(chat)["code"])
        before = self.product(chat, "Whole milk")
        raw = self.picture(chat, before)
        chat.conv.settings.update(ON)  # the live switch (config.json, as the installer writes it, and the running conversation)
        from hass import editor
        cfg_path = chat.kit.repo.state / "config.json"
        cfg = json.loads(cfg_path.read_text("utf-8"))
        editor._write_json(cfg_path, {**cfg, "settings": {**cfg["settings"], **ON}})
        chat.conv.simple_brain.raws.append(act(playbook="change_photo", product=before["id"], photo=1, image_alt="Carton of whole milk"))
        disposition, said = self.say(chat, "use the house style picture for the milk", base.JAR)
        self.assertEqual(disposition, "proposed", said)
        self.assertEqual(self.edit.calls, 1)
        self.say(chat, "yes " + self.card(chat)["code"])
        self.assertEqual(chat.commits(), 2)
        after = self.product(chat, "Whole milk")
        self.assertEqual(after["image"], f"assets/products/photo-{hashlib.sha256(self.styled).hexdigest()[:16]}.jpg")
        self.assertEqual(self.picture(chat, after), self.styled)
        self.assertEqual(self.picture(chat, before), raw)  # the phone photo file is left in place (undo target)
        self.say(chat, "undo")
        self.say(chat, "yes " + chat.drafts()[-1]["code"])
        self.assertEqual(self.product(chat, "Whole milk")["image"], before["image"])


@unittest.skipUnless(HAVE_PIL, "Pillow is not installed")
class SlowGate(unittest.TestCase):
    """RETURN 1 (#784): the wait covers the image call AND the real fidelity gate after it. The edit is a faithful one
    (hass.tests.test_photo_polish.edit_of), the label reader finds no words (as there), and the gate is the real one
    made slower than the image call's own timeout + 5 s (the budget at d7ad2bc1)."""

    def test_a_passing_edit_whose_gate_ends_after_the_image_timeout_is_still_published(self):
        from hass.tests import test_photo_polish as tpp
        real_gate = photo_polish.gate

        def slow_gate(original, edited):
            time.sleep(6.5)  # with TIMEOUT_S 1 below: past the old 6 s budget, inside the new one
            return real_gate(original, edited)

        class FaithfulEdit:
            calls = 0

            def __call__(self, src, out, timeout=None):
                FaithfulEdit.calls += 1
                time.sleep(0.5)
                with open(out, "wb") as fh:
                    fh.write(tpp.edit_of(Path(src).read_bytes()))
                return {"ok": True, "code": "ok"}

        with mock.patch.object(photo_polish, "TIMEOUT_S", 1), mock.patch.object(photo_polish, "gate", slow_gate), \
                mock.patch.object(photo_polish, "words", tpp.NO_LABEL):
            chat = base.Chat([base.JAR, base.BAG], None, {"itemIntake": True, "approvalNeedsCode": True, **ON})
            self.addCleanup(chat.close)
            chat.base_commits = int(testkit._git(chat.kit.wt, "rev-list", "--count", "HEAD"))
            chat.conv.photos = chat.photos = Photos()
            chat.conv.simple_brain = Brain(MILK)
            chat.conv.brain_mode = "simple"
            chat.conv.polish_transport = FaithfulEdit()
            from hass.tests.test_simple_brain import Simple
            disposition, said = Simple.say(self, chat, TWO, base.JAR)
        self.assertEqual(disposition, "proposed", said)
        self.assertEqual(FaithfulEdit.calls, 1)
        self.assertIn("Picture: styled from your photo.", "\n".join(said))


class NoSignIn:
    """The image clean-up as it answered live on 12-13 (polish-auth): no edit, so the house render alone decides."""

    def __init__(self):
        self.calls = 0

    def __call__(self, src, out, timeout=None):
        self.calls += 1
        return {"ok": False, "code": "auth"}


@unittest.skipUnless(HAVE_PIL, "Pillow is not installed")
class RetakeKeepsTheItem(unittest.TestCase):
    """AGE-4148, the owner's 12-14 chat, words as sent: two photos of the Better Than Bouillon jar (no caption), Hass asks
    only the price, he answers "2$ each. I bought 20 of them at 1$ per", and the house render cannot use the photo (busy
    background; G 12-09: ask for a retake, never a raw-photo card). Live, his price was dropped, "Just do your best" got the
    same retake sentence again, and "No" got a day-old timeout notice twice in one message. The real photos stay local: a
    jar on dark wood (busy) and a bag on red cloth stand in, and a jar on a white sheet is the retake."""
    PRICED = act(playbook="add_product", price="2.00", unit="each", cost="1.00", qty=20, **BOUILLON)
    ANSWER = "2$ each. I bought 20 of them at 1$ per"
    BEST = "Just do your best and see what you can done"

    def chat(self, *raws):
        chat = base.Chat([base.JAR, base.BAG], None, {"itemIntake": True, "approvalNeedsCode": True, **ON,
                                                      photo_polish.OWNER_CHECK_SETTING: True})  # as live
        chat.base_commits = int(testkit._git(chat.kit.wt, "rev-list", "--count", "HEAD"))
        chat.conv.photos = chat.photos = Photos()
        chat.conv.simple_brain = brain = Brain(*raws)
        chat.conv.brain_mode = "simple"
        chat.conv.polish_transport = self.edit = NoSignIn()
        self.addCleanup(chat.close)
        return chat, brain

    def say(self, chat, text, *photos):
        from hass.tests.test_simple_brain import Simple
        return Simple.say(self, chat, text, *photos)

    def until_retake(self, *more):
        chat, brain = self.chat(ASK_PRICE, self.PRICED, *more)
        self.edit = chat.conv.polish_transport = SlowEdit(0)
        patcher = mock.patch.object(photo_polish, "gate", return_value={"ok": False, "code": "match"})
        patcher.start()
        self.addCleanup(patcher.stop)
        disposition, said = self.say(chat, "", JAR_PANEL, base.BAG)
        self.assertEqual((disposition, said), ("question", ["What price should it sell for?"]))
        for thread, _ in list(route._POLISH.values()):
            thread.join(5)
        self.assertEqual(self.edit.calls, 1)  # only the selected display photo
        disposition, said = self.say(chat, self.ANSWER)
        self.assertEqual(disposition, "question", said)
        self.assertIn("another front photo?", said[0])
        self.assertEqual(self.edit.calls, 2)  # only after an actual rejected edit and retry
        self.assertEqual(chat.drafts(), [])
        return chat, brain

    def kept(self, chat):
        fields = route._load(chat.conv, testkit.CHAT, chat.now)["fields"]
        return {k: fields.get(k) for k in ("name", "price", "unit", "cost", "qty")}

    def test_his_price_is_kept_and_the_retake_is_asked_once(self):
        chat, brain = self.until_retake(self.PRICED)
        want = {"name": NAME, "price": "2.00", "unit": "each", "cost": "1.00", "qty": 20}
        self.assertEqual(self.kept(chat), want)  # nothing he said is lost while the photo waits
        disposition, said = self.say(chat, self.BEST)
        self.assertEqual(disposition, "question", said)
        self.assertIn("Price: $2.00", said[0])
        self.assertNotIn("another front photo", said[0])
        self.assertNotIn("1.00", said[0])
        self.assertNotIn(photos.RETAKE["busy"], said[0])
        self.assertEqual(self.kept(chat), want)
        self.assertEqual((chat.drafts(), chat.commits()), ([], 0))
        disposition, said = self.say(chat, "No")
        self.assertEqual((disposition, said), ("cancelled", [route.ITEM_DROPPED]))  # never an old draft's timeout
        self.assertEqual(route._load(chat.conv, testkit.CHAT, chat.now).get("fields"), None)
        self.assertEqual(len(brain.calls), 3)  # "No" is a rail word: never the model
        self.assertEqual(self.edit.calls, 3)  # his request to try again uses the same stored original

    def test_quick_colour_rejection_can_retry_once_inside_the_original_budget(self):
        chat, _ = self.chat(self.PRICED)
        edit = chat.conv.polish_transport = SlowEdit(0)
        edit.colour_edit = SlowEdit(0)
        outcomes = [{"ok": False, "code": "colour"}, {"ok": True, "jpeg": styled_jpeg()}]
        with mock.patch.object(photo_polish, "gate", side_effect=outcomes):
            result, said = self.say(chat, self.ANSWER, JAR_PANEL)
        self.assertEqual((result, edit.calls, edit.colour_edit.calls), ("proposed", 1, 1), said)
        card, = chat.drafts()
        self.assertEqual(self.record(chat, card["code"])["answers"]["qty"], 20)
        self.assertNotIn("1.00", card["ops_json"])
        self.assertEqual(chat.commits(), 0)

    def test_colour_retry_never_borrows_time_from_the_gate_or_retries_twice(self):
        chat, _ = self.chat(self.PRICED)
        chat.conv.polish_transport = edit = SlowEdit(0)
        with mock.patch.object(photo_polish, "gate", return_value={"ok": False, "code": "colour"}):
            with mock.patch.object(route, "_budget", return_value=photo_polish.GATE_S + 5):
                result, said = self.say(chat, self.ANSWER, JAR_PANEL)
            self.assertEqual((result, edit.calls), ("question", 1))
            self.assertIn("text preview", said[0])
            result, said = self.say(chat, "do your best")
        self.assertEqual((result, edit.calls), ("question", 2))
        self.assertNotIn("another front photo", said[0])
        self.assertFalse(chat.drafts())

    def test_two_rejected_edits_on_the_first_turn_give_text_before_a_decline(self):
        chat, _ = self.chat(self.PRICED)
        chat.conv.polish_transport = edit = SlowEdit(0)
        with mock.patch.object(photo_polish, "gate", return_value={"ok": False, "code": "colour"}):
            for text, pictures, count in ((self.ANSWER, [JAR_PANEL], 2), ("do your best", [], 3)):
                result, said = self.say(chat, text, *pictures)
                self.assertEqual((result, edit.calls), ("question", count))
                self.assertIn("text preview", said[0])
                self.assertIn("Price: $2.00", said[0])
                self.assertNotIn("another front photo", said[0])
                self.assertFalse(chat.drafts())

    def test_service_failure_keeps_a_private_draft_and_retries_at_the_next_preview(self):
        for request in ("Show a previw with the existing photos", "use the original pictures", "do your best",
                        "can you show me what the render looks like?", "just use it",
                        "can u show me a previw with the existing photos 🙏", "Use the pics I've already sent"):
            with self.subTest(request):
                chat, brain = self.chat(self.PRICED)
                disposition, said = self.say(chat, self.ANSWER, JAR_PANEL)
                self.assertEqual((disposition, self.edit.calls), ("question", 1))
                self.assertIn("Price: $2.00", said[0])
                self.assertIn("cleanup isn't available", said[0])
                self.assertNotIn("1.00", said[0])
                self.assertNotIn("plain surface", said[0])
                self.assertFalse(chat.drafts())
                edit = chat.conv.polish_transport = SlowEdit(0)
                with mock.patch.object(photo_polish, "gate", return_value={"ok": True, "jpeg": styled_jpeg()}):
                    result, said = self.say(chat, request)
                self.assertEqual((result, edit.calls), ("proposed", 1), said)
                (card,) = chat.drafts()
                self.assertEqual(len(brain.calls), 1)
                self.assertEqual(json.loads(card["ops_json"])[0]["args"]["sellingPrice"], "2.00 each")
                self.assertEqual(self.record(chat, card["code"])["answers"]["qty"], 20)
                self.assertEqual(chat.commits(), 0)

    def test_only_redisplay_words_are_replayed_without_consulting_the_model(self):
        for words in ("yes abcd", "show abcd", "use photo 2", "show me the preview and change it",
                      "use these photos for a new item", "show my card at $5", "do your best and post it"):
            self.assertFalse(route._try_picture(words), words)
        for words in ("Can you use the exsting phtos?", "use the ones we already sent", "show me my preveiw 🙏🏼"):
            self.assertTrue(route._try_picture(words), words)

    def test_fast_price_reply_still_retries_the_running_cleanup_if_it_fails(self):
        chat, _ = self.chat(ASK_PRICE, self.PRICED)
        started, finish = threading.Event(), threading.Event()

        def first(src, out, timeout):
            started.set()
            finish.wait(5)
            return {"ok": False, "code": "timeout"}

        chat.conv.polish_transport = first
        self.assertEqual(self.say(chat, "New item", JAR_PANEL)[0], "question")
        self.assertTrue(started.wait(2))
        chat.conv.polish_transport = retry = SlowEdit(0)
        timer = threading.Timer(.2, finish.set)
        timer.start()
        with mock.patch.object(photo_polish, "gate", return_value={"ok": True, "jpeg": styled_jpeg()}):
            result, said = self.say(chat, self.ANSWER)
        timer.join()
        self.assertEqual((result, retry.calls), ("proposed", 1), said)

    def test_preview_requests_outlast_the_model_history_without_losing_the_price(self):
        chat, brain = self.chat(self.PRICED)
        self.assertEqual(self.say(chat, self.ANSWER, JAR_PANEL)[0], "question")
        for _ in range(route.MAX_TURNS):
            disposition, (answer,) = self.say(chat, "show a previw with the exisiting phtos")
            self.assertEqual(disposition, "question")
            self.assertIn("Price: $2.00", answer)
            self.assertNotIn("another front photo", answer)
        self.assertEqual((len(brain.calls), self.edit.calls), (1, 3))  # later requests keep the price without retrying
        self.assertFalse(chat.drafts())

    def test_a_bare_no_with_a_waiting_card_still_cancels_that_card(self):
        """Nearest allowed case: while a card waits for his yes, a bare no cancels the card (classic path, unchanged),
        never the new item's drop line."""
        chat, brain = self.chat(MILK, ASK_PRICE)
        self.edit = chat.conv.polish_transport = SlowEdit(0.0)  # the milk card's picture is styled at once
        self.assertEqual(self.say(chat, TWO, base.JAR)[0], "proposed")
        (milk,) = [d for d in chat.drafts() if d["state"] == "proposed"]
        disposition, said = self.say(chat, "", JAR_PANEL, base.BAG)
        self.assertEqual(disposition, "question", said)
        disposition, said = self.say(chat, "No")
        self.assertNotIn(route.ITEM_DROPPED, said)
        self.assertEqual([d["state"] for d in chat.drafts() if d["code"] == milk["code"]], ["rejected"])
        self.assertEqual((len(brain.calls), chat.commits()), (2, 0))

    def test_the_retake_photo_becomes_the_card_without_asking_again(self):
        chat, brain = self.until_retake(self.PRICED, self.PRICED)
        self.say(chat, self.BEST)
        disposition, said = self.say(chat, "", base.JAR)
        self.assertEqual(disposition, "proposed", said)
        self.assertEqual(len(brain.calls[-1][1]), 1)  # the model sees only the new photo, never the refused ones
        (card,) = [d for d in chat.drafts() if d["state"] == "proposed"]
        (op,) = json.loads(card["ops_json"])
        self.assertEqual((op["args"]["name"], op["args"]["sellingPrice"]), (NAME, "2.00 each"))
        self.assertNotIn("1.00", card["ops_json"])  # what he paid stays private
        record = json.loads(chat.conv.db.execute("SELECT record_json FROM intake_pending WHERE code = ?",
                                                 (card["code"],)).fetchone()[0])
        self.assertEqual((record["answers"]["cost"], record["answers"]["qty"]), ("1.00", 20))
        self.assertEqual(chat.commits(), 0)  # preview only until yes
        self.assertNotIn("retake", route._load(chat.conv, testkit.CHAT, chat.now))

    def record(self, chat, code):
        return json.loads(chat.conv.db.execute("SELECT record_json FROM intake_pending WHERE code = ?", (code,)).fetchone()[0])

    def test_the_retake_card_keeps_what_he_paid_when_the_new_action_leaves_it_out(self):
        """RETURN 1 (#836 @d785fa20): the model's action for the retake photo names the sale only; what he paid and how
        many he bought, said before the retake, still reach the card's private record."""
        sale_only = act(playbook="add_product", price="2.00", unit="each", **BOUILLON)
        for best in (False, True):  # straight to the retake photo, or after "do your best" also named the sale only
            with self.subTest(best=best):
                chat, brain = self.until_retake(*[sale_only] * (2 if best else 1))
                if best:
                    disposition, said = self.say(chat, self.BEST)
                    self.assertEqual(disposition, "question", said)
                    self.assertNotIn("another front photo", said[0])
                    self.assertIn("Price: $2.00", said[0])
                disposition, said = self.say(chat, "", base.JAR)
                self.assertEqual(disposition, "proposed", said)
                (card,) = [d for d in chat.drafts() if d["state"] == "proposed"]
                (op,) = json.loads(card["ops_json"])
                self.assertEqual((op["args"]["name"], op["args"]["sellingPrice"]), (NAME, "2.00 each"))
                record = self.record(chat, card["code"])
                self.assertEqual((record["answers"]["cost"], record["answers"]["qty"]), ("1.00", 20))
                self.assertNotIn("1.00", card["ops_json"])  # still private
                self.assertEqual(chat.commits(), 0)

    def test_a_retake_action_that_changes_what_he_said_is_asked_not_drafted(self):
        """Nearest allowed case: a new action whose figure he did not say this turn never replaces his (cost 1.50 for
        his 1.00); he is asked, nothing is drafted. His own new figure in this turn's words is used."""
        changed = act(playbook="add_product", price="2.00", unit="each", cost="1.50", qty=20, **BOUILLON)
        chat, brain = self.until_retake(changed)
        disposition, said = self.say(chat, "", base.JAR)
        self.assertEqual((disposition, said), ("question", [route.PHOTO_CHECK]))
        self.assertEqual((chat.drafts(), chat.commits()), ([], 0))

        repriced = act(playbook="add_product", price="3.00", unit="each", cost="1.00", qty=20, **BOUILLON)
        chat, brain = self.until_retake(repriced)
        disposition, said = self.say(chat, "$3 each", base.JAR)
        self.assertEqual(disposition, "proposed", said)
        (card,) = [d for d in chat.drafts() if d["state"] == "proposed"]
        self.assertEqual(json.loads(card["ops_json"])[0]["args"]["sellingPrice"], "3.00 each")

    def test_his_figures_survive_the_check_question_through_to_the_card(self):
        """RETURN 2 (#836 @9b58f98a): only the model disagreed (cost 1.50 for his 1.00), so the check question keeps what he
        said. His answer that names the sale, with a sale-only action or one that repeats his figures, makes the card with
        his cost and count in the private record. A bare "what I told you" is asked the price (the check question's own
        rule, unchanged) and his cost and count still reach the card. The model saying 1.50 again, which he never wrote,
        is asked again with his figures kept."""
        changed = act(playbook="add_product", price="2.00", unit="each", cost="1.50", qty=20, **BOUILLON)
        sale_only = act(playbook="add_product", price="2.00", unit="each", **BOUILLON)
        want = {"name": NAME, "price": "2.00", "unit": "each", "cost": "1.00", "qty": 20}
        for case, turns in (("sale only", [("$2 each", sale_only)]),
                            ("his figures", [("$2 each", self.PRICED)]),
                            ("no figure, then the price", [("Yes, what I told you", sale_only), ("2", sale_only)]),
                            ("model's 1.50 again", [("$2 each", changed)])):
            with self.subTest(case):
                chat, brain = self.until_retake(changed, *[answer for _, answer in turns])
                self.assertEqual(self.say(chat, "", base.JAR), ("question", [route.PHOTO_CHECK]))
                self.assertEqual(self.kept(chat), want)  # the question keeps his figures, not the model's
                if case == "model's 1.50 again":
                    disposition, said = self.say(chat, turns[0][0])
                    self.assertEqual(disposition, "question", said)
                    self.assertIn(route.PHOTO_CHECK, said[0])
                    self.assertEqual(self.kept(chat), want)
                    self.assertEqual((chat.drafts(), chat.commits()), ([], 0))
                    continue
                if len(turns) == 2:
                    self.assertEqual(self.say(chat, turns[0][0]), ("question", [route.PRICE_CHECK]))
                    self.assertEqual(self.kept(chat), {**want, "price": None})
                disposition, said = self.say(chat, turns[-1][0])
                self.assertEqual(disposition, "proposed", said)
                (card,) = [d for d in chat.drafts() if d["state"] == "proposed"]
                (op,) = json.loads(card["ops_json"])
                self.assertEqual((op["args"]["name"], op["args"]["sellingPrice"]), (NAME, "2.00 each"))
                self.assertNotIn("1.00", card["ops_json"])  # what he paid stays private
                record = self.record(chat, card["code"])
                self.assertEqual((record["answers"]["cost"], record["answers"]["qty"]), ("1.00", 20))
                self.assertEqual(chat.commits(), 0)

    def test_his_figures_survive_a_check_question_asked_before_the_retake_photo(self):
        """RETURN 2, other order: the disagreement comes on the "do your best" turn, before any new photo. The check
        question keeps his figures. The retake photo alone does not answer it, so the price is asked (check_listing,
        unchanged), and his "2" then makes the card with his cost and count."""
        changed = act(playbook="add_product", price="2.00", unit="each", cost="1.50", qty=20, **BOUILLON)
        sale_only = act(playbook="add_product", price="2.00", unit="each", **BOUILLON)
        chat, brain = self.until_retake(changed, sale_only, sale_only)
        want = {"name": NAME, "price": "2.00", "unit": "each", "cost": "1.00", "qty": 20}
        self.assertEqual(self.say(chat, self.BEST), ("question", [route.PHOTO_CHECK]))
        self.assertEqual(self.kept(chat), want)
        self.assertEqual(self.say(chat, "", base.JAR), ("question", [route.PRICE_CHECK]))
        self.assertEqual(self.kept(chat), {**want, "price": None})
        disposition, said = self.say(chat, "2")
        self.assertEqual(disposition, "proposed", said)
        (card,) = [d for d in chat.drafts() if d["state"] == "proposed"]
        self.assertEqual(json.loads(card["ops_json"])[0]["args"]["sellingPrice"], "2.00 each")
        self.assertNotIn("1.00", card["ops_json"])
        record = self.record(chat, card["code"])
        self.assertEqual((record["answers"]["cost"], record["answers"]["qty"]), ("1.00", 20))
        self.assertEqual(chat.commits(), 0)


if __name__ == "__main__":
    unittest.main()
