"""Takedown receipt matrices: one path's absence is never proof for another.

A removed path has left the site only when BOTH the ordinary visitor URL and the `?hass=<change>` probe answer 404/410 from
the origin. Anything else — a 200 of any body (old bytes, an empty body, a fallback page), a redirect, a 5xx, a network or
URL fault — on EITHER form is `unconfirmed`. This file enumerates the whole answer × answer matrix for one removed path, then
the same matrix for the SECOND of two removed paths while the first is perfectly gone (one confirmed removal is never proof
for the batch), then the manifest/removal mix, the >10 cap, and finally the status gate:

  T1-G `resolve --as live` is a status write; by I3 it needs the receipt. Today (main e10b964b) it writes `live` with no
       readback at all (`publish_live.py` operate/resolve) — the runbook alone forbids it. test_resolve_as_live_requires_the_
       takedown_receipt FAILS at that head and is the acceptance test for the fix (resolve --as live must call live_matches
       and refuse with {'result': 'unconfirmed'} when it is False; `--as reverted` is untouched here).

Run: python3 -B -m unittest hass.tests.test_takedown_matrix
"""
import itertools
import unittest
import urllib.error
from datetime import timedelta
from types import SimpleNamespace

from hass import publish_live as p
from hass.tests import test_publish_live as fixtures

GONE = (404, 410)
# Every answer an origin can give: status codes raise HTTPError (as urllib does), bytes are a 200 body, exceptions are faults.
ANSWERS = {'200-old': b'old photo', '200-empty': b'', '200-fallback': b'<html>site fallback page</html>', '301': 301, '304': 304,
           '403': 403, '404': 404, '410': 410, '500': 500, '503': 503, 'net': OSError('network'), 'url': ValueError('live-url')}
CATALOG = b'baseline catalog'


def origin(answers):
    """A LiveEditor stand-in whose fetch answers from `answers` {url: answer}; anything else is the catalog bytes."""
    def fetch(url, base):
        a = answers.get(url, CATALOG)
        if isinstance(a, int): raise urllib.error.HTTPError(url, a, 'fixture', None, None)
        if isinstance(a, BaseException): raise a
        return a
    live = SimpleNamespace(cfg={'liveUrl': 'https://fixture.invalid'}, fetch=fetch, served_path=p.LiveEditor.served_path)
    live.live_url = lambda rel, j: p.LiveEditor.live_url(live, rel, j)
    return live


def urls(rel, cid, base='https://fixture.invalid'):
    return base + '/' + rel, base + '/' + rel + '?hass=' + cid


def entry(removed, cid='chg-fixture', manifest=None):
    return {'change_id': cid, 'manifest': manifest if manifest is not None else {'catalog-products.js': p.sha(CATALOG)}, 'removed': list(removed)}


