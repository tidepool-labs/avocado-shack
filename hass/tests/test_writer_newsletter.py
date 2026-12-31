"""An existing writer's newsletter survives a runtime-only upgrade."""

import datetime
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from hass import club_letter, editor, live_policy, newsletter, preview, publish_live, sitegen
from hass.content_model import REPO_ROOT, load_and_validate
from hass.skills import testkit
from hass.tests import test_simple_brain as owner

DAY = datetime.date(2026, 12, 2)
PAGE = sitegen.NEWSLETTER_PAGE
CSS = sitegen.NEWSLETTER_CSS
MAILBOX = 'mike@theavocadoman.com'  # Already public; no sender fixtures from production.


class WriterNewsletter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.content = load_and_validate()
        cls.baseline = sitegen.publish_files(cls.content, REPO_ROOT, today=DAY)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.templates = self.root / 'hass/templates'
        shutil.copytree(REPO_ROOT / 'hass/templates', self.templates)
        shutil.copytree(REPO_ROOT / 'hass/content', self.root / 'hass/content')
        self.site = self.root / sitegen.SITE_PREFIX
        for rel in self.baseline:
            source = REPO_ROOT / sitegen.SITE_PREFIX / rel
            if source.is_file():
                dest = self.site / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, dest)

    def add_sources(self):
        template = self.templates / PAGE
        template.parent.mkdir()
        template.write_text('<meta charset="utf-8">{{home.navHtml}}<p>Fixture letter</p>'
                            '{{newsletter.signupHtml}}{{home.footerLinksHtml}}', encoding='utf-8')
        (self.templates / 'home/newsletter-nav.html').write_text('<nav>Archive</nav>', encoding='utf-8')
        (self.templates / 'home/newsletter-footer.html').write_text('<footer>The shop</footer>', encoding='utf-8')
        (self.site / CSS).write_bytes(b'footer{display:block}\n')

    def build(self):
        return sitegen.publish_files(self.content, self.root, today=DAY)

    def test_existing_writer_carries_both_files_without_changing_other_outputs(self):
        self.assertEqual(self.build(), self.baseline)
        self.add_sources()
        output = self.build()
        self.assertEqual(set(output) - set(self.baseline), {PAGE, CSS})
        page = output.pop(PAGE).decode()
        self.assertIn(sitegen.NO_CLUB_SERVICE_MARKER, page)
        self.assertIn('<nav>Archive</nav>', page)
        self.assertIn('id="subscribe"', page)
        self.assertIn('<footer>The shop</footer>', page)
        self.assertEqual(output.pop(CSS), b'footer{display:block}\n')
        self.assertEqual(output, self.baseline)

    def test_partial_writer_refused_instead_of_dropping_the_page(self):
        self.add_sources()
        (self.site / CSS).unlink()
        with self.assertRaisesRegex(OSError, 'newsletter source missing'):
            self.build()

    def test_symlinked_newsletter_source_refused(self):
        self.add_sources()
        css = self.site / CSS
        css.unlink()
        css.symlink_to(self.site / 'style.css')
        with self.assertRaisesRegex(OSError, 'newsletter source missing or a symlink'):
            self.build()

    def test_content_revision_binds_newsletter_sources(self):
        legacy = editor.content_revision(self.root)
        self.add_sources()
        revision = editor.content_revision(self.root)
        self.assertNotEqual(revision, legacy)
        (self.site / CSS).write_bytes(b'p{display:block}\n')
        self.assertNotEqual(editor.content_revision(self.root), revision)

    def test_mailbox_exception_is_bound_to_exact_already_published_bytes(self):
        approved = f'<a href="mailto:{MAILBOX}">{MAILBOX}</a>'.encode()
        other_mailbox = b'owner-fixture@example.invalid'
        forbidden = (MAILBOX, other_mailbox.decode())
        scan = publish_live.privacy
        self.assertEqual(scan({PAGE: approved}, {PAGE: approved}, 'listing', forbidden), [])
        self.assertIn('owner', scan({PAGE: approved}, {}, 'listing', forbidden))
        self.assertIn('owner', scan({PAGE: approved + b'<p>Changed</p>'}, {PAGE: approved}, 'listing', forbidden))
        self.assertIn('owner', scan({'index.html': approved}, {'index.html': approved}, 'listing', forbidden))
        mixed = approved + other_mailbox
        self.assertIn('owner', scan({PAGE: mixed}, {PAGE: mixed}, 'listing', forbidden))
        self.assertIn('owner', scan({PAGE: approved}, {PAGE: approved}, MAILBOX, forbidden))

    def test_contact_retained_only_for_a_byte_exact_edition_and_its_inverse(self):
        original = f'<article class="newsletter-letter" id="letter"><p>{MAILBOX}</p></article>'
        one = dict(date="2026-12-26", paragraphs=["Hello friends."])
        two = dict(date="2026-12-27", paragraphs=["And welcome back."])
        owner_marker = "PRIVATE-FIXTURE-MARKER"
        forbidden = (MAILBOX, owner_marker)

        def check(old, new, *, tamper=lambda b: b, extra=None, message="edition", claim=None):
            record = dict(collection="store", key="store", before={"newsletters": old}, after={"newsletters": new})
            prior = {PAGE: newsletter.insert(original, old).encode()}
            output = {PAGE: tamper(newsletter.insert(original, new).encode()), **(extra or {})}
            return publish_live.privacy(output, prior, message, forbidden, letter_change=claim or record)

        for old, new in (([], [one]), ([one], [two, one]), ([two, one], [one]), ([one], [])):
            self.assertEqual(check(old, new), [])
            for change in (lambda b: b + b" ", lambda b: b + MAILBOX.encode(),
                           lambda b: b.replace(b"<p>" + MAILBOX.encode(), b"<aside>" + MAILBOX.encode()),
                           lambda b: b.replace(b"friends", b"everyone") + b"<!-- drift -->"):
                self.assertIn("owner", check(old, new, tamper=change))
            self.assertIn("owner", check(old, new, extra={"other.html": MAILBOX.encode()}))
            self.assertIn("owner", check(old, new, message=MAILBOX))
            self.assertIn("owner", check(old, new, claim={"collection":"store", "before": {}, "after": {}}))
            self.assertIn("owner", check(old, new, claim={"collection":"store",
                          "before": {"newsletters": old}, "after": {"newsletters": new, "phone": "changed"}}))
        self.assertIn("owner", check([], [two, one]))  # never apply two editions at once
        self.assertIn("owner", check([one], [two]))  # never drop the preceding edition
        self.assertIn("owner", check([], [dict(one, paragraphs=[owner_marker])]))
        self.assertIn("owner", check([], [one], tamper=lambda b: b.replace(b"Hello friends.", MAILBOX.encode())))


