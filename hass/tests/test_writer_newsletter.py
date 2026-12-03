"""An existing writer's newsletter survives a runtime-only upgrade."""

import datetime
from pathlib import Path
import shutil
import tempfile
import unittest

from hass import editor, publish_live, sitegen
from hass.content_model import REPO_ROOT, load_and_validate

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
