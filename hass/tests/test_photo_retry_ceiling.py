"""Offline cleanup claims: synthetic originals and a fake image service."""
import io
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from hass import media, photo_polish as polish
from hass.simple import route

try:
    from PIL import Image
except ImportError:
    Image = None


@unittest.skipIf(Image is None, "Pillow is not installed")
class RetryCeiling(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.calls = []

    def photo(self, colour):
        assert Image is not None  # class is skipped without Pillow
        image = io.BytesIO()
        Image.new("RGB", (640, 640), colour).save(image, "JPEG")
        return media.store_original(self.root, image.getvalue(), received_at="2026-12-26T12:00:00-08:00",
                                    source="fixture")["sha256"]

    def outage(self, src, out, timeout):
        self.calls.append(src.stem)
        return {"ok": False, "code": "timeout"}

    def start(self, sha, transport=None):
        return polish.start(self.root, sha, new_item=True, transport=transport or self.outage)

    def finish(self, worker):
        self.assertIsNotNone(worker)
        worker.join(5)
        self.assertFalse(worker.is_alive())

    def test_repeated_outages_stop_after_two_retries_for_this_photo_only(self):
        sha = self.photo("red")
        folder = polish._folder(self.root, sha)
        saved = {}
        for attempt in range(3):
            self.finish(self.start(sha))
            self.assertEqual(polish.latest(self.root, sha), attempt)
            self.assertEqual((polish.decision(self.root, sha) or {}).get("code"), "timeout")
            path = folder / (polish._stem(sha, attempt) + ".json")
            saved[path] = path.read_bytes()
        self.assertIsNone(self.start(sha))
        self.assertEqual(self.calls, [sha] * 3)
        self.assertEqual({path: path.read_bytes() for path in saved}, saved)
        other = self.photo("green")
        self.finish(self.start(other))
        self.assertEqual(self.calls, [sha] * 3 + [other])
        self.assertEqual(polish.latest(self.root, other), 0)

    def test_interrupted_retry_consumes_its_slot_without_overwriting(self):
        sha = self.photo("red")
        self.finish(self.start(sha))
        folder = polish._folder(self.root, sha)
        first = (folder / f"{sha}.json").read_bytes()

        def interrupted(src, out, timeout):
            # Simulate interruption after the call but before any result file is linked.
            self.calls.append(src.stem)
            raise SystemExit

        self.finish(self.start(sha, interrupted))
        self.assertEqual(polish.latest(self.root, sha), 0)
        self.assertIsNone(polish.decision(self.root, sha, attempt=1))
        claim = folder / f"{sha}.try-1.json"
        interrupted_bytes = claim.read_bytes()
        self.finish(self.start(sha))
        self.assertEqual(polish.latest(self.root, sha), 2)
        self.assertIsNone(self.start(sha))
        self.assertEqual(self.calls, [sha] * 3)
        self.assertEqual((folder / f"{sha}.json").read_bytes(), first)
        self.assertEqual(claim.read_bytes(), interrupted_bytes)
        self.assertEqual(media.verify_store(self.root)["result"], "ok")

    def test_orphan_in_the_last_slot_is_not_reused_or_adopted(self):
        sha = self.photo("red")
        self.finish(self.start(sha))
        self.finish(self.start(sha))
        orphan = polish._folder(self.root, sha) / f"{sha}.try-2.check.jpg"
        media._write_new(orphan, b"interrupted output")
        self.assertIsNone(self.start(sha))
        self.assertEqual(self.calls, [sha] * 2)
        self.assertEqual(orphan.read_bytes(), b"interrupted output")
        self.assertIsNone(polish.to_check(self.root, sha, attempt=2))

    def test_pending_retry_is_not_started_again_or_used_as_a_decision(self):
        sha = self.photo("red")
        self.finish(self.start(sha))
        pending, release = threading.Event(), threading.Event()

        def slow(src, out, timeout):
            pending.set()
            release.wait(5)
            return self.outage(src, out, timeout)

        worker = self.start(sha, slow)
        self.assertIsNotNone(worker)
        try:
            self.assertTrue(pending.wait(5))
            self.assertIsNone(self.start(sha))
            # A separate process has no entry in this in-memory set. The file lock still refuses it.
            with mock.patch.object(polish, "_running", set()):
                self.assertIsNone(self.start(sha))
            self.assertEqual(polish.latest(self.root, sha), 0)
            self.assertIsNone(polish.decision(self.root, sha, attempt=1))
        finally:
            release.set()
            self.finish(worker)
        self.assertEqual(self.calls, [sha] * 2)
        self.assertEqual(polish.latest(self.root, sha), 1)

    def test_retake_keeps_settled_reason_until_other_generation_finishes(self):
        sha = self.photo("red")
        self.assertTrue(polish._settle(self.root, sha, "house", "colour"))
        conv = SimpleNamespace(settings={"houseRender": True, "photo_polish": True, "mediaRoot": self.root},
                               _problem=mock.Mock())

        def answer():
            state = {"turns": [{"owner": "This is the front photo"}]}
            listing = {"photo": sha, "intake": {}}
            with mock.patch.object(route, "_say"), mock.patch("hass.skills.intake_simple.preview", return_value="Preview"):
                self.assertEqual(route._retake(conv, state, SimpleNamespace(name="add_product"), {}, listing,
                                               new_photos=False), "question")
            question = state["question"]
            assert isinstance(question, str)
            return question

        settled = answer()
        self.assertTrue(settled.startswith("The cleanup changed the product's colour."), settled)
        # The new writer reserves an actual durable retry. The other process uses
        # only disk state to choose what it tells the owner while that retry runs.
        reservation = polish._claim_attempt(self.root, sha, new_item=True, replacement=False)
        assert reservation is not None
        attempt, _ = reservation
        self.assertEqual(attempt, 1)
        claim = polish._folder(self.root, sha) / f"{sha}.try-1.json"
        before = claim.read_bytes()
        self.assertEqual(answer(), settled)
        self.assertEqual(claim.read_bytes(), before)
        self.assertTrue(polish._settle(self.root, sha, "house", "timeout", attempt=attempt, replace_claim=True))
        completed = answer()
        self.assertTrue(completed.startswith("Photo cleanup isn't available right now."), completed)

    def test_replacement_turns_share_the_ceiling_and_keep_gate_rejections(self):
        sha = self.photo("red")
        transport = mock.Mock(side_effect=self.outage)
        conv = SimpleNamespace(settings={"houseRender": True, "photo_polish": True, "mediaRoot": self.root},
                               log=None, polish_transport=transport)
        for count in (1, 2, 3, 3):
            route._polish_wait(conv, [{"op": "product.set_photo", "args": {"photo": sha}}], single=True)
            self.assertEqual(transport.call_count, count)
        transport.listing_edit.assert_not_called()
        transport.retry_edit.assert_not_called()
        transport.colour_edit.assert_not_called()

        rejected = self.photo("green")
        self.assertTrue(polish._settle(self.root, rejected, "house", "colour", verdict=True))
        route._polish_wait(conv, [{"op": "product.set_photo", "args": {"photo": rejected}}])
        self.assertEqual(self.calls, [sha] * 3)
