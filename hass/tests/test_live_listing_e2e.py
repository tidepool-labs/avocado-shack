"""Monday R1b: G's first real listing through the REAL listing pipeline, the real chat and the real release engine, offline.

G (the primary owner chat) sends a photo with a caption that also carries a private cost and stock count. The REAL NPP stages
(hass.npp.stages.ProductionStages via npp.stages_for: real S2/S3 plan, real Writer, real editor candidate through the
SiteEditor, real card capture with card evidence, real validate.listing) build the card; only the external edges are fixed:
the S2 identify read (the taped reading of the same photo), web research (refused), the edit mapper (refused) and the remote
copy selector (none: the Writer's local wording). The coded yes goes through the SiteEditor to the real LiveEditor, the real
site build and one push to a disposable local bare remote; the live check reads the served bytes through an injected fetch.
Checked (answers the checker RETURN on #662 at bc9807ff, items 1-4, and MONDAY-PLAN R7):
  1. card name, description and price/unit come from the real assembly; cost and stock appear in no reply, card text, card
     evidence, OCR of the card, draft record, published file or release journal: a text check (any wording: digits with or
     without separators, number words, "Stock: n", "n units") and an independent field check (no stock/cost/quantity field
     anywhere in a saved JSON document), both with a negative control (PrivacyCheckControls);
  2. every message (card, Saved, Posted, undo) goes to the initiating chat only;
  3. the published tree differs from the baseline exactly in the new product's files, over the UNION of paths, every catalog
     record except the new id is byte-for-byte the baseline record; the new served card carries the approved name and
     description and scripts-off price, and points at the new picture, whose served bytes are G's photo;
  4. stale served bytes withhold `Posted:`; matching bytes release it exactly once; an undo while the change is still being
     checked is answered "still being checked" and pushes nothing; a listing that never landed (STOP at the yes) has no undo
     at all ("There's nothing to undo.", no undo draft, no release record) - not the UNDO_NOT_LIVE refusal;
  R7. an unknown live result under the session fence (STOP present, mode live): the chat undo and the operator's own
     `publish_live.py revert-last` refuse without a push; the operator's own `publish_live.py resolve <cid> --as live` (the real
     CLI main on a real 0600 host.json) after a served-bytes read; with dailyCap at caps_used+1 a second forward change from
     chat is refused in the undo window; `undo <listing code>` takes down exactly the listing while an earlier chat change
     stays live.
  Fence (MONDAY-PLAN rev 3): STOP held all session except the two attended windows for G's yes of the admitted card and of
     its admitted undo; an approval given outside a window is spent and never lands later; the admission read shows the one
     admitted draft; the card is built under STOP, the live check settles under STOP, the undo is bound to the listing.
  Selection: with a NEWER chat change live, bare `undo` would take that one; `undo <listing code>` takes down only the listing.
Needs the real card renderer (Node 22 + Playwright); skipped with the reason where it is not set up.
Run: python3 -B -m unittest hass.tests.test_live_listing_e2e -v
"""
import contextlib
from datetime import timedelta
import hashlib
import html
import io
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
from unittest import mock

from hass import conversation, editor, host, npp, preview, publish_live, sandbox_editor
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
PRICE, COST, STOCK = "12.34", "6.17", "389"
CAPTION = f"paid ${COST}, got {STOCK} bags, sell ${PRICE} each"
# Text check: the private values in any wording a leak could take. Bounded by non-alphanumerics, so a hash, an id or a clock
# time (":23.389000") never matches, while "389 bags", "Stock: 389", "389 units available" and {"stock": 389} all do.
_NB, _NA = r"(?<![0-9A-Za-z.,])", r"(?![0-9A-Za-z])"
PRIVATE_PATTERNS = tuple(re.compile(p, re.I) for p in (
    _NB + r"6[.,]?17" + _NA,                             # the cost: 6.17, 6,17, 617
    _NB + STOCK + _NA,                                   # the stock count, whatever words are around it
    r"six\s+(dollars\s+)?(and\s+)?seventeen",
    r"three[\s-]+hundred[\s-]+(and\s+)?eighty[\s-]+nine"))
# Field check (independent of the values): no field that holds a stock, cost or quantity, anywhere in a JSON document.
PRIVATE_FIELD = re.compile(r"stock|cost|qty|quantit|on[\s_-]?hand|inventory|wholesale|paid", re.I)


