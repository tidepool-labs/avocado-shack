"""Readback requires both served URL forms and the exact remote revision.

A stale cache entry, stale remote, or photo still served after undo must
not produce a successful receipt, even when every other check matches.
"""

import contextlib
import http.server
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.parse
import urllib.request

from hass import publish_live
from scripts.hass import receipt_read


class ReceiptReadPaths(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.site = self.root / 'site'
        self.remote = self.root / 'remote.git'
        self.site.mkdir()
        self.git('init', '-q', '--initial-branch=main')
        self.git('init', '-q', '--bare', str(self.remote))
        (self.site / 'index.html').write_bytes(b'old page')
        (self.site / 'removed.webp').write_bytes(b'old photo')
        self.before = self.commit('before')
        (self.site / 'index.html').write_bytes(b'new page')
        (self.site / 'added.webp').write_bytes(b'new photo')
        (self.site / 'removed.webp').unlink()
        self.after = self.commit('after')
        self.git('push', '-q', str(self.remote), 'HEAD:refs/heads/main')

        self.responses = {'/': (200, b'new page'), '/added.webp': (200, b'new photo'),
                          '/removed.webp': (404, b''), '/removed.webp?hass=fixture-p': (410, b'')}
        self.requests = []
        responses, requests = self.responses, self.requests

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                status, body = responses.get(self.path, responses[urllib.parse.urlsplit(self.path).path])
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        server = self.enterContext(http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler))
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f'http://127.0.0.1:{server.server_port}'
        self.host = self.root / 'host.json'
        self.host.write_text(json.dumps({'state': str(self.root), 'release': {
            'siteCheckout': str(self.site), 'siteRemote': str(self.remote), 'liveUrl': self.url,
        }}))
        with contextlib.closing(sqlite3.connect(self.root / 'conversation.sqlite3')) as db, db:
            db.execute('CREATE TABLE drafts (change_id TEXT, code TEXT)')
        releases = self.root / 'releases'
        releases.mkdir()
        (releases / 'fixture.json').write_text(json.dumps({
            'site_before': self.before, 'site_commit': self.after,
        }))

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.site), *args], check=True,
                              capture_output=True, text=True, timeout=10).stdout.strip()

    def commit(self, message):
        self.git('add', '-A')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                 '-c', 'commit.gpgsign=false', 'commit', '-qm', message)
        return self.git('rev-parse', 'HEAD')

    def read(self):
        def fetch_loopback(url, base):
            # Substitute only the HTTPS transport; keep real HTTP statuses and bytes.
            self.assertEqual(base, self.url)
            self.assertEqual(urllib.parse.urlsplit(url).netloc, urllib.parse.urlsplit(base).netloc)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), publish_live.NoRedirect())
            with opener.open(url, timeout=5) as response:
                return response.read()

        argv = ['receipt_read.py', '--host', str(self.host), '--change-id', 'fixture', '--paths',
                '--tools', str(Path(__file__).resolve().parents[2])]
        with mock.patch.object(sys, 'argv', argv), mock.patch.object(sys, 'path', sys.path.copy()), \
                mock.patch.object(publish_live, 'fetch_live', fetch_loopback), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            receipt_read.main()
        return json.loads(output.getvalue())

    def test_match_and_both_gone_statuses_pass(self):
        result = self.read()
        self.assertEqual(result['paths'], {'index.html': 'MATCH', 'added.webp': 'MATCH', 'removed.webp': 'GONE'})
        self.assertCountEqual(self.requests, [url + suffix for url in ('/', '/added.webp', '/removed.webp')
                                              for suffix in ('', '?hass=fixture-p')])
        self.assertIs(result['paths_all_ok'], True)

    def test_failed_paths_refuse_even_when_remote_matches(self):
        cases = (
            ('still served', {'/removed.webp': (200, b'old photo'), '/removed.webp?hass=fixture-p': (200, b'old photo')},
             'removed.webp', 'STILL-SERVED'),
            # An authorization failure or outage is not evidence of removal.
            ('forbidden', {'/removed.webp': (403, b''), '/removed.webp?hass=fixture-p': (403, b'')},
             'removed.webp', 'unreadable (HTTPError 403)'),
            ('unavailable', {'/removed.webp': (503, b''), '/removed.webp?hass=fixture-p': (503, b'')},
             'removed.webp', 'unreadable (HTTPError 503)'),
            ('stale page', {'/': (200, b'old page')}, 'index.html', 'DIFFERS'),
            ('cache split', {'/?hass=fixture-p': (200, b'old page')}, 'index.html', 'split (public MATCH, probe DIFFERS)'),
        )
        for name, responses, path, verdict in cases:
            with self.subTest(name=name), mock.patch.dict(self.responses, responses):
                result = self.read()
                self.assertEqual(result['paths'][path], verdict)
                self.assertIs(result['remote_is_site_commit'], True)
                self.assertIs(result['paths_all_ok'], False)

    def test_empty_change_refuses(self):
        # A matching remote with no changed paths cannot certify a write.
        (self.root / 'releases' / 'fixture.json').write_text(json.dumps({
            'site_before': self.after, 'site_commit': self.after,
        }))
        result = self.read()
        self.assertIs(result['remote_is_site_commit'], True)
        self.assertEqual(result['paths'], {})
        self.assertIs(result['paths_all_ok'], False)

    def test_older_remote_refuses_then_fresh_read_recovers(self):
        # A stale bare-remote ref cannot be masked by perfectly matching served bytes.
        self.git('--git-dir', str(self.remote), 'update-ref', 'refs/heads/main', self.before)
        result = self.read()
        self.assertEqual(result['remote_main'], self.before)
        self.assertIs(result['remote_is_site_commit'], False)
        self.assertIs(result['paths_all_ok'], False)
        self.git('push', '-q', str(self.remote), 'HEAD:refs/heads/main')
        self.assertIs(self.read()['paths_all_ok'], True)
