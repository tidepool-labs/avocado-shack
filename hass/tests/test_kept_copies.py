"""AGE-8150: a removed file the host keeps serving for a while holds its own release open, not the next attended baseline."""
import unittest
import urllib.error
from datetime import timedelta
from unittest.mock import patch

from hass import publish_live as p
from hass.tests import test_publish_live as fixtures
from hass.tests.test_publish_live import git

PICTURE = 'assets/products/photo-fixture.jpg'
OLD = b'old picture\n\x00\xff'


class KeptCopies(fixtures.ReleaseCase):
    def setUp(self):
        super().setUp()
        (self.site / PICTURE).parent.mkdir(parents=True)
        (self.site / PICTURE).write_bytes(OLD)
        git(self.site, 'add', '-A')
        git(self.site, 'commit', '-q', '-m', 'seed picture')
        git(self.site, 'push', '-q', 'origin', 'main')
        anchor = self.hostdir / 'publish.json'
        fixtures.r.atomic(anchor, {**fixtures.r.read(anchor), 'anchor_site_commit': git(self.site, 'rev-parse', 'HEAD')})
        self.css, self.extra, self.answers = b'second css', {}, {'plain': OLD}
        plain_build = self.fixture_build
        self.live.build = lambda *a, **k: {**plain_build(*a[:4]), 'style.css': self.css, **self.extra}
        self.live.fetch = self.host
        out = self.baseline()
        self.assertEqual((out['result'], self.entry()['removed']), ('ok', [PICTURE]))
        self.first = self.entry()['change_id']
        self.now += timedelta(minutes=6)
        self.settle()

    def host(self, url, base):
        """The site, but the removed picture answers as self.answers says ('plain' and 'probe' address)."""
        if PICTURE in url:
            answer = self.answers.get('probe' if '?' in url else 'plain', 404)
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
        self.assertEqual(self.live.operate('baseline')['kept_copies'], [self.first])
        self.assertEqual(self.baseline()['result'], 'ok')
        second = self.entry()['change_id']
        self.settle()
        self.assertEqual((self.state(self.first), self.state(second)), ('unconfirmed', 'live'))
        self.assertEqual([j['change_id'] for j in self.live.operate('status')['open']], [self.first])
        self.assertEqual(self.live.operate('resolve', self.first, resolution='live')['result'], 'unconfirmed')
        self.css = b'fourth css'  # and once more, with the first release's own files long replaced
        self.assertEqual(self.baseline()['result'], 'ok')
        self.answers = {}
        self.now += timedelta(minutes=11)
        self.settle()
        self.assertEqual(self.live.operate('status')['open'], [])

    def test_after_the_background_check_ends_the_attended_resolve_still_needs_both_gone_and_the_last_head(self):
        self.css = b'third css'
        self.assertEqual(self.baseline()['result'], 'ok')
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

    def test_anything_but_the_exact_old_bytes_holds_the_next_baseline(self):
        self.css = b'third css'
        for answers in ({'plain': OLD[:-1]}, {'plain': b''}, {'plain': b'<html>fallback</html>'}, {'plain': 301}, {'plain': 403}, {'plain': 500},
                        {'plain': OSError('net')}, {'plain': OLD, 'probe': OLD}, {'probe': OLD}, {'plain': OLD, 'probe': 500}):
            self.answers = answers
            with self.subTest(answers=answers): self.assertEqual(self.live.operate('baseline')['result'], 'held')

    def test_a_changed_file_that_is_not_served_right_at_either_address_holds_it(self):
        self.css = b'third css'
        for stale in ('/style.css', '/style.css?'):
            def fetch(url, base, stale=stale):
                return b'stale' if (url.endswith(stale) if stale[-1] != '?' else stale in url) else self.host(url, base)
            self.live.fetch = fetch
            with self.subTest(stale=stale): self.assertEqual(self.live.operate('baseline')['result'], 'held')

    def test_a_baseline_that_brings_the_removed_file_back_is_held(self):
        self.extra = {PICTURE: OLD}
        self.assertEqual(self.live.operate('baseline')['result'], 'held')

    def test_a_change_from_chat_stays_refused(self):
        self.assertEqual(self.apply()['result'], 'refused')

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