def private_leaks(*texts):
    return [(p.pattern, t[:80]) for t in texts for p in PRIVATE_PATTERNS if p.search(t)]


def private_fields(*docs):
    found = []

    def walk(node, path):
        if isinstance(node, dict):
            for key, value in node.items():
                empty = value is None or isinstance(value, (str, list, dict)) and not value
                if PRIVATE_FIELD.search(str(key)) and not empty:
                    found.append(f"{path}.{key}")
                walk(value, f"{path}.{key}")
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, f"{path}[{i}]")
    for i, doc in enumerate(docs):
        walk(doc, f"doc{i}")
    return found


class PrivacyCheckControls(unittest.TestCase):
    """Negative control for both privacy checks (no renderer needed): each leak form is caught, clean text is not."""

    def test_the_text_check_catches_every_wording_and_passes_ids_hashes_and_times(self):
        for leak in ('{"stock": 389}', "Stock: 389", "389 units available", "389 bags", "389 in stock", "we have 389",
                     "paid $6.17", "6,17", "617 cents", "three hundred eighty-nine", "six dollars and seventeen"):
            with self.subTest(leak=leak):
                self.assertTrue(private_leaks(leak), leak)
        clean = ("Ridge Roast Dark Coffee, 12.34 each", "2026-11-28T18:00:23.389000+00:00", "chg-3389a1b2c3d4",
                 "photo-product-175", "sha 6170abc", "13890 steps", "1,389")
        self.assertEqual(private_leaks(*clean), [])

    def test_the_field_check_catches_structured_fields_whatever_their_value(self):
        for doc in ({"stock": 389}, {"item": {"onHand": "12"}}, [{"Quantity": 0}], {"unitCost": "4.00"}, {"x": [{"inventory": [1]}]}):
            with self.subTest(doc=doc):
                self.assertTrue(private_fields(doc), doc)
        self.assertEqual(private_fields({"name": "x", "sellingPrice": "12.34 each", "stockPhoto": None, "tags": []}), [])


PEAR = "New pear jam from Test Orchard in Paso Robles, goes on the pantry shelf"
STILL_CHECKED = ("The last change is still being checked, so I can't send another one yet. Graham has been told. "
                 "Nothing changed on the website.")
