"""AGE-8150: a removed file the host keeps serving for a while holds its own release open, not the next attended baseline."""
import itertools
import unittest
import urllib.error
from datetime import timedelta
from unittest.mock import patch

from hass import publish_live as p
from hass import release_journal as journal
from hass.tests import test_publish_live as fixtures
from hass.tests.test_publish_live import git

PICTURE = 'assets/products/photo-fixture.jpg'
SECOND = 'assets/products/photo-second.jpg'
OLD = b'old picture\n\x00\xff'
OLDER = b'the picture before that'


class KeptCopies(fixtures.ReleaseCase):
    def setUp(self):
        super().setUp()
        (self.site / PICTURE).parent.mkdir(parents=True)
        (self.site / PICTURE).write_bytes(OLDER)
        git(self.site, 'add', '-A')
        git(self.site, 'commit', '-q', '-m', 'seed older picture')
        (self.site / PICTURE).write_bytes(OLD)
        (self.site / SECOND).write_bytes(OLD + b'2')
        git(self.site, 'add', '-A')
        git(self.site, 'commit', '-q', '-m', 'seed picture')
        git(self.site, 'push', '-q', 'origin', 'main')
        anchor = self.hostdir / 'publish.json'
        fixtures.r.atomic(anchor, {**fixtures.r.read(anchor), 'anchor_site_commit': git(self.site, 'rev-parse', 'HEAD')})
        self.css, self.extra, self.answers = b'second css', {'script.js': b'its own script'}, {'plain': OLD}
        plain_build = self.fixture_build
        self.live.build = lambda *a, **k: {**plain_build(*a[:4]), 'style.css': self.css, **self.extra}
        self.live.fetch = self.host
        out = self.baseline()
        self.assertEqual((out['result'], self.entry()['removed']), ('ok', [PICTURE, SECOND]))
        self.first = self.entry()['change_id']
        self.now += timedelta(minutes=6)
        self.settle()

    def host(self, url, base):
        """The site, but the removed pictures answer as self.answers says ('plain' and 'probe' address, 'second ...' for the other)."""
        if PICTURE in url or SECOND in url:
            answer = self.answers.get(('second ' if SECOND in url else '') + ('probe' if '?' in url else 'plain'), 404)
            if isinstance(answer, int): raise urllib.error.HTTPError(url, answer, 'fixture', None, None)
            if isinstance(answer, Exception): raise answer
            return answer
        return self.fetch(url, base)

    def baseline(self):
        shown = self.live.operate('baseline')
        return self.live.operate('baseline', confirm=shown['manifest']) if shown['result'] == 'preview' else shown

    def state(self, cid):
        return next(j['state'] for j in self.live.books.journals() if j['change_id'] == cid)

    def test_the_next_baseline_goes_out_and_the_removal_stays_open_until_both_addresses_are_gone(self):
        self.assertEqual(self.state(self.first), 'unconfirmed')
        self.css = b'third css'
        self.assertEqual(self.live.operate('baseline')['kept_copies'], {self.first: [PICTURE]})
        self.assertEqual(self.baseline()['result'], 'ok')
        second = self.entry()['change_id']
        self.settle()
        self.assertEqual((self.state(self.first), self.state(second)), ('unconfirmed', 'live'))
        status = self.live.operate('status')
        self.assertEqual((status['open'], status['kept_copies']), ([{'change_id': self.first, 'state': 'unconfirmed'}], {self.first: [PICTURE]}))
        self.assertEqual(self.live.operate('resolve', self.first, resolution='live')['result'], 'unconfirmed')
        self.css = b'fourth css'  # and once more, with the first release's own files long replaced
        self.assertEqual(self.baseline()['result'], 'ok')
        self.settle()
        self.answers = {}
        self.now += timedelta(minutes=11)
        self.settle()
        self.assertEqual(self.live.operate('status')['open'], [])

    def test_a_followed_release_still_needs_each_of_its_files_replaced_or_not(self):
        self.css = b'third css'
        self.assertEqual(self.baseline()['result'], 'ok')
        self.settle()
        self.css = b'fourth css'
        self.assertEqual(self.entry()['state'], 'live')
        for stale, bad in itertools.product(('/script.js', '/script.js?', '/style.css', '/style.css?'), (b'stale', b'second css', OSError('net'))):
            def fetch(url, base, stale=stale, bad=bad):
                if not (stale in url if stale[-1] == '?' else url.endswith(stale)): return self.host(url, base)
                if isinstance(bad, Exception): raise bad
                return bad
            self.live.fetch = fetch
            self.answers = {'plain': OLD}
            with self.subTest(stale=stale, step='next baseline'): self.assertEqual(self.live.operate('baseline')['result'], 'held')
            self.answers = {}
            with self.subTest(stale=stale, step='resolve'):
                self.assertEqual(self.live.operate('resolve', self.first, resolution='live')['result'], 'unconfirmed')
            self.now += timedelta(minutes=11)
            with self.subTest(stale=stale, step='background'):
                self.settle()
                self.assertEqual(self.state(self.first), 'unconfirmed')
        self.live.fetch = self.host
        self.assertEqual(self.live.operate('resolve', self.first, resolution='live')['result'], 'ok')

    def test_a_file_that_a_later_release_removed_must_be_gone_at_both_addresses(self):
        self.extra = {}
        self.assertEqual(self.baseline()['result'], 'ok')
        self.settle()
        self.assertEqual((self.entry()['removed'], self.entry()['state']), (['script.js'], 'live'))
        self.css, self.answers = b'fourth css', {'plain': OLD}
        self.assertEqual(self.live.operate('baseline')['result'], 'preview')
        for back in ('/script.js', '/script.js?'):
            self.live.fetch = lambda url, base, back=back: b'its own script' if (back in url if back[-1] == '?' else url.endswith(back)) else self.host(url, base)
            self.answers = {'plain': OLD}
            with self.subTest(back=back): self.assertEqual(self.live.operate('baseline')['result'], 'held')
            self.answers = {}
            with self.subTest(back=back): self.assertEqual(self.live.operate('resolve', self.first, resolution='live')['result'], 'unconfirmed')
        self.live.fetch = self.host
        self.assertEqual(self.live.operate('resolve', self.first, resolution='live')['result'], 'ok')

    def test_a_replaced_file_counts_only_when_the_release_that_replaced_it_is_live(self):
        self.css = b'third css'
        self.assertEqual(self.baseline()['result'], 'ok')
        second = self.entry()['change_id']
        self.answers = {}
        self.live.fetch = lambda url, base: b'stale' if '/style.css' in url else self.host(url, base)
        self.now += timedelta(minutes=11)
        self.settle()
        self.assertEqual((self.state(self.first), self.state(second)), ('unconfirmed', 'unconfirmed'))
        self.assertEqual(self.live.operate('resolve', self.first, resolution='live')['result'], 'unconfirmed')
        self.assertEqual(self.live.operate('baseline')['result'], 'held')
        self.live.fetch = self.host
        self.assertEqual(self.live.operate('resolve', second, resolution='live')['result'], 'ok')
        self.assertEqual(self.live.operate('resolve', self.first, resolution='live')['result'], 'ok')

    def test_after_the_background_check_ends_the_attended_resolve_still_needs_both_gone_and_the_last_head(self):
        self.css = b'third css'
        self.assertEqual(self.baseline()['result'], 'ok')
        self.settle()
        self.now += timedelta(hours=73)
        self.settle()
        self.assertEqual(self.live.operate('resolve', self.first, resolution='live')['result'], 'unconfirmed')
        self.answers = {}
        self.now += timedelta(minutes=11)
        self.settle()
        self.assertEqual(self.state(self.first), 'unconfirmed')
        with patch.object(self.live, 'remote', return_value='0' * 40):
            self.assertEqual(self.live.operate('resolve', self.first, resolution='live')['result'], 'unconfirmed')
        self.assertEqual(self.live.operate('resolve', self.first, resolution='live')['result'], 'ok')

    def test_anything_but_bytes_once_published_there_holds_the_next_baseline(self):
        self.css = b'third css'
        for answers in ({'plain': OLD[:-1]}, {'plain': b''}, {'plain': b'<html>fallback</html>'}, {'plain': 301}, {'plain': 403}, {'plain': 500},
                        {'plain': OSError('net')}, {'plain': OLD, 'probe': OLD}, {'probe': OLD}, {'plain': OLD, 'probe': 500},
                        {'plain': OLD, 'second plain': OLD}, {'plain': OLD, 'second probe': OLD + b'2'}, {'plain': OLD, 'second plain': OSError('net')}):
            self.answers = answers
            with self.subTest(answers=answers):
                self.assertEqual(self.live.operate('baseline')['result'], 'held')
                self.assertEqual(self.live.operate('status')['kept_copies'], {})
        for plain in (OLD, OLDER):  # each file is compared with its own old bytes; the host keeps what a visitor last opened
            self.answers = {'plain': plain, 'second plain': OLD + b'2'}
            self.assertEqual(self.live.operate('baseline')['kept_copies'], {self.first: [PICTURE, SECOND]})

    def test_old_bytes_that_cannot_be_read_and_a_release_over_ten_files_hold_it(self):
        self.css = b'third css'
        entry, entries = self.entry(), self.live.books.journals()
        self.assertEqual(self.live.kept_copies(entry, entries), [PICTURE])
        self.assertIsNone(self.live.kept_copies({**entry, 'site_before': '0' * 40}, entries))
        for field, value in (('removed', [f'assets/products/p{i}.jpg' for i in range(11)]), ('manifest', {f'p{i}.js': '0' * 64 for i in range(11)})):
            with self.subTest(field=field): self.assertIsNone(self.live.kept_copies({**entry, field: value}, entries))
        for state in journal.STATES - {'unconfirmed'}:
            with self.subTest(state=state): self.assertIsNone(self.live.kept_copies({**entry, 'state': state}, entries))

    def test_a_changed_file_that_is_not_served_right_at_either_address_holds_it(self):
        self.css = b'third css'
        for stale in ('/style.css', '/style.css?'):
            def fetch(url, base, stale=stale):
                return b'stale' if (url.endswith(stale) if stale[-1] != '?' else stale in url) else self.host(url, base)
            self.live.fetch = fetch
            with self.subTest(stale=stale): self.assertEqual(self.live.operate('baseline')['result'], 'held')

    def test_a_baseline_that_brings_the_removed_file_back_is_held(self):
        self.extra[PICTURE] = OLD
        self.assertEqual(self.live.operate('baseline')['result'], 'held')

    def test_a_change_from_chat_stays_refused_while_a_baseline_is_open(self):
        self.assertEqual(self.live.operate('status')['kept_copies'], {self.first: [PICTURE]})
        self.assert_refused_unchanged(self.draft())

    def test_a_chat_change_closes_only_after_the_release_that_replaced_its_file_is_live(self):
        self.live.books.write(self.entry(), 'unconfirmed', kind='change')  # as a version before this rule left it
        self.css, self.extra = b'third css', {**self.extra, 'new.js': b'new script'}
        self.assertEqual(self.baseline()['result'], 'ok')
        second = self.entry()['change_id']
        self.live.fetch = lambda url, base: b'stale' if '/new.js' in url else self.host(url, base)
        self.now += timedelta(minutes=11)
        self.settle()
        self.assertEqual((self.state(self.first), self.state(second)), ('unconfirmed', 'unconfirmed'))
        self.live.fetch = self.host
        for _ in range(2):
            self.now += timedelta(minutes=11)
            self.settle()
        first = next(j for j in self.live.books.journals() if j['change_id'] == self.first)
        self.assertEqual((first['state'], first['reason'], self.state(second)), ('live', p.KEPT, 'live'))

    def test_a_release_that_removed_nothing_holds_as_before(self):
        self.answers = {}
        self.now += timedelta(minutes=11)
        self.settle()
        self.assertEqual(self.state(self.first), 'live')
        self.css = b'third css'
        self.live.fetch = lambda url, base: b'wrong'
        self.assertEqual(self.baseline()['result'], 'ok')
        self.now += timedelta(minutes=6)
        self.settle()
        self.assertEqual(self.entry()['state'], 'unconfirmed')
        self.live.fetch = self.host
        self.now += timedelta(seconds=1)  # served right now, but not yet settled by its own check
        with patch.object(self.live, '_reconcile'): self.assertEqual(self.live.operate('baseline')['result'], 'held')


# The base class's own cases run in test_publish_live.
for _name in [n for n in dir(fixtures.ReleaseCase) if n.startswith('test_')]:
    setattr(KeptCopies, _name, None)


if __name__ == '__main__':
    unittest.main()