class TakedownMatrix(unittest.TestCase):

    def confirmed(self, removed, answers, manifest=None):
        return p.LiveEditor.live_matches(origin(answers), entry(removed, manifest=manifest))

    def test_T1_one_removed_path_full_matrix(self):
        photo = 'assets/products/photo-fixture.jpg'
        ordinary, probe = urls(photo, 'chg-fixture')
        for (on, oa), (pn, pa) in itertools.product(ANSWERS.items(), repeat=2):
            with self.subTest(ordinary=on, probe=pn):
                expect = isinstance(oa, int) and oa in GONE and isinstance(pa, int) and pa in GONE
                self.assertIs(self.confirmed([photo], {ordinary: oa, probe: pa}), expect)

    def test_T1_second_removed_path_matrix_while_the_first_is_gone(self):
        first, second = 'assets/products/first.jpg', 'assets/products/second.jpg'
        o1, p1 = urls(first, 'chg-fixture')
        o2, p2 = urls(second, 'chg-fixture')
        for (on, oa), (pn, pa) in itertools.product(ANSWERS.items(), repeat=2):
            with self.subTest(ordinary=on, probe=pn):
                expect = isinstance(oa, int) and oa in GONE and isinstance(pa, int) and pa in GONE
                self.assertIs(self.confirmed([first, second], {o1: 404, p1: 410, o2: oa, p2: pa}), expect)

    def test_T1_removal_confirmed_but_manifest_bytes_differ_is_not_live(self):
        photo = 'assets/products/photo-fixture.jpg'
        o, q = urls(photo, 'chg-fixture')
        answers = {o: 404, q: 404, 'https://fixture.invalid/catalog-products.js?hass=chg-fixture': b'other catalog'}
        self.assertIs(self.confirmed([photo], answers), False)
        answers['https://fixture.invalid/catalog-products.js?hass=chg-fixture'] = CATALOG
        self.assertIs(self.confirmed([photo], answers), True)

    def test_T1_more_than_ten_removed_paths_is_never_confirmed_even_when_all_are_gone(self):
        paths = [f'assets/products/p{i}.jpg' for i in range(11)]
        answers = {}
        for rel in paths:
            o, q = urls(rel, 'chg-fixture')
            answers[o], answers[q] = 404, 404
        self.assertIs(self.confirmed(paths, answers), False)   # the cap: the runbook must say "more than ten paths: not this session"
        self.assertIs(self.confirmed(paths[:10], answers), True)

    def test_T1_served_path_forms_are_both_probed_for_html_removals(self):
        # An html removal is served at its pretty path; both forms of THAT path are what must be gone.
        page = 'hike/index.html'
        seen = []
        live = origin({})
        real = live.fetch
        def spy(url, base):
            seen.append(url)
            if 'hike' in url: raise urllib.error.HTTPError(url, 404, 'fixture', None, None)
            return real(url, base)
        live.fetch = spy
        self.assertIs(p.LiveEditor.live_matches(live, entry([page])), True)
        self.assertEqual([u for u in seen if 'hike' in u], ['https://fixture.invalid/hike/', 'https://fixture.invalid/hike/?hass=chg-fixture'])


class TakedownResolveGate(fixtures.ReleaseCase):
    """T1-G: the manual resolution is a status write and needs the receipt (I3)."""

    def test_resolve_as_live_requires_the_takedown_receipt(self):
        self.apply()
        self.live.fetch = lambda *a: b'wrong'   # the origin does not show the release
        self.now += timedelta(minutes=6)
        self.settle()
        self.assertEqual(self.entry()['state'], 'unconfirmed')
        cid = self.entry()['change_id']
        out = self.live.operate('resolve', cid, resolution='live')
        self.assertNotEqual(self.entry()['state'], 'live', f'T1-G: resolve --as live wrote `live` while the origin still disagrees: {out}')
        self.assertEqual(self.entry()['state'], 'unconfirmed')
        self.live.fetch = lambda url, base: self.fetch(url, base) if '?' in url else b'stale visitor page'
        self.now += timedelta(minutes=11)  # even an overdue reconcile must not pre-empt this decision
        self.assertEqual(self.live.operate('resolve', cid, resolution='live')['result'], 'unconfirmed')
        self.assertEqual(self.entry()['state'], 'unconfirmed')
        self.live.fetch = self.fetch
        from unittest.mock import patch
        with patch.object(self.live, 'remote', return_value='0' * 40):
            self.assertEqual(self.live.operate('resolve', cid, resolution='live')['result'], 'unconfirmed')
        self.assertEqual(self.entry()['state'], 'unconfirmed')
        commit = self.entry()['site_commit']
        for final in ('0' * 40, OSError('unreadable')):
            with self.subTest(final=final), patch.object(self.live, 'remote', side_effect=[commit, final]):
                # Cached pages can match even though the branch changed during readback.
                self.assertEqual(self.live.operate('resolve', cid, resolution='live')['result'], 'unconfirmed')
                self.assertEqual(self.entry()['state'], 'unconfirmed')
        out = self.live.operate('resolve', cid, resolution='live')
        self.assertEqual(out['result'], 'ok', out)
        self.assertEqual(self.entry()['state'], 'live')


# fixtures.ReleaseCase's own cases run in test_publish_live; keep only the gate here.
for _name in [n for n in dir(fixtures.ReleaseCase) if n.startswith('test_')]:
    setattr(TakedownResolveGate, _name, None)


if __name__ == '__main__':
    unittest.main()
