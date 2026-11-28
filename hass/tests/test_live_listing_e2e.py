"""Monday R1b: G's first real listing through the REAL listing pipeline, the real chat and the real release engine, offline.

G (the primary owner chat) sends a photo with a caption that also carries a private cost and stock count. The REAL NPP stages
(hass.npp.stages.ProductionStages via npp.stages_for: real S2/S3 plan, real Writer, real editor candidate through the
SiteEditor, real card capture with card evidence, real validate.listing) build the card; only the external edges are fixed:
the S2 identify read (the taped reading of the same photo), web research (refused), the edit mapper (refused) and the remote
copy selector (none: the Writer's local wording). The coded yes goes through the SiteEditor to the real LiveEditor, the real
site build and one push to a disposable local bare remote; the live check reads the served bytes through an injected fetch.
Checked (answers the checker RETURN on #662 at bc9807ff, items 1-4, and MONDAY-PLAN R7):
  1. card name, description and price/unit come from the real assembly; cost and stock appear in no reply, card text, card
     evidence, OCR of the card, draft record, published file or release journal, in any wording;
  2. every message (card, Saved, Posted, undo) goes to the initiating chat only;
  3. the published tree differs from the baseline exactly in the new product's files, over the UNION of paths, and every
     catalog record except the new id is byte-for-byte the baseline record;
  4. stale served bytes withhold `Posted:`; matching bytes release it exactly once; an undo while the change is still being
     checked is answered "still being checked" and pushes nothing; a listing that never landed (STOP at the yes) has no undo
     at all ("There's nothing to undo.", no undo draft, no release record) - not the UNDO_NOT_LIVE refusal;
  R7. an unknown live result with STOP present: both undo paths refuse without a push; `resolve --as live` after a served-bytes
     read, STOP removed, the BOUND chat undo takes down exactly that change (an earlier landed change is never selected),
     and with dailyCap at caps_used+1 a second forward listing is refused while the bound undo still pushes.
  Fence (MONDAY-PLAN rev 3): STOP held all session except the two attended windows for G's yes of the admitted card and of
     its admitted undo; the card is built under STOP, the live check settles under STOP, the undo is bound to the listing.
Needs the real card renderer (Node 22 + Playwright); skipped with the reason where it is not set up.
Run: python3 -B -m unittest hass.tests.test_live_listing_e2e -v
"""
from datetime import timedelta
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from hass import conversation, editor, npp, preview, sandbox, sandbox_editor
from hass.npp import picture, stages
from hass.tests import test_live_add as la
from hass.tests.test_conversation import CHAT, OWNER
from hass.tests.test_editor import git
from hass.tests.test_npp_job import Scheduler, Transport

ROOT = Path(__file__).resolve().parents[2]
PHOTO = (ROOT / "hass" / "tests" / "npp" / "cases" / "photos" / "coffee.jpg").read_bytes()
READING = {  # the taped S2 reading of this photo (hass/tests/npp/tapes/s2.json, "coffee bag")
    "brand_on_label": None, "category_guess": "pantry", "confidence": {"brand": 0, "category": 1, "item": 1},
    "has_person_or_screen": False, "is_product": True, "item": "Ridge Roast Dark Coffee", "kind": "food", "label_words": [],
}
PRICE, COST, STOCK = "12.34", "6.17", "23"
CAPTION = f"paid ${COST}, got {STOCK} bags, sell ${PRICE} each"
# Private values in every wording a leak could take (digits, cents, words, structured "stock"/"cost" fields).
PRIVATE_FORMS = (COST, "617", "6,17", STOCK + " bags", STOCK + " in stock", "twenty-three", "twenty three")
LIVE = {"approvals": "live", "live": ["site"]}
STILL_CHECKED = ("The last change is still being checked, so I can't send another one yet. Graham has been told. "
                 "Nothing changed on the website.")
UNDO_NOT_LIVE_LINE = "never went on the website"
COULD_NOT_SAVE = "I couldn't save that card. Nothing changed. Please send the photo again for a fresh card."
PAUSED = "Changes to the website are paused right now. Graham will say when they are back. Nothing changed on the website."
NOT_SEEN_YET = "I sent that change to the website, but I can't see it there yet. Graham has been told."


def renderer_ready():
    return bool(preview.Previewer(str(ROOT)).env.get("PLAYWRIGHT_MODULE"))


def catalog_records(data):
    text = data.decode().strip()
    prefix = "const catalog="
    assert text.startswith(prefix), text[:40]
    records, _end = json.JSONDecoder().raw_decode(text[len(prefix):])  # the array; the file's own code follows it
    return {r["id"]: json.dumps(r, sort_keys=True) for r in records}