UNDO_NOT_LIVE_LINE = "never went on the website"
COULD_NOT_SAVE = "I couldn't save that card. Nothing changed. Please send the photo again for a fresh card."
PAUSED = "Changes to the website are paused right now. Graham will say when they are back. Nothing changed on the website."
NOT_SEEN_YET = "I sent that change to the website, but I can't see it there yet. Graham has been told."
CAP_REACHED = "I've reached today's limit for website changes. Please send it again tomorrow. Nothing changed on the website."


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
        self.host_path = self.host_file()
        # The SiteEditor is bound to the host config's recorded target identities (host.site_gate), as host.make_worker binds
        # it, so the operator's own CLI (which rebuilds the same gate from host.json) accepts this fixture's release records.
        # It reads the wall clock, as on the host (host.make_worker gives it the same clock the release engine's
        # writer re-run reads: LiveEditor.apply -> conversation.Editor.apply -> editor.apply re-runs the ops on the wall clock,
        # and refuses the yes as stale if that re-run differs from the saved card, e.g. a new shop day since the card).
        self.site_editor = sandbox_editor.SiteEditor(self.repo.state, host.site_gate(host.load_host(self.host_path)),
                                                     lambda: self.live, registry=self.live.registry)
        self.scheduler, self.transport, self.serial = Scheduler(), _Chats(), 0
        self.reads = []
        chat_ops = {"ops": [la.maker_op(), la.product_op(self.sha)], "revises": None}  # an ordinary chat change (Quince jam)
        pear_ops = {"ops": [la.product_op(self.sha, name="Pear jam")], "revises": None}  # one more, on the same maker
        self.conv = conversation.Conversation(
            self.repo.state, self.site_editor, conversation.FixtureInterpreter({la.SAID: chat_ops, PEAR: pear_ops}), lambda: self.now,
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

    # the operator's own command -------------------------------------------------------------------------------------
    def host_file(self):
        """A real 0600 host.json for this fixture: live mode, the fixture's release block (its STOP file, cap, verify time)."""
        data = {"state": str(self.repo.state), "secretFile": str(self.root / "no-secret"), "listen": "127.0.0.1:8795",
                "allowedPeers": ["127.0.0.1"], "approvals": "live", "live": ["site"], "runtimeCommit": "0" * 40,
                "interpreter": {"url": "http://127.0.0.1:11434", "model": "m"}, "previewer": True, "pictures": True,
                "release": dict(self.cfg)}
        path = self.hostdir / "host.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, json.dumps(data).encode())
        os.close(fd)
        return path

    def operator(self, *argv):
        """`python3 hass/publish_live.py <argv> --host host.json`: the real CLI main (host.json load, mode policy, the recorded-
        target guard, operate, output filter) on the current host.json. Only the release engine's git, fetch and clock are
        this fixture's (the disposable remote and its served bytes). Returns (exit code, printed JSON)."""
        self.host_file()  # the session's current release settings (e.g. the session cap)
        real = publish_live.LiveEditor

        def engine(state, release, hostdir):
            return real(state, release, hostdir, registry=self.live.registry, clock=lambda: self.now, sleep=self.wait,
                        git=self.wrapper, fetch=self.fetch)
        out = io.StringIO()
        with mock.patch.object(publish_live, "LiveEditor", engine), contextlib.redirect_stdout(out):
            code = publish_live.main([*argv, "--host", str(self.host_path)])
        return code, json.loads(out.getvalue())

    def chat_change(self, text=la.SAID):
        """An ordinary change from G's chat, approved with its code and live. Returns its code."""
        self.now += timedelta(seconds=121)
        self.assertEqual(self.say(text), "proposed", self.transport.to)
        code = self.proposed()
        self.assertEqual(self.say(f"yes {code}"), "approved")
        self.run_job()
        self.settle()
        self.run_job()
        self.assertEqual(self.entry()["state"], "live")
        return code

    def waiting(self):
        """The admission read: every code in G's chat still waiting for a yes (chat drafts and listing cards out)."""
        drafts = [r[0] for r in self.conv.db.execute("SELECT code FROM drafts WHERE state = 'proposed' ORDER BY row_id")]
        cards = [f"{r[0]}-{r[1]}" for r in self.conv.db.execute(
            "SELECT job_id, current_version FROM npp_jobs WHERE state = 'card_out' ORDER BY rowid")]
        return drafts + cards

    def undo_code(self, change):
        """The receipt read: the code G's chat knows the landed listing by (its saved change, bound by change_id)."""
        [code] = [r[0] for r in self.conv.db.execute("SELECT code FROM drafts WHERE change_id = ?", (change,))]
        return code

    def undo_target(self):
        """The change the waiting undo draft would take back."""
        cid = self.conv.db.execute("SELECT change_id FROM drafts WHERE state = 'proposed'").fetchone()[0]
        [op] = self.site_editor._draft(cid)["ops"]
        self.assertEqual(op["op"], "history.revert")
        return op["args"]["changeId"]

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
        return private_leaks(*texts)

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
        documents = [json.loads(t) for t in drafts + books if t.lstrip().startswith(("{", "["))]
        catalog = [json.loads(r) for rel, data in published if rel == "catalog-products.js" for r in catalog_records(data).values()]
        self.assertTrue(len(documents) >= len(drafts))
        self.assertEqual(private_fields(*documents, *catalog), [])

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
        self.assertEqual(private_fields(listing, draft), [])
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
        self.assertEqual(changed, {"catalog-products.js", "index.html"} | new_pictures)
        records = catalog_records(after["catalog-products.js"])
        [pid] = records.keys() - base_catalog.keys()
        self.assertEqual({k: v for k, v in records.items() if k != pid}, base_catalog)
        # Both public representations retain the approved selling price, not cost or stock.
        served = json.loads(records[pid])
        self.assertEqual((served["name"], served["description"], served["sellingPrice"]),
                         (product["name"], product["description"], f"{PRICE} each"))
        self.assertEqual(served["name"], listing["name"])
        photo = f"assets/products/photo-{hashlib.sha256(PHOTO).hexdigest()[:16]}.jpg"
        self.assertEqual((served["image"], new_pictures), (photo, {photo}))
        _, anchor, rest = after["index.html"].decode().partition(f'<article data-product-id="{pid}"')
        self.assertTrue(anchor, "the approved listing is in the initial HTML")
        card = rest.split("</article>", 1)[0]
        for value in (served["name"], served["description"], photo):
            self.assertIn(html.escape(value), card)
        self.assertIn(f'<noscript><p class="product-meta product-price">${PRICE} each</p></noscript>', card)
        self.assertEqual(after[photo], PHOTO)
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
        # The writer's settings still name the former address here: `release.liveUrl` alone decides.
        self.assertEqual(self.posted(), [f"Posted: https://www.avoshack.com/?item={pid}#market (say undo to take it down)"])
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
    def test_partial_failure_unconfirmed_fence_operator_resolve_then_undo_by_code_takes_down_exactly_that_listing(self):
        stop = Path(self.cfg["stopFile"])
        # an earlier change that went live the same day FROM G's CHAT: eligible for undo, it must never be selected
        earlier = self.chat_change()
        before_listing = self.tree()
        # the session fence: today's cap = caps used + 1 (MONDAY-PLAN B rule d), read with the operator's own status
        code_, status = self.operator("status")
        self.assertEqual((code_, status["open"]), (0, []))
        self.cfg["dailyCap"] = status["caps_used"] + 1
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
        # FENCE (STOP present, mode stays live): neither the chat undo nor the operator's revert-last pushes anything
        stop.write_text("")
        self.now += timedelta(seconds=61)
        self.assertEqual(self.say(f"undo {self.undo_code(change)}"), "proposed")
        self.assertEqual(self.undo_target(), change)
        self.assertEqual(self.say(f"yes {self.proposed()}"), "approved")
        self.run_job()
        self.assertEqual(self.texts()[-1], PAUSED)
        self.assertEqual(self.operator("revert-last"), (1, {
            "result": "refused", "reason": "live changes are stopped right now. The website is unchanged."}))
        self.assertEqual(self.operator("status")[1]["open"], [{"change_id": change, "state": "unconfirmed"}])
        self.assertEqual(self.push_calls, 2)
        # the operator reads the served bytes of the listing (they match now) and resolves it with the real CLI, under STOP
        self.served = None
        listing = next(j for j in self.live.books.journals() if j["change_id"] == change)
        self.assertTrue(self.live.live_matches(listing))
        result_code, resolved = self.operator("resolve", change, "--as", "live")
        self.assertEqual((result_code, resolved["result"], resolved["change_id"]), (0, "ok", change))
        code_, status = self.operator("status")
        self.assertEqual((status["open"], status["caps_used"]), ([], self.cfg["dailyCap"]))  # nothing forward can go today
        self.assertEqual(next(j for j in self.live.books.journals() if j["change_id"] == change)["state"], "live")
        stop.unlink()  # window 2 (the undo) opens
        # a second forward change from G's chat in that window is refused by the session cap; nothing is pushed
        self.now += timedelta(seconds=121)
        books_before = self.live.books.journals()
        self.assertEqual(self.say(PEAR), "proposed", self.texts()[-1:])
        self.assertEqual(self.say(f"yes {self.proposed()}"), "approved")
        self.run_job()
        self.assertEqual(self.texts()[-1], CAP_REACHED)
        self.assertEqual((self.push_calls, self.live.books.journals()), (2, books_before))
        self.assertNotIn(b"Pear jam", self.site_file("catalog-products.js"))
        # `undo <listing code>` (cap-exempt) takes down exactly the listing; the earlier chat change stays on the website
        self.now += timedelta(seconds=121)
        self.assertEqual(self.say(f"undo {self.undo_code(change)}"), "proposed")
        self.assertEqual(self.undo_target(), change)
        self.assertEqual(self.say(f"yes {self.proposed()}"), "approved")
        self.run_job()
        stop.write_text("")  # window 2 closes
        self.assertEqual(self.push_calls, 3)
        self.settle()
        undo = self.entry()
        self.assertEqual((undo["kind"], undo["orig"], undo["state"]), ("undo", change, "live"))
        self.assertEqual(self.tree(), before_listing)
        self.assertIn(b"Quince jam", self.site_file("catalog-products.js"))
        self.assertEqual([j["kind"] for j in self.live.books.journals()], ["change", "change", "undo"])
        self.assertNotEqual(earlier, code)
        self.assert_only_the_initiating_chat()

    # MONDAY-PLAN rev 3 fence ------------------------------------------------------------------------------------------
    def test_session_fence_stop_held_except_the_two_admitted_yes_windows(self):
        """STOP is present for the whole session except while G says yes to the admitted card and to its admitted undo; an
        approval given outside a window is spent and never lands later."""
        baseline, stop = self.tree(), Path(self.cfg["stopFile"])
        stop.write_text("")
        # a change that is NOT admitted: proposed and approved in G's chat while STOP is present -> refused, nothing pushed
        self.assertEqual(self.say(la.SAID), "proposed")
        other = self.proposed()
        self.assertEqual(self.say(f"yes {other}"), "approved")
        self.run_job()
        self.assertEqual(self.texts()[-1], PAUSED)
        code, change, _card = self.card()  # the card is built and delivered under STOP; nothing can be pushed
        draft = self.site_editor._draft(change)  # admission: the exact draft behind G's code is the one item, nothing else
        self.assertEqual([c["op"] for c in draft["ops"]], ["product.add"])
        self.assertEqual([r["after"]["name"] for r in draft["records"]], [READING["item"]])
        self.assertEqual(self.waiting(), [code])  # the admission read: the refused approval is spent, only the card waits
        self.assertEqual(self.push_calls, 0)
        stop.unlink()  # window 1 opens
        self.assertEqual(self.say(f"yes {code}"), "approved")
        self.run_job()
        stop.write_text("")  # window 1 closes as soon as the push landed
        self.assertEqual((self.push_calls, self.entry()["change_id"], self.entry()["state"]), (1, change, "pushed"))
        self.assertNotIn(b"Quince jam", self.site_file("catalog-products.js"))  # the spent approval did not ride along
        self.settle()  # the live check still settles under STOP and G gets the link once
        self.run_job()
        self.assertEqual(self.entry()["state"], "live")
        self.assertEqual(len(self.posted()), 1)
        self.assertNotEqual(self.say(f"yes {other}"), "approved")  # and it cannot be approved again
        self.now += timedelta(seconds=61)
        self.assertEqual(self.say(f"undo {self.undo_code(change)}"), "proposed")  # the undo draft is made under STOP
        self.assertEqual(self.undo_target(), change)  # admission: bound to the listing
        stop.unlink()  # window 2 opens
        self.assertEqual(self.say(f"yes {self.proposed()}"), "approved")
        self.run_job()
        stop.write_text("")  # window 2 closes
        self.settle()
        self.assertEqual(self.push_calls, 2)
        self.assertEqual(self.tree(), baseline)
        self.assertEqual([(j["kind"], j["state"]) for j in self.live.books.journals()], [("change", "live"), ("undo", "live")])
        self.assert_only_the_initiating_chat()

    # selection by receipt ---------------------------------------------------------------------------------------------
    def test_undo_by_the_listing_code_takes_down_only_the_listing_when_a_newer_chat_change_is_live(self):
        code, change, _card = self.card()
        self.assertEqual(self.say(f"yes {code}"), "approved")
        self.run_job()
        self.settle()
        self.run_job()
        self.assertEqual(self.entry()["state"], "live")
        newer = self.chat_change()  # a newer, equally eligible chat change goes live after the listing
        after_both = self.tree()
        newer_change = self.entry()["change_id"]
        self.now += timedelta(seconds=121)
        self.assertEqual(self.say("undo"), "proposed")  # bare undo would take the NEWER change back ...
        self.assertEqual(self.undo_target(), newer_change)
        self.assertEqual(self.say(f"no {self.proposed()}"), "rejected")
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.say(f"undo {self.undo_code(change)}"), "proposed")  # ... the listing's code selects the listing
        self.assertEqual(self.undo_target(), change)
        self.assertEqual(self.say(f"yes {self.proposed()}"), "approved")
        self.run_job()
        self.settle()
        undo = self.entry()
        self.assertEqual((undo["kind"], undo["orig"], undo["state"]), ("undo", change, "live"))
        catalog = self.site_file("catalog-products.js")
        self.assertIn(b"Quince jam", catalog)  # the newer chat change is still on the website
        self.assertNotIn(READING["item"].encode(), catalog)
        self.assertEqual(after_both.keys() - self.tree().keys(),
                         {f"assets/products/photo-{hashlib.sha256(PHOTO).hexdigest()[:16]}.jpg"})
        self.assertNotEqual(newer, code)
        self.assert_only_the_initiating_chat()


for _name in dir(la.LiveAddEndToEnd):  # the inherited release / live-add tests run in their own modules
    if _name.startswith("test") and _name not in FirstRealListing.__dict__:
        setattr(FirstRealListing, _name, None)


if __name__ == "__main__":
    unittest.main()