def add_archive(wt, contact=""):
    templates = wt / "hass/templates"
    (templates / PAGE).parent.mkdir()
    (templates / PAGE).write_text(
        '<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        '<link rel="stylesheet" href="/newsletter.css"></head><body><main><h1>Our newsletter</h1>'
        f'<article class="newsletter-letter" id="letter"><h2>Previous letter</h2><p>Our first letter.</p>{contact}</article>'
        '{{newsletter.signupHtml}}</main></body></html>')
    for part in ("nav", "footer"):
        (templates / f"home/newsletter-{part}.html").write_text("<span>Shop</span>")
    (wt / sitegen.SITE_PREFIX / CSS).write_text(".letter-body{max-width:58ch} article{padding:16px}")
    testkit._git(wt, "add", "hass/templates", sitegen.SITE_PREFIX + CSS)
    testkit._git(wt, "commit", "-q", "-s", "-m", "Fixture newsletter archive")


class OwnerLetters(unittest.TestCase):
    say, waiting = owner.Simple.say, owner.Simple.waiting

    def shop(self, *answers):
        chat, brain = owner.Simple.chat(self, *answers)
        add_archive(chat.kit.wt)
        chat.conv.settings["liveSite"] = "fixture.example.invalid"
        return chat, brain

    def test_letter_text(self):
        from hass import install

        chat, brain = self.shop()
        before = (chat.kit.wt / "hass/content/store.json").read_bytes()
        result, instructions = self.say(chat, "Newsletter")
        self.assertEqual(result, "question")
        self.assertIn("Newsletter:", instructions[-1])
        words = "Good evening, friends.\n\nThank you for the lemons & limes."
        status, replies = self.say(chat, "Newsletter: " + words)
        self.assertEqual(status, "proposed", replies)
        card, = self.waiting(chat)
        self.assertIn(words, replies[-1])
        self.assertIn("yes " + card["code"], replies[-1])
        self.assertEqual(before, (chat.kit.wt / "hass/content/store.json").read_bytes())
        draft = chat.conv.editor.show(card["change_id"])["draft"]
        self.assertFalse(live_policy.check(draft))
        rendered = chat.conv.editor.render_draft(card["change_id"])["files"]
        rel = sitegen.SITE_PREFIX + PAGE
        writer_page = chat.kit.wt / rel
        self.assertFalse(writer_page.exists())
        page = rendered[rel].decode()
        self.assertLess(page.index("lemons &amp; limes"), page.index("Our first letter"))
        self.assertEqual(page.count('id="letter"'), 1)
        self.assertEqual(page.count('id="community-newsletter"'), 1)
        self.say(chat, "yes " + card["code"])
        self.assertTrue(writer_page.is_file(), "approval must materialize the newsletter page in the writer")
        self.assertEqual(writer_page.read_bytes(), rendered[rel])
        commit = testkit._git(chat.kit.wt, "rev-parse", "HEAD").strip()
        self.assertEqual(install._site_paths(chat.kit.wt, commit), ([rel], None))
        store = json.loads((chat.kit.wt / "hass/content/store.json").read_text())
        self.assertEqual(store["newsletters"][0]["paragraphs"], words.split("\n\n"))
        self.say(chat, "undo")
        self.say(chat, "yes " + chat.drafts()[-1]["code"])
        self.assertEqual(before, (chat.kit.wt / "hass/content/store.json").read_bytes())
        content = load_and_validate(chat.kit.wt / "hass/content", chat.kit.wt / sitegen.SITE_PREFIX)
        restored = sitegen.newsletter_preview(content, chat.kit.wt, sitegen.shop_today(chat.now))[rel]
        self.assertEqual(writer_page.read_bytes(), restored)
        self.assertFalse(brain.calls)

    def test_mismatched_writer_page_rolls_back_the_first_letter(self):
        from unittest.mock import patch

        chat, _ = self.shop()
        wt = chat.kit.wt
        rel = sitegen.SITE_PREFIX + PAGE
        store = wt / "hass/content/store.json"
        before = store.read_bytes()
        write = sitegen.write_files

        def mismatch(files, root, only=None):
            result = write(files, root, only)
            if Path(root) == wt and rel in result:
                (wt / rel).write_bytes(b"incomplete page")
            return result

        self.assertEqual(self.say(chat, "Newsletter: Hello from the garden.")[0], "proposed")
        card, = self.waiting(chat)
        with patch.object(sitegen, "write_files", side_effect=mismatch):
            self.say(chat, "yes " + card["code"])
        record = chat.conv.editor.show(card["change_id"])["change"]
        self.assertIn(f"generated file out of date: {rel}", record["problems"])
        self.assertEqual(store.read_bytes(), before)
        self.assertFalse((wt / rel).exists())
        self.assertFalse(testkit._git(wt, "status", "--porcelain"))

    def test_subscriber_questions_stay_with_normal_chat(self):
        chat, brain = self.shop()
        words = "I don't have a subscriber count."
        questions = ("Newsletter list: how many subscribers do we have?", "newsletter subscribers how many?",
                     "Newsletter: how many subscribers do we have?")
        for question in questions:
            with self.subTest(question=question):
                brain.raws = [owner.act("ask_owner", say=words)]
                result, replies = self.say(chat, question)
                self.assertEqual(result, "question", replies)
                self.assertIn(words, replies[-1])
                self.assertFalse(self.waiting(chat))
        self.assertEqual(len(brain.calls), len(questions))
        self.assertFalse(chat.drafts())

    def test_one_edition_per_day_even_on_repeated_yes(self):
        """A delayed yes, a replacement text and a direct write must all preserve the approved edition."""
        from hass.ops import OpContext, Refused, load_registry

        chat, brain = self.shop()
        wt = chat.kit.wt
        path = wt / "hass/content/store.json"
        self.assertEqual(self.say(chat, "Newsletter: Hello from the garden.")[0], "proposed")
        card, = self.waiting(chat)
        approval = "yes " + card["code"]
        self.say(chat, approval)
        saved = path.read_bytes()
        head = testkit._git(wt, "rev-parse", "HEAD")
        edition, = json.loads(saved)["newsletters"]
        self.assertEqual(edition["paragraphs"], ["Hello from the garden."])
        self.assertEqual(self.say(chat, approval)[0], "no-target")
        status, replies = self.say(chat, "Newsletter: A different letter.")
        self.assertEqual(status, "question")
        self.assertIn("already a newsletter for today", replies[-1])
        self.assertFalse(self.waiting(chat))
        self.assertEqual(len(chat.drafts()), 1)
        self.assertEqual((path.read_bytes(), testkit._git(wt, "rev-parse", "HEAD")), (saved, head))
        self.assertFalse(brain.calls)

        # The operation also refuses these writes if a caller never went through chat.
        content = load_and_validate(wt / "hass/content", wt / sitegen.SITE_PREFIX)
        tomorrow = chat.now + datetime.timedelta(days=1)
        ctx = OpContext(tomorrow, wt / sitegen.SITE_PREFIX, {})
        op = load_registry()[newsletter.OP]
        day = datetime.date.fromisoformat(edition["date"])
        for delta, words in ((0, ["Replacement."]), (-1, ["Older."]), (1, edition["paragraphs"])):
            args = {"date": (day + datetime.timedelta(days=delta)).isoformat(), "paragraphs": words}
            self.assertIsInstance(op.apply(content, args, ctx), Refused)
            self.assertEqual(content.store, json.loads(saved))

    def test_letter_ad(self):
        chat, brain = self.shop()
        for text in ("Advertisement: shop now", "Sponsored by a neighbour.", "Today only, 2 for 7!",
                     "my cost and margin", "Write to us at sample@example.invalid",
                     "Our inventory for tomorrow", "We have 15 bottles left", "<em>Extra</em>", "[unreadable]"):
            result, _ = self.say(chat, "Newsletter: Hello friends.\n" + text + "\nWith gratitude.")
            self.assertEqual(result, "question", text)
        self.assertFalse(brain.calls)
        self.assertFalse(chat.drafts())
        self.assertFalse(chat.conv.db.execute("SELECT 1 FROM approvals").fetchone())

    def test_letter_pages(self):
        from unittest.mock import patch
        chat, brain = self.shop()
        lines = ["Hello dear friends.", "We picked lemons yesterday.", "See you on Saturday."]
        with patch("hass.simple.letters.transcribe", side_effect=[[s] for s in lines]) as read:
            result, replies = self.say(chat, "Newsletter", owner.base.JAR, owner.base.BAG, owner.base.TILTED)
        self.assertEqual(result, "proposed", replies)
        self.assertEqual(read.call_count, 3)
        self.assertIn("\n\n".join(lines), replies[-1])
        card, = self.waiting(chat)
        op, = json.loads(card["ops_json"])
        self.assertEqual(op, {"op": newsletter.OP, "args": {"date": "2026-11-08", "paragraphs": lines}})
        self.assertFalse(brain.calls)

    def test_letter_unreadable(self):
        from unittest.mock import patch
        chat, _ = self.shop()
        with patch("hass.simple.letters.transcribe", side_effect=[["First page."], None]):
            self.assertEqual(self.say(chat, "Newsletter 1 of 3", owner.base.JAR)[0], "question")
            self.assertEqual(self.say(chat, "Newsletter 2 of 3", owner.base.BAG)[0], "question")
            result, replies = self.say(chat, "Newsletter 3 of 3", owner.base.TILTED)
        self.assertEqual(result, "question")
        self.assertIn("page 2", replies[-1])
        self.assertFalse(self.waiting(chat))

    def test_formatted_letter_edits_the_exact_words_and_uses_one_site_approval(self):
        from unittest.mock import patch

        chat, brain = self.shop()
        chat.conv.previewer = None   # exercise a missing receipt even when a browser is installed
        settings = {"broadcasts": True, "keyFile": "fixture-key"}
        with patch.object(club_letter, "_settings", return_value=settings), patch.object(club_letter.console_words, "_his", return_value=True):
            self.assertEqual(self.say(chat, "Newsletter")[0], "question")
            status, _ = self.say(chat, "Spring at the Shack:\nThe lemmons have arrived.\n• Lemons\n• Limes")
            self.assertEqual(status, "proposed")
            status, replies = self.say(chat, 'Change "lemmons" to "lemons"')
            self.assertEqual(status, "proposed", replies)
            self.assertIn("Changed “lemmons” to “lemons”", replies[-1])
            revised, = self.waiting(chat)
            edition = json.loads(revised["ops_json"])[0]["args"]
            message = newsletter.mail(edition)
            self.assertEqual(message["subject"], "Spring at the Shack")
            self.assertIn("<h3", message["html"])
            self.assertIn("<ul><li", message["html"])
            self.assertIn("The lemons have arrived.", message["text"])
            self.assertNotIn("lemmons", message["html"])
            self.assertEqual(self.say(chat, "send it")[0], "no-target")  # no delivered picture, no approval
            reply = chat.conv.db.execute("SELECT id FROM outbox ORDER BY id DESC").fetchone()[0]
            chat.conv.db.execute("UPDATE outbox SET attachments = ?, sent_at = ? WHERE id = ?",
                                 (json.dumps(["synthetic-picture.png"]), chat.now.isoformat(), reply))
            with chat.conv._answer_to(testkit.CHAT):
                club_letter.remember_preview(chat.conv, revised, reply)
            result, replies = self.say(chat, "send it")
            self.assertEqual(result, "approved", replies)
            self.assertEqual(self.say(chat, "send it")[0], "no-target")
            approvals = chat.conv.db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0]
            self.assertEqual(approvals, 1)
            self.assertEqual(chat.conv.db.execute("SELECT COUNT(*) FROM newsletter_broadcast").fetchone()[0], 1)
            self.assertEqual(self.say(chat, "stop")[0], "club-broadcast-stop")
            self.assertFalse(brain.calls)

    def test_six_newsletter_pages_ask_on_the_unclear_page(self):
        import io
        from unittest.mock import patch
        from PIL import Image

        chat, _ = self.shop()
        photos = []
        for page in range(6):
            image = io.BytesIO()
            Image.new("RGB", (900, 600), (230 - page * 12, 240, 220)).save(image, "JPEG")
            photos.append(image.getvalue())
        with patch.object(club_letter, "_settings", return_value={"broadcasts": True}), patch.object(
            chat.photos, "fetch", side_effect=[[p] for p in photos]), patch(
            "hass.simple.letters.transcribe", side_effect=[["This is one page."]] * 5 + [None]):
            # Numbered separate messages exercise the six-page intake without changing ordinary product limits.
            for page in range(1, 7):
                status, replies = self.say(chat, f"Newsletter {page} of 6", owner.base.JAR)
                self.assertEqual(status, "question", replies)
        self.assertIn("page 6", replies[-1])
        self.assertFalse(self.waiting(chat))

    def test_mail_waits_for_readback_and_reports_why_only_the_website_changed(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        now = datetime.datetime(2026, 12, 30, 18, tzinfo=datetime.timezone.utc)
        entry = newsletter.format_letter(now.date().isoformat(), ["Notes from the Shack."])
        job = {"state": "website", "created": now.isoformat(), "entry": json.dumps(entry), "row_id": 1, "id": entry["date"]}
        conv = SimpleNamespace(_row=lambda _: {"state": "applied"}, _row_live_site=lambda _: True, _paused=lambda: False, editor=object())
        settings = {"broadcasts": True}
        provider = Mock(side_effect=[{"state": "empty"}, {"state": "stopped"}])
        with patch.object(club_letter, "_settings", return_value=settings), patch.object(club_letter, "_website_shows") as shown, patch.object(
                club_letter, "_broadcast_call", provider), patch.object(club_letter, "load_token", return_value=object()):
            shown.return_value = False
            self.assertEqual(club_letter._broadcast_step(conv, job, now)[:2], ("website", None))
            provider.assert_not_called()
            shown.return_value = True
            self.assertIn("website only", club_letter._broadcast_step(conv, job, now)[1])
            settings["keyFile"] = "fixture-key"
            self.assertEqual(club_letter._broadcast_step(conv, job, now)[0], "preparing")
            provider.assert_not_called()
            state, words, _ = club_letter._broadcast_step(conv, {**job, "state": "preparing"}, now)
            self.assertEqual(state, "done")
            self.assertIn("Nobody has confirmed", words)
            shown.return_value = False
            state, words, _ = club_letter._broadcast_step(conv, {**job, "state": "scheduled"}, now)
            self.assertEqual((state, provider.call_args.args[1]["action"]), ("done", "stop"))
            self.assertIn("stopped before", words)

    def test_missing_template_or_duplicate_page(self):
        chat, _ = owner.Simple.chat(self)
        result, replies = self.say(chat, "Newsletter: The garden is open.")
        self.assertNotEqual(result, "proposed", replies)
        self.assertFalse(self.waiting(chat))
        chat, _ = self.shop()
        for text, images in (("Newsletter 2 of 3", [owner.base.BAG]),
                             ("Newsletter", [owner.base.BAG, owner.base.BAG])):
            self.assertEqual(self.say(chat, text, *images)[0], "question")
            self.assertFalse(self.waiting(chat))

    @unittest.skipUnless(shutil.which("tesseract"), "requires local Tesseract")
    def test_real_photo_or_blur(self):
        """The same photo passes from inbox to media to OCR, with no model supplying missing words."""
        import io
        from unittest.mock import patch
        from PIL import Image, ImageDraw, ImageFilter, ImageFont
        page = Image.new("RGB", (1200, 620), "white")
        words = "Hello friends.\nOur lemons are ready.\nSee you on Sunday."
        ImageDraw.Draw(page).multiline_text((100, 100), words, "black",
                                            font=ImageFont.truetype("DejaVuSans.ttf", 51), spacing=16)
        chat, brain = self.shop()
        for image, expect in ((page.filter(ImageFilter.GaussianBlur(16)), "question"), (page, "proposed")):
            data = io.BytesIO()
            image.save(data, "JPEG", quality=94)
            with patch.object(chat.photos, "fetch", return_value=[data.getvalue()]):
                status, replies = self.say(chat, "Newsletter", "fixture")
            self.assertEqual(status, expect, replies)
            if expect == "question":
                self.assertFalse(self.waiting(chat))
                self.assertIn("page 1", replies[-1])
        card, = self.waiting(chat)
        paragraphs = json.loads(card["ops_json"])[0]["args"]["paragraphs"]
        self.assertEqual(" ".join(paragraphs), " ".join(words.splitlines()))
        self.assertFalse(brain.calls)

    def test_two_letters_release_and_undo_with_local_readback(self):
        """A real journal and local bare site catch wrong release paths, missing archive and stale readback."""
        from types import SimpleNamespace
        from hass.ops import load_registry
        from hass.tests.test_publish_live import ReleaseCase, git, _req
        case = ReleaseCase()
        self.addCleanup(case.doCleanups)

        def build(commit, today, cid, label, checks=False):
            if cid == "seed":
                add_archive(case.repo.wt, f'<a href="mailto:{MAILBOX}">{MAILBOX}</a>')
            content = SimpleNamespace(store=json.loads(git(case.repo.wt, "show", commit + ":hass/content/store.json")))
            return {"index.html": b"Fixture home", "community.json": b"{}", CSS: b"body{}",
                    PAGE: sitegen._newsletter_page(content, case.repo.wt / "hass/templates",
                                                   datetime.date.fromisoformat(today))}

        case.fixture_build = build
        case.setUp()
        original_needles = case.live.private_values
        case.live.private_values = lambda: (*original_needles(), MAILBOX)
        case.live.registry[newsletter.OP] = load_registry()[newsletter.OP]

        def release(op, args):
            draft = editor.prepare(_req((op, args)), state=case.repo.state, registry=case.live.registry)
            self.assertEqual(draft["result"], "ok", draft)
            result = case.apply(draft["draft"])
            self.assertEqual(result["result"], "applied", result)
            case.settle()
            self.assertEqual(case.entry()["state"], "live", case.entry())
            self.assertEqual(set(case.entry()["manifest"]), {PAGE})
            case.wait(90)
            return git(case.bare, "show", "main:" + PAGE)

        today = datetime.date.fromisoformat(case.live.day())
        yesterday = (today - datetime.timedelta(days=1)).isoformat()
        guarded = editor.prepare(_req((newsletter.OP, {"date": yesterday, "paragraphs": ["Greetings from the farm."]})),
                                 state=case.repo.state, registry=case.live.registry)
        self.assertIn("protected sentences: origin/organic", live_policy.check(guarded["draft"]))
        previous = release(newsletter.OP, {"date": yesterday, "paragraphs": ["Greetings, friends."]})
        latest = release(newsletter.OP, {"date": today.isoformat(), "paragraphs": ["Welcome to the garden."]})
        self.assertLess(latest.index("Welcome to the garden"), latest.index("Greetings, friends."))
        self.assertLess(latest.index("Greetings, friends."), latest.index("Our first letter"))
        self.assertEqual(latest.count(MAILBOX), 2)
        self.assertEqual(release("history.revert", {"changeId": case.entry()["change_id"]}), previous)

    @unittest.skipUnless(os.environ.get("PLAYWRIGHT_MODULE"), "requires installed browser")
    def test_letter_screenshot_checks_the_words_in_the_article(self):
        chat, _ = self.shop()
        self.say(chat, "Newsletter: We are happy to see you again.")
        card, = self.waiting(chat)
        draft = chat.conv.editor.render_draft(card["change_id"])
        target = preview.target_for(draft["records"][0])
        self.assertEqual(target["page"], PAGE)
        shot = preview.Previewer(chat.kit.wt).capture(draft["files"], target, chat.kit.repo.state / "letter.png")
        self.assertTrue(shot["ok"], shot)
        self.assertTrue(shot["checks"]["letterWords"])

    @unittest.skipUnless(os.environ.get("PLAYWRIGHT_MODULE"), "requires installed browser")
    def test_formatted_mail_picture_checks_subject_footer_and_phone_width(self):
        from unittest.mock import patch

        chat, _ = self.shop()
        with patch.object(club_letter, "_settings", return_value={"broadcasts": True}):
            self.say(chat, "Newsletter: From the garden:\nWe’re glad you came by.\n- Lemons\n- Limes")
        card, = self.waiting(chat)
        draft = chat.conv.editor.render_draft(card["change_id"])
        target = preview.target_for(draft["records"][0])
        shot = preview.Previewer(chat.kit.wt).capture(draft["files"], target, chat.kit.repo.state / "email.png", viewports=("phone",))
        self.assertTrue(shot["ok"], shot)
        self.assertTrue(all(shot["checks"][check] for check in ("letterWords", "mailFooter", "mailSubject", "mailFits")))