class _Photos:
    def fetch(self, provider_id, count):
        return [PHOTO][:count]


class _Chats(Transport):
    """Every outgoing message with its recipient chat (the base Transport drops the recipient)."""
    def __init__(self):
        super().__init__()
        self.to = []

    def send(self, chat, text, attachments):
        self.to.append((chat, "text", text))
        if not attachments:
            super().send(chat, text, attachments)

    def send_card(self, row, chat, text, png_path, digest):
        self.to.append((chat, "card", text))
        super().send_card(row, chat, text, png_path, digest)


def _deny(*_a, **_k):
    raise AssertionError("an external edge was called")


@unittest.skipUnless(renderer_ready(), "the real card renderer (Node 22 + Playwright) is not available")
class FirstRealListing(la.LiveAddEndToEnd):
    def setUp(self):
        super().setUp()
        cfg = editor._read(self.repo.state / "config.json")
        cfg["settings"] = {**cfg["settings"], "npp": True, "approvalNeedsCode": True, "itemIntake": True}
        editor._write_json(self.repo.state / "config.json", cfg)
        self.mode = {**LIVE, "hostDir": str(self.hostdir)}
        ids = {("site", "sandbox"): str(self.repo.wt), ("site", "live"): "fixture-remote-main"}
        # The SiteEditor reads the wall clock, as on the host (host.make_worker gives it the same clock the release engine's
        # writer re-run reads: LiveEditor.apply -> conversation.Editor.apply -> editor.apply re-runs the ops on the wall clock,
        # and refuses the yes as stale if that re-run differs from the saved card, e.g. a new shop day since the card).
        self.site_editor = sandbox_editor.SiteEditor(self.repo.state, sandbox.Gate(lambda: self.mode, lambda: ids),
                                                     lambda: self.live, registry=self.live.registry)
        self.scheduler, self.transport, self.serial = Scheduler(), _Chats(), 0
        self.reads = []
        self.conv = conversation.Conversation(
            self.repo.state, self.site_editor, conversation.FixtureInterpreter({}), lambda: self.now,
            preview.Previewer(self.repo.wt, viewports=("phone",)), photos=_Photos(), npp_executor=self.scheduler,
            npp_receipt_for=self.transport.receipt_for)
        self.addCleanup(self.conv.db.close)
        self.site_editor.conv = self.conv  # as host.make_worker does
        self.site_editor.sync_settings(self.conv.settings)
        self.live.conv = self.conv
        self.live.undo_preparer = self.site_editor.prepare  # as publish_live.main wires the operator's revert-last
        port = npp.stages_for(self.conv, npp.assets())
        self.assertIsInstance(port, stages.ProductionStages)
        port.identifier.read = self.identify
        port.selector = None  # the Writer's local wording (the remote copy selector is an external edge)
        port.mapper = _deny
        self.enterContext(mock.patch.object(stages.research_hermes, "run", side_effect=_deny))
        self.conv.npp.stages = self.port = port
        self.served = None  # None: the live check reads bare main; bytes: every served file answers these bytes

    def fetch(self, url, base):
        if self.served is not None:
            return self.served
        return super().fetch(url, base)

    def identify(self, photos):
        self.reads.append(tuple(photos))
        return SimpleNamespace(evidence=READING)

    # chat helpers ---------------------------------------------------------------------------------------------------
    def say(self, text, *, photos=0):
        self.serial += 1
        self.now += timedelta(seconds=1)
        msg = conversation.Inbound(f"listing-{self.serial}", CHAT, OWNER, text, received_at=self.now.isoformat(),
                                   attachments=photos)
        return self.conv.handle(msg, forwarded_at=self.now)

    def sent(self):
        before = len(self.transport.texts)
        self.conv.flush(self.transport)
        return self.transport.texts[before:]

    def run_job(self):
        for _ in range(10):
            self.conv.flush(self.transport)
            if self.scheduler.steps:
                self.scheduler.run()
        self.assertFalse(self.scheduler.steps)

    def tree(self):
        return {rel: self.site_file(rel) for rel in self.site_files()}

    def card(self):
        """Photo + caption -> the real pipeline's card, delivered (receipt confirmed). Returns (code, change_id, card)."""
        self.assertEqual(self.say(CAPTION, photos=1), "npp-working")
        self.run_job()
        job = self.conv.db.execute("SELECT job_id FROM npp_jobs").fetchone()[0]
        version = self.conv.npp.version(job, 1)
        self.assertIsNotNone(version, self.transport.to)
        self.assertEqual(version["state"], "queued", self.transport.to)
        self.transport.receipts[version["outbox_id"]] = dict(
            state="confirmed", png_sha256=version["card_png_sha"], provider_guid="fixture-card", confirmed_at=self.now.isoformat())
        self.sent()
        (card_text, png, digest), = self.transport.cards.values()
        self.assertIn(f"yes {job}-1", card_text)
        self.assertEqual(hashlib.sha256(png).hexdigest(), digest)
        return f"{job}-1", version["change_id"], (card_text, png, json.loads(version["listing_json"]))

    def private_leaks(self, *texts):
        return [(form, t[:80]) for t in texts for form in PRIVATE_FORMS if form in t]

    def texts(self):
        return [t for _chat, _kind, t in self.transport.to]

    def posted(self):
        return [t for t in self.texts() if t.startswith("Posted:")]

    def proposed(self):
        row = self.conv.db.execute("SELECT code FROM drafts WHERE state = 'proposed'").fetchone()
        return row[0] if row else None

    def assert_private_stays_private(self, published=()):
        """Every reply and card text, every saved draft and release record, and the given published files (the files the
        listing changed; a picture is checked by what can be read off it)."""
        outgoing = [t for _chat, _kind, t in self.transport.to]
        files = [picture.read_text(data) or "" if rel.startswith("assets/") else data.decode() for rel, data in published]
        drafts = [p.read_text() for p in (self.repo.state / "drafts").glob("*.json")]
        books = [p.read_text() for p in self.live.books.directory.iterdir() if p.is_file()]
        self.assertTrue(drafts and books)
        self.assertEqual(self.private_leaks(*outgoing, *files, *drafts, *books), [])

    def assert_only_the_initiating_chat(self):
        self.assertEqual({chat for chat, _kind, _t in self.transport.to}, {CHAT}, self.transport.to)

    # 1 + 2 + 3 + 4 ---------------------------------------------------------------------------------------------------
    def test_g_photo_card_yes_posted_once_after_readback_then_undo_restores_the_whole_site(self):
        baseline = self.tree()
        base_catalog = catalog_records(baseline["catalog-products.js"])
        code, change, (card_text, png, listing) = self.card()
        # (1) real assembly: the reading's item, the real Writer's words, the owner's price and unit
        self.assertEqual(self.reads, [(PHOTO,)])
        self.assertEqual((listing["name"], listing["sellingPrice"], listing["priceUnit"]), (READING["item"], PRICE, "each"))
        draft = self.site_editor._draft(change)
        product = next(r["after"] for r in draft["records"] if r["collection"] == "products")
        self.assertEqual(product["name"], READING["item"])
        self.assertEqual(product["sellingPrice"], f"{PRICE} each")
        self.assertTrue(product["description"])
        ocr = picture.read_text(png) or ""
        self.assertIn(PRICE, ocr.replace(" ", ""))
        self.assertEqual(self.private_leaks(card_text, ocr, json.dumps(listing), json.dumps(draft)), [])
        # nothing pushed before the coded yes; a code that was never sent changes nothing
        self.assertNotEqual(self.say(f"yes {code.rsplit('-', 1)[0]}-2"), "approved")
        self.assertEqual((self.push_calls, self.tree()), (0, baseline))
        # the coded yes: one push
        self.assertEqual(self.say(f"yes {code}"), "approved")
        self.run_job()
        self.assertEqual(self.push_calls, 1, self.transport.to)
        # (3) union of paths: only the new product's files differ; every other catalog record is the baseline record
        after = self.tree()
        changed = {rel for rel in baseline.keys() | after.keys() if baseline.get(rel) != after.get(rel)}
        new_pictures = {rel for rel in after.keys() - baseline.keys()}
        self.assertEqual(len(new_pictures), 1, new_pictures)
        self.assertTrue(next(iter(new_pictures)).startswith("assets/products/photo-"), new_pictures)
        self.assertEqual(baseline.keys() - after.keys(), set())
        self.assertEqual(changed, {"catalog-products.js"} | new_pictures)
        records = catalog_records(after["catalog-products.js"])
        [pid] = records.keys() - base_catalog.keys()
        self.assertEqual({k: v for k, v in records.items() if k != pid}, base_catalog)
        self.assertIn(f'"sellingPrice": "{PRICE} each"', records[pid])
        self.assert_private_stays_private([(rel, after[rel]) for rel in sorted(changed)])
        # (4b) stale served bytes: the change is not confirmed and no `Posted:` goes out
        self.served = baseline["index.html"]
        self.settle()
        self.run_job()
        self.assertEqual(self.entry()["state"], "pushed")
        self.assertEqual(self.posted(), [])
        # (4c) an undo while the change is still being checked: G is told it cannot go yet, and nothing is pushed
        self.now += timedelta(seconds=61)
        self.assertEqual(self.say("undo"), "proposed")
        self.assertEqual(self.say(f"yes {self.proposed()}"), "approved")
        self.run_job()
        self.assertEqual(self.push_calls, 1)
        self.assertIn(STILL_CHECKED, self.texts())
        self.assertNotIn(UNDO_NOT_LIVE_LINE, " ".join(self.texts()))
        # (4d) the matching served bytes release `Posted:` exactly once
        self.served = None
        self.settle()
        self.run_job()
        self.assertEqual(self.entry()["state"], "live")
        self.settle()
        self.run_job()
        self.assertEqual(self.posted(), [f"Posted: https://theavocadoman.com/?item={pid}#market (say undo to take it down)"])
        # chat undo + its coded yes: one more push and the whole website is the baseline again
        self.now += timedelta(seconds=61)
        self.assertEqual(self.say("undo"), "proposed")
        self.assertEqual(self.say(f"yes {self.proposed()}"), "approved")
        self.assertEqual(self.push_calls, 2)
        self.settle()
        self.assertEqual(self.tree(), baseline)
        self.assertEqual([(j["kind"], j["state"]) for j in self.live.books.journals()], [("change", "live"), ("undo", "live")])
        self.run_job()
        self.assert_private_stays_private()
        self.assert_only_the_initiating_chat()

    def test_a_listing_that_never_landed_has_nothing_to_undo_and_nothing_is_pushed(self):
        baseline = self.tree()
        code, _change, _card = self.card()
        Path(self.cfg["stopFile"]).write_text("")
        self.assertEqual(self.say(f"yes {code}"), "approved")
        self.run_job()
        self.settle()
        self.assertEqual((self.push_calls, self.tree()), (0, baseline))
        self.assertIn(COULD_NOT_SAVE, self.texts())  # the NPP reply to any failed apply; the books say why (STOP)
        Path(self.cfg["stopFile"]).unlink()
        self.now += timedelta(seconds=61)
        self.assertEqual(self.say("undo"), "no-target")  # no undo draft at all: not an UNDO_NOT_LIVE refusal of a pushed change
        self.run_job()
        self.assertEqual(self.proposed(), None)
        self.assertEqual(self.texts()[-1], "There's nothing to undo.")
        self.assertEqual((self.push_calls, self.tree(), self.posted()), (0, baseline, []))
        self.assertEqual(self.live.books.journals(), [])
        self.assert_only_the_initiating_chat()

    # R7 --------------------------------------------------------------------------------------------------------------
    def test_partial_failure_unconfirmed_fence_resolve_then_the_bound_undo_takes_down_exactly_that_listing(self):
        # an earlier change that went live the same day through the same editor (the listing's undo must never take it back)
        earlier = self.site_editor.prepare([la.maker_op(), la.product_op(self.sha)])
        self.assertEqual(earlier["result"], "ok", earlier)
        self.assertEqual(self.site_editor.apply(earlier["draft"]["change_id"], earlier["draft"]["draft_hash"])["result"], "applied")
        self.settle()
        self.assertEqual(self.entry()["state"], "live")
        before_listing = self.tree()
        # the session fence: today's cap = caps used + 1 (MONDAY-PLAN B rule d)
        self.cfg["dailyCap"] = self.live.operate("status")["caps_used"] + 1
        code, change, _card = self.card()
        self.assertEqual(self.say(f"yes {code}"), "approved")
        self.run_job()
        self.assertEqual(self.push_calls, 2)
        # the live check never sees the listing within verifyMinutes -> unconfirmed (landed, not settled)
        self.served = before_listing["index.html"]
        self.now += timedelta(minutes=self.cfg["verifyMinutes"] + 1)
        self.settle()
        self.run_job()
        self.assertEqual(self.entry()["state"], "unconfirmed")
        self.assertEqual(self.posted(), [])
        self.assertIn(NOT_SEEN_YET, self.texts())
        # FENCE: with STOP present neither the chat undo nor revert-last pushes anything
        Path(self.cfg["stopFile"]).write_text("")
        self.now += timedelta(seconds=61)
        self.assertEqual(self.say("undo"), "proposed")
        self.assertEqual(self.say(f"yes {self.proposed()}"), "approved")
        self.run_job()
        self.assertEqual(self.texts()[-1], PAUSED)
        reverted = self.live.operate("revert-last")
        self.assertEqual(reverted, {"result": "refused", "reason": "live changes are stopped right now. The website is unchanged."})
        self.assertEqual(self.push_calls, 2)
        # the operator reads the served bytes of the listing (they match now) and resolves it as live
        self.served = None
        listing = next(j for j in self.live.books.journals() if j["change_id"] == change)
        self.assertTrue(self.live.live_matches(listing))
        self.assertEqual(self.live.operate("resolve", change, resolution="live")["result"], "ok")
        self.assertEqual(self.live.operate("status")["open"], [])
        Path(self.cfg["stopFile"]).unlink()
        # a second forward change is refused by the session cap; nothing is pushed
        other = self.site_editor.prepare([la.product_op(self.sha, name="Pear jam")])
        self.assertEqual(other["result"], "ok", other)
        refused = self.site_editor.apply(other["draft"]["change_id"], other["draft"]["draft_hash"])
        self.assertEqual(refused["result"], "refused", refused)
        self.assertIn("today's limit", json.dumps(refused))
        self.assertEqual(self.push_calls, 2)
        # the BOUND chat undo (cap-exempt) takes down exactly the listing; the earlier change stays on the website
        self.now += timedelta(seconds=121)
        self.assertEqual(self.say("undo"), "proposed")
        self.assertEqual(self.say(f"yes {self.proposed()}"), "approved")
        self.run_job()
        self.assertEqual(self.push_calls, 3)
        self.settle()
        undo = self.entry()
        self.assertEqual((undo["kind"], undo["orig"], undo["state"]), ("undo", change, "live"))
        self.assertEqual(self.tree(), before_listing)
        self.assertIn(b"Quince jam", self.site_file("catalog-products.js"))
        self.assertEqual([j["kind"] for j in self.live.books.journals()], ["change", "change", "undo"])
        self.assert_only_the_initiating_chat()

    # MONDAY-PLAN rev 3 fence ------------------------------------------------------------------------------------------
    def test_session_fence_stop_held_except_the_two_admitted_yes_windows(self):
        """STOP is present for the whole session except while G says yes to the admitted card and to its admitted undo."""
        baseline, stop = self.tree(), Path(self.cfg["stopFile"])
        stop.write_text("")
        code, change, _card = self.card()  # the card is built and delivered under STOP; nothing can be pushed
        draft = self.site_editor._draft(change)  # admission: the exact draft behind G's code is the one item, nothing else
        self.assertEqual([c["op"] for c in draft["ops"]], ["product.add"])
        self.assertEqual([r["after"]["name"] for r in draft["records"]], [READING["item"]])
        stop.unlink()  # window 1 opens
        self.assertEqual(self.say(f"yes {code}"), "approved")
        self.run_job()
        stop.write_text("")  # window 1 closes as soon as the push landed
        self.assertEqual((self.push_calls, self.entry()["change_id"], self.entry()["state"]), (1, change, "pushed"))
        self.settle()  # the live check still settles under STOP and G gets the link once
        self.run_job()
        self.assertEqual(self.entry()["state"], "live")
        self.assertEqual(len(self.posted()), 1)
        self.now += timedelta(seconds=61)
        self.assertEqual(self.say("undo"), "proposed")  # the undo draft is made under STOP
        undo = self.site_editor._draft(self.conv.db.execute("SELECT change_id FROM drafts WHERE state = 'proposed'").fetchone()[0])
        self.assertEqual(undo["ops"], [{"op": "history.revert", "args": {"changeId": change}}])  # admission: bound to the listing
        stop.unlink()  # window 2 opens
        self.assertEqual(self.say(f"yes {self.proposed()}"), "approved")
        self.run_job()
        stop.write_text("")  # window 2 closes
        self.settle()
        self.assertEqual(self.push_calls, 2)
        self.assertEqual(self.tree(), baseline)
        self.assertEqual([(j["kind"], j["state"]) for j in self.live.books.journals()], [("change", "live"), ("undo", "live")])
        self.assert_only_the_initiating_chat()


for _name in dir(la.LiveAddEndToEnd):  # the inherited release / live-add tests run in their own modules
    if _name.startswith("test") and _name not in FirstRealListing.__dict__:
        setattr(FirstRealListing, _name, None)


if __name__ == "__main__":
    unittest.main()
