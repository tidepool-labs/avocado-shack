"""Fixture-only release integration: local bare Git, real editor, injected clock/fetch/faults."""
import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from hass import conversation, editor, host, publish_live as p, release_journal as r, voice
from hass.npp import reply as npp_reply
from hass.tests.test_conversation import CHAT, GROUP, OWNER, SETTINGS, T0
from hass.tests.test_editor import WriterRepo, _req, git, HOURS, NEW_HOURS, DESC
from hass.tests import fixture_ops
from hass.ops import load_registry


class Crash(BaseException): pass


class ReleaseCase(unittest.TestCase):
    def setUp(self):
        fixture_ops.allow_live(self)
        self.repo = WriterRepo()
        self.addCleanup(self.repo.cleanup)
        self.tmp = tempfile.TemporaryDirectory(prefix='hass-release-')
        self.addCleanup(self.tmp.cleanup)
        # The release engine refuses a site checkout under any symlinked folder (LiveEditor.tree), so the fixture root must be
        # the real path: a TMPDIR that is itself a link (a /dev/shm scratch link, say) must not turn into a baseline alert.
        self.root = Path(self.tmp.name).resolve()
        self.hostdir = self.root / 'host'
        self.hostdir.mkdir(mode=0o700)
        self.site = self.root / 'site'
        self.bare = self.root / 'remote.git'
        git(self.root, 'init', '--bare', '-q', '-b', 'main', str(self.bare))
        git(self.root, 'clone', '-q', str(self.bare), str(self.site))
        git(self.site, 'config', 'user.name', 'fixture')
        git(self.site, 'config', 'user.email', 'fixture@example.invalid')
        self.cfg = dict(siteCheckout=str(self.site), siteRemote=p.REMOTE, liveUrl=p.URL,
                        stopFile=str(self.root / 'STOP'), dailyCap=10, minIntervalSeconds=60, verifyMinutes=5)
        cfg = editor._read(self.repo.state / 'config.json')
        cfg['settings'] = {**SETTINGS, 'liveSite': 'theavocadoman.com', 'approvalNeedsCode': True}
        editor._write_json(self.repo.state / 'config.json', cfg)
        self.now = T0.replace(day=7)
        self.push_calls = 0
        self.fault = None
        self.messages = []
        self.live = self.open()
        self.base = self.fixture_build(self.repo.head(), self.live.day(), 'seed', 'base')
        p.sitegen.write_files(self.base, self.site)
        git(self.site, 'add', '-A')
        git(self.site, 'commit', '-q', '-m', 'seed')
        git(self.site, 'push', '-q', 'origin', 'main')
        self.site_before = git(self.site, 'rev-parse', 'HEAD')
        r.atomic(self.hostdir / 'publish.json', dict(anchor_site_commit=self.site_before,
            anchor_build_today=self.live.day(), anchor_seq=0, anchor_at=self.now.isoformat()))

    def fixture_build(self, commit, today, cid, label, checks=False):
        data = git(self.repo.wt, 'show', commit + ':hass/content/store.json').encode()
        return {'index.html': data, 'style.css': b'fixture css', 'community.json': b'{}'}

    def wrapper(self, cwd, *args):
        if args == ('remote', 'get-url', 'origin'): return p.REMOTE
        if args == ('remote', 'get-url', '--push', '--all', 'origin'): return getattr(self, 'push_urls', p.REMOTE)
        if args[0] == 'push':
            self.push_calls += 1
            # The pushing record must already exist before exec starts.
            self.assertEqual(self.live.books.journals()[-1]['state'], 'pushing')
        if self.fault: self.fault(cwd, args)
        return git(cwd, *args)

    def fetch(self, url, base):
        rel = url.split(base + '/', 1)[1].split('?', 1)[0]
        if rel == 'index.html' or rel.endswith('/index.html'): raise ValueError('redirect')  # Pages answers 308
        if rel == '' or rel.endswith('/'): rel += 'index.html'
        elif '.' not in rel.rsplit('/', 1)[-1]: rel += '.html'
        return subprocess.run(['git', '-C', str(self.bare), 'show', 'main:' + rel], capture_output=True, check=True).stdout

    def open(self):
        live = p.LiveEditor(self.repo.state, self.cfg, self.hostdir, registry={**fixture_ops.registry(), 'history.revert': load_registry()['history.revert']},
                           clock=lambda: self.now, sleep=self.wait, git=self.wrapper, fetch=self.fetch)
        live.build = self.fixture_build
        live.conv = SimpleNamespace(outbox=SimpleNamespace(add=lambda chat, text, attachments, **flags: self.messages.append((text, attachments))),
                                    screenshot=lambda cid: 'fixture-picture.png')
        live._code = lambda cid: cid[-4:]
        return live

    def wait(self, seconds): self.now += timedelta(seconds=seconds)

    def draft(self, value=None):
        return self.repo.prepare(_req((HOURS, {'hours': value or NEW_HOURS})))['draft']

    def apply(self, draft=None):
        draft = draft or self.draft()
        return self.live.apply(draft['change_id'], draft['draft_hash'])

    def entry(self): return self.live.books.journals()[-1]

    def settle(self):
        self.live.reconcile()
        self.live.reconcile()

    def restart(self):
        self.live = self.open()
        self.settle()

    def assert_refused_unchanged(self, draft):
        writer, site = self.repo.head(), git(self.site, 'rev-parse', 'HEAD')
        books = {f.name: f.read_bytes() for f in self.live.books.directory.iterdir()}
        result = self.apply(draft)
        self.assertEqual(result['result'], 'refused')
        self.assertEqual(self.repo.head(), writer)
        self.assertEqual(git(self.site, 'rev-parse', 'HEAD'), site)
        self.assertEqual({f.name: f.read_bytes() for f in self.live.books.directory.iterdir()}, books)

    def test_happy_then_second_release_and_derived_head(self):
        d = self.draft()
        self.assertEqual(self.apply(d)['result'], 'applied')
        s1 = self.entry()['site_commit']
        self.restart()
        self.assertEqual(self.entry()['state'], 'live')
        self.assertEqual(self.messages[0][1], ['fixture-picture.png'])
        self.assertIn('Your change is on the website now.', self.messages[0][0])
        for _ in range(3): self.live.reconcile()
        self.assertEqual(len(self.messages), 1)
        self.now += timedelta(seconds=61)
        self.assertEqual(self.apply(self.draft(['Fixture new hours']))['result'], 'applied')
        self.assertEqual(self.entry()['site_before'], s1)
        self.settle()
        books, entries = self.live.load()
        self.assertEqual(len(books['pushes']), 2)
        self.assertEqual(self.push_calls, 2)
        for j in entries:
            log = git(self.bare, 'log', '--format=%s')
            self.assertEqual(log.count('hass live: ' + j['change_id']), 1)

    def test_a_listing_job_gets_its_posted_line_instead_of_the_ordinary_live_message(self):
        # Contract NPP-G S13: when the live check sees a listing job's change, the owner gets the conversation's own one-line
        # `Posted: <link>` (no picture); an ordinary change keeps "Your change is on the website now."
        # Bug: notify() always sent the ordinary line, so the S13 confirmation was never sent.
        self.live.conv.npp_posted = lambda cid: 'Posted: https://example.test/?item=x#market (say undo to take it down)'
        self.assertEqual(self.apply()['result'], 'applied')
        self.settle()
        self.assertEqual(self.entry()['state'], 'live')
        self.assertEqual(self.messages[-1], ('Posted: https://example.test/?item=x#market (say undo to take it down)', []))

    def test_the_owner_sees_the_posted_link_itself_not_the_safe_line(self):
        # Contract NPP-G S13: the owner reads `Posted: <item link>` exactly as written. The link carries the product id on purpose,
        # so the line must reach the outbox with ids_ok; the outbox below runs the real voice guard, as Outbox.add does.
        # Bug: notify() added it without ids_ok, the guard saw "an id like photo-product-001" and sent voice.SAFE_LINE instead,
        # so after his yes the owner never learnt where his listing is.
        posted = npp_reply.posted(conversation.npp_package.assets()[2], 'photo-product-042')
        self.assertNotEqual(voice.check(posted), [])  # the id in the link is what the guard refuses without ids_ok
        sent = []
        self.live.conv.outbox.add = lambda chat, text, attachments, **flags: sent.append((voice.guard(text, **flags)[0], attachments))
        self.live.conv.npp_posted = lambda cid: posted
        self.assertEqual(self.apply()['result'], 'applied')
        self.settle()
        self.assertEqual(self.entry()['state'], 'live')
        self.assertEqual(sent, [(posted, [])])
        self.assertNotIn(voice.SAFE_LINE, [text for text, _ in sent])

    def test_gate_stop_lock_policy_site_and_exact_baseline(self):
        d = self.draft()
        stop = Path(self.cfg['stopFile'])
        stop.symlink_to(self.root / 'missing')
        self.assert_refused_unchanged(d)
        stop.unlink()
        with self.live.books.lock(): self.assert_refused_unchanged(d)
        with mock.patch.object(p.live_policy, 'check', return_value=['protected']): self.assert_refused_unchanged(d)
        (self.site / 'style.css').write_bytes(b'drift')
        self.assert_refused_unchanged(d)
        git(self.site, 'add', '-A'); git(self.site, 'commit', '-q', '-m', 'foreign')
        git(self.site, 'push', '-q', 'origin', 'main')
        self.assert_refused_unchanged(d)
        # A clean, tracked one-byte drift anchored at that commit passes G6, not G7.
        r.atomic(self.hostdir / 'publish.json', dict(anchor_site_commit=git(self.site, 'rev-parse', 'HEAD'),
            anchor_build_today=self.live.day(), anchor_seq=0, anchor_at=self.now.isoformat()))
        self.assert_refused_unchanged(d)
        self.assertEqual(self.push_calls, 0)

    def test_stale_and_bad_hash_are_not_applied_duplicate_does_not_push(self):
        d = self.draft()
        result = self.live.apply(d['change_id'], 'wrong')
        self.assertEqual(result['result'], 'refused')
        before = self.repo.head()
        with mock.patch.object(conversation.Editor, 'apply', return_value={'result': 'stale'}):
            self.assertEqual(self.apply(d)['result'], 'stale')
        self.assertEqual(self.repo.head(), before)
        self.assertEqual(self.entry()['state'], 'not-applied')
        self.assertEqual(self.push_calls, 0)
        self.assertEqual(self.apply(d)['result'], 'refused')

    def test_open_unknown_and_corrupt_books_fail_closed(self):
        d = self.draft()
        path = self.hostdir / 'publish.json'
        raw = path.read_bytes()
        for content in (None, b'{'):
            if content is None: path.unlink()
            else: path.write_bytes(content); path.chmod(0o600)
            self.assert_refused_unchanged(d)
            path.write_bytes(raw); path.chmod(0o600)
        self.assertEqual(self.apply(d)['result'], 'applied')
        self.settle()
        self.assertEqual(self.entry()['state'], 'live')

    def test_crashes_before_apply_after_apply_built_and_commit(self):
        for target in ('intent-before', 'applied-before', 'built-after', 'committed-before'):
            with self.subTest(target=target):
                # Each scenario is isolated from the prior one by re-anchoring and a new draft.
                d = self.draft([target])
                write = self.live.books.write
                def crash(j, state=None, **fields):
                    next_state = state or j['state']
                    if target == 'intent-before' and next_state == 'intent':
                        write(j, state, **fields); raise Crash()
                    if target == 'applied-before' and next_state == 'applied': raise Crash()
                    if target == 'built-after' and next_state == 'built':
                        write(j, state, **fields); raise Crash()
                    if target == 'committed-before' and next_state == 'committed': raise Crash()
                    return write(j, state, **fields)
                with mock.patch.object(self.live.books, 'write', side_effect=crash), self.assertRaises(Crash): self.apply(d)
                self.restart()
                self.assertEqual(self.entry()['state'], 'not-applied' if target == 'intent-before' else 'not-published')
                self.assertEqual(self.push_calls, 0)
                if target != 'intent-before':
                    self.assert_refused_unchanged(self.draft(['next']))
                    j = self.entry(); self.live.books.write(j, 'closed')
                    git(self.repo.wt, 'reset', '--hard', j['writer_before'])

    def test_post_push_record_failure_recovers_without_second_push(self):
        write = self.live.books.write
        def fail(j, state=None, **fields):
            if state == 'pushed': raise OSError('fixture fsync')
            return write(j, state, **fields)
        with mock.patch.object(self.live.books, 'write', side_effect=fail), self.assertRaises(OSError): self.apply()
        self.assertEqual(self.entry()['state'], 'pushing')
        self.restart()
        self.assertEqual(self.entry()['state'], 'live')
        self.assertEqual(self.push_calls, 1)

    def test_crash_after_durable_pushed_and_next_write_failure(self):
        write = self.live.books.write
        def crash(j, state=None, **fields):
            result = write(j, state, **fields)
            if state == 'pushed': raise Crash()
            return result
        with mock.patch.object(self.live.books, 'write', side_effect=crash), self.assertRaises(Crash): self.apply()
        s1 = self.entry()['site_commit']
        with mock.patch.object(self.live.books, 'write', side_effect=OSError('fixture')):
            with self.assertRaises(OSError): self.live.reconcile()
        self.restart()
        self.apply(self.draft(['Second benign change']))
        self.assertEqual(self.entry()['site_before'], s1)
        self.settle()
        self.assertEqual(len(self.live.load()[0]['pushes']), 2)

    def test_lost_response_unknown_then_landed(self):
        def lose(cwd, args):
            if args[0] == 'push':
                git(cwd, *args)
                raise subprocess.TimeoutExpired('git', 60)
            if args[0] == 'ls-remote': raise subprocess.TimeoutExpired('git', 60)
        self.fault = lose
        self.apply()
        self.settle()
        self.assertEqual(self.entry()['state'], 'unknown')
        self.assertIn('may or may not', self.messages[0][0])
        self.assertNotIn('unchanged', self.messages[0][0])
        self.assert_refused_unchanged(self.draft(['Next change']))
        self.fault = None
        self.now += timedelta(minutes=11)
        self.restart()
        self.assertEqual(self.entry()['state'], 'live')
        self.assertEqual(self.push_calls, 1)

    def test_remote_before_requires_two_observations_120_seconds(self):
        def lose(cwd, args):
            if args[0] == 'push': raise subprocess.TimeoutExpired('git', 60)
        self.fault = lose
        self.apply()
        self.live.reconcile()
        self.assertEqual(self.entry()['state'], 'unknown')
        self.now += timedelta(seconds=119)
        self.live.reconcile()
        self.assertEqual(self.entry()['state'], 'unknown')
        self.now += timedelta(seconds=1)
        self.live.reconcile()
        self.assertEqual(self.entry()['state'], 'not-published')
        self.assertIn('unchanged', self.messages[-1][0])
        self.fault = None
        self.assertEqual(self.live.operate('retry', self.entry()['change_id'])['state'], 'pushed')
        self.settle()
        self.assertEqual(self.live.operate('retry', self.entry()['change_id'])['result'], 'held')

    def test_stop_during_build_and_retry_then_stops_after_pushing_is_not_recalled(self):
        build = self.live.build
        def stop_build(*args, **kw):
            result = build(*args, **kw)
            if kw.get('checks'): Path(self.cfg['stopFile']).touch()
            return result
        self.live.build = stop_build
        self.apply()
        self.settle()
        self.assertEqual((self.entry()['state'], self.entry()['step']), ('not-published', 'stopped'))
        self.assertEqual(git(self.site, 'rev-parse', 'HEAD'), self.site_before)
        self.assertEqual(self.push_calls, 0)
        cid = self.entry()['change_id']
        self.assertEqual(self.live.operate('retry', cid)['result'], 'held')
        Path(self.cfg['stopFile']).unlink()
        self.live.build = build
        def during_push(cwd, args):
            if args[0] == 'push': Path(self.cfg['stopFile']).touch()
        self.fault = during_push
        self.live.operate('retry', cid)
        self.settle()
        self.assertEqual(self.entry()['state'], 'live')
        self.assertNotIn('stopped', self.messages[-1][0])
        self.assertEqual(self.push_calls, 1)

    def test_stop_between_connection_retries(self):
        def refuse_connect(cwd, args):
            if args[0] == 'push':
                Path(self.cfg['stopFile']).touch()
                raise subprocess.CalledProcessError(128, 'git', stderr=b'connect to host fixture port 22: Connection refused')
        self.fault = refuse_connect
        self.apply()
        self.assertEqual(self.entry()['step'], 'stopped')
        self.assertEqual(self.push_calls, 1)

    def test_stop_during_interval_wait_before_intent_and_daily_cap(self):
        self.apply(); self.settle()
        d = self.draft(['Later fixture hours'])
        self.live.cfg['dailyCap'] = 1
        self.assert_refused_unchanged(d)
        self.live.cfg['dailyCap'] = 10
        def wait(seconds):
            self.wait(seconds)
            Path(self.cfg['stopFile']).touch()
        self.live.sleep = wait
        self.assert_refused_unchanged(d)
        self.assertEqual(self.push_calls, 1)

    def test_unconfirmed_then_live_notifications_and_wrong_cli_states(self):
        self.apply()
        self.live.fetch = lambda *a: b'wrong'
        self.now += timedelta(minutes=6)
        self.settle()
        self.assertEqual(self.entry()['state'], 'unconfirmed')
        self.assertIn("can't see", self.messages[-1][0])
        cid = self.entry()['change_id']
        self.assertEqual(self.live.operate('unblock', cid)['result'], 'wrong-state')
        self.live.fetch = self.fetch
        self.now += timedelta(minutes=10)
        self.settle()
        self.assertEqual(self.entry()['state'], 'live')
        self.assertEqual(self.live.operate('resolve', cid, resolution='live')['result'], 'wrong-state')

    def test_live_check_requests_pages_urls_without_redirect(self):
        seen = []
        real = self.fetch
        def spy(url, base): seen.append(url); return real(url, base)
        self.live.fetch = spy
        self.apply(); self.settle()
        self.assertEqual(self.entry()['state'], 'live')
        self.assertTrue(seen and not any('index.html' in u for u in seen))
        self.assertEqual(self.live.served_path('hike/index.html'), 'hike/')
        self.assertEqual(self.live.served_path('index.html'), '')
        self.assertEqual(self.live.served_path('a/b.html'), 'a/b')
        self.assertEqual(self.live.served_path('catalog-products.js'), 'catalog-products.js')

    def test_adopt_matching_date_and_real_difference(self):
        # adopt searches from the site commit's real date to today, so the clock must not sit before the commit (the fixed
        # fixture day 7 broke this test once the wall clock passed it).
        self.now = datetime.now(timezone.utc)
        self.assertEqual(self.live.operate('adopt')['result'], 'adopted')
        (self.site / 'style.css').write_bytes(b'changed')
        git(self.site, 'add', '-A'); git(self.site, 'commit', '-q', '-m', 'changed')
        git(self.site, 'push', '-q', 'origin', 'main')
        self.assertEqual(self.live.operate('adopt')['result'], 'differs')

    def test_baseline_confirmation_and_stop_during_baseline_build(self):
        # Different bytes, but still privacy-safe; baseline explicitly confirms them.
        build = self.live.build
        self.live.build = lambda *a, **kw: {**build(*a, **kw), 'style.css': b'new safe css'}
        preview = self.live.operate('baseline')
        self.assertEqual(preview['result'], 'preview')
        self.assertEqual(self.push_calls, 0)
        shown = Path(preview['preview_dir'])  # the exact pages the baseline would publish, for G to look at
        self.assertEqual(preview['writer_head'], self.repo.head())
        self.assertEqual((shown / 'style.css').read_bytes(), b'new safe css')
        self.assertEqual((shown / 'index.html').read_bytes(), self.live.build(self.repo.head(), self.live.day(), 'x', 'p')['index.html'])
        self.assertEqual(self.live.operate('baseline', confirm='wrong')['result'], 'preview')
        def stop_build(*a, **kw):
            result = {**build(*a, **kw), 'style.css': b'new safe css'}
            if a[3] == 'before': Path(self.cfg['stopFile']).touch()
            return result
        self.live.build = stop_build
        self.live.operate('baseline', confirm=preview['manifest'])
        self.assertEqual(self.entry()['step'], 'stopped')
        self.assertEqual(self.push_calls, 0)

    def test_baseline_confirms_with_only_the_example_placeholder_but_not_a_real_address(self):
        build = self.live.build
        page = b'<input placeholder="you@example.com">'
        def with_pages(extra):
            return lambda *a, **kw: {**build(*a, **kw), 'style.css': b'new safe css', 'index.html': page, 'community.js': b"x='You@Mail.Example.COM'", **extra}
        self.live.build = with_pages({'hike/index.html': page + b' person@gmail.com'})
        preview = self.live.operate('baseline')
        self.assertEqual((preview['result'], preview['privacy']), ('preview', ['email']))
        self.assertEqual(self.live.operate('baseline', confirm=preview['manifest'])['result'], 'preview')
        self.assertEqual(self.push_calls, 0)
        self.live.build = with_pages({'hike/index.html': page})
        preview = self.live.operate('baseline')
        self.assertEqual((preview['result'], preview['privacy']), ('preview', []))
        self.assertEqual(self.live.operate('baseline', confirm='wrong')['result'], 'preview')
        self.assertEqual(self.push_calls, 0)
        self.assertEqual(self.live.operate('baseline', confirm=preview['manifest'])['result'], 'ok')

    def test_baseline_confirms_over_random_image_bytes_but_not_an_address_in_image_metadata(self):
        # HASS-BASELINE-FIX-2: the live site's store.jpg and photo-product-054.webp hold byte runs shaped like an address.
        page = b'<input placeholder="you@example.com">'
        site = {'index.html': page, 'assets/store.jpg': junk_jpg(), 'assets/products/photo-product-054.webp': junk_webp()}
        self.live.build = lambda *a, **kw: {**site, 'assets/store.jpg': junk_jpg(exif(b'person@gmail.com'))}
        preview = self.live.operate('baseline')
        self.assertEqual((preview['result'], preview['privacy']), ('preview', ['email']))
        self.assertEqual(self.live.operate('baseline', confirm=preview['manifest'])['result'], 'preview')
        self.live.build = lambda *a, **kw: dict(site)
        preview = self.live.operate('baseline')
        self.assertEqual((preview['result'], preview['privacy'], preview['paths']), ('preview', [], 3))
        self.assertEqual(self.live.operate('baseline', confirm='wrong')['result'], 'preview')
        self.assertEqual(self.push_calls, 0)
        self.assertEqual(self.live.operate('baseline', confirm=preview['manifest'])['result'], 'ok')
        self.assertEqual(self.push_calls, 1)

    def test_undo_uses_same_path_cap_exempt_and_both_ids(self):
        self.apply(); self.settle()
        orig = self.entry()['change_id']
        self.live.cfg['dailyCap'] = 1
        undo = editor.prepare(_req(('history.revert', {'changeId': orig})), state=self.repo.state, registry=self.live.registry)['draft']
        self.assertEqual(self.apply(undo)['result'], 'applied')
        self.assertEqual(self.entry()['kind'], 'undo')
        self.assertEqual(self.entry()['orig'], orig)
        self.assertIn('undo of ' + orig, git(self.bare, 'log', '-1', '--format=%s'))
        self.settle()
        self.assertEqual(self.entry()['state'], 'live')

    def test_stop_undo_in_private_then_unblock_and_retry_no_duplicate(self):
        build = self.live.build
        def stop_build(*args, **kw):
            result = build(*args, **kw)
            if kw.get('checks'): Path(self.cfg['stopFile']).touch()
            return result
        self.live.build = stop_build
        self.apply()
        cid = self.entry()['change_id']
        self.live.build = build
        undo = editor.prepare(_req(('history.revert', {'changeId': cid})), state=self.repo.state, registry=self.live.registry)['draft']
        editor.apply(undo['change_id'], undo['draft_hash'], state=self.repo.state, registry=self.live.registry)
        self.assertEqual(self.live.operate('unblock', cid)['state'], 'closed')
        self.assertEqual(self.push_calls, 0)

    def test_outcome_crash_repeats_at_most_once_never_loses(self):
        self.apply()
        write = self.live.books.write
        def crash(j, state=None, **fields):
            if 'notified' in fields: raise Crash()
            return write(j, state, **fields)
        with mock.patch.object(self.live.books, 'write', side_effect=crash), self.assertRaises(Crash): self.settle()
        self.restart()
        self.settle()
        self.assertEqual(len(self.messages), 2)
        self.assertEqual(self.messages[0], self.messages[1])

    def test_date_only_wrong_anchor_refused_and_new_day_build_passes(self):
        build = self.live.build
        def dated(commit, today, *a, **kw):
            files = build(commit, today, *a, **kw)
            return {**files, 'style.css': today.encode()}
        self.live.build = dated
        for rel, data in dated(self.repo.head(), self.live.day(), 'x', 'base').items():
            (self.site / rel).write_bytes(data)
        git(self.site, 'add', '-A'); git(self.site, 'commit', '-q', '-m', 'dated')
        git(self.site, 'push', '-q', 'origin', 'main')
        path = self.hostdir / 'publish.json'
        a = r.read(path); a['anchor_site_commit'] = git(self.site, 'rev-parse', 'HEAD')
        a['anchor_build_today'] = '2026-11-01'; r.atomic(path, a)
        self.assert_refused_unchanged(self.draft())
        a['anchor_build_today'] = self.live.day(); r.atomic(path, a)
        self.now += timedelta(days=1)
        self.assertEqual(self.apply()['result'], 'applied')
        self.settle()
        self.assertEqual(self.entry()['state'], 'live')

    def test_resolve_reverted_requires_exact_remote_and_local_before(self):
        def lose(cwd, args):
            if args[0] == 'push': raise subprocess.TimeoutExpired('git', 60)
        self.fault = lose
        self.apply()
        cid = self.entry()['change_id']
        with self.assertRaises(ValueError): self.live.operate('resolve', cid, resolution='reverted')
        git(self.site, 'reset', '--hard', self.site_before)
        self.assertEqual(self.live.operate('resolve', cid, resolution='reverted')['state'], 'reverted')
        self.assertEqual(self.live.load()[0]['last_site_commit'], self.site_before)

    def test_real_archive_build_checks(self):
        # Exercise the production builder and subprocess against a full isolated source archive.
        full = self.root / 'full'
        full.mkdir()
        source = Path(__file__).resolve().parents[2]
        for name in ('hass', 'storefront-mockup', 'reports/hermes-handoff'):
            shutil.copytree(source / name, full / name, ignore=shutil.ignore_patterns('__pycache__', 'node_modules'))
        git(full, 'init', '-q'); git(full, 'config', 'user.name', 'fixture'); git(full, 'config', 'user.email', 'fixture@example.invalid')
        git(full, 'add', '-A'); git(full, 'commit', '-q', '-m', 'fixture')
        self.live.wt = full
        files = p.LiveEditor.build(self.live, git(full, 'rev-parse', 'HEAD'), self.live.day(), 'real', 'new', checks=True)
        self.assertIn('index.html', files)
        self.assertIn('style.css', files)
        self.assertNotIn('community-server.py', files)


class AdmittedSession(ReleaseCase):
    """ASTRA-PUBLISH-GATE invariant: with `admitFile` set, one site push starts only when, at dispatch, STOP is absent and one
    unspent, unrevoked admission within its deadline binds G's fresh coded yes to this change, draft hash and exact built commit."""

    def setUp(self):
        super().setUp()
        self.admit_path = self.hostdir / 'admit.json'
        self.cfg['admitFile'] = str(self.admit_path)
        self.live = self.open()
        self.db = sqlite3.connect(Path(editor.open_state(self.repo.state)) / 'conversation.sqlite3')
        self.addCleanup(self.db.close)
        self.db.executescript(conversation.SCHEMA)
        self.on_pushing = None
        self.n = 0

    def open(self):
        live = super().open()
        real = live.books.write
        def write(j, state=None, **fields):  # the durable `pushing` write is where a deadline, STOP or revoke can land
            out = real(j, state, **fields)
            if state == 'pushing' and getattr(self, 'on_pushing', None): self.on_pushing()
            return out
        live.books.write = write
        return live

    def fixture_build(self, commit, today, cid, label, checks=False):
        # The products file is published too, so a product change and a store change are two independent live changes.
        files = super().fixture_build(commit, today, cid, label, checks)
        files['catalog-products.js'] = git(self.repo.wt, 'show', commit + ':hass/content/products.json').encode()
        return files

    def remote_head(self): return git(self.bare, 'rev-parse', 'main')

    # What the conversation's yes handler writes: the draft row G was shown (proposed, coded) and, on G's coded yes, an
    # approvals row with the draft moved to approved, committed before editor.apply is called.
    def offer(self, draft, chat=CHAT):
        self.n += 1
        code = f'C{self.n:03d}'
        self.db.execute("INSERT INTO drafts(change_id, code, state, draft_hash, base, ops_json, summary, sender, chat, created_at)"
                        " VALUES (?, ?, 'proposed', ?, '', '[]', 'fixture', ?, ?, ?)",
                        (draft['change_id'], code, draft['draft_hash'], OWNER, chat, self.now.isoformat()))
        self.db.commit()
        return code

    def arm(self, draft, minutes=3, chat=CHAT):
        self.last_code = self.offer(draft, chat)
        out = self.live.admit(self.last_code, minutes)
        self.assertEqual(out['result'], 'ok', out)
        return out

    def yes(self, draft, chat=CHAT, at=None, draft_hash=None, sent=None, named=None, sender=OWNER, provider=None):
        """G's coded yes as the conversation records it: who sent it, from which chat, its message id, the code it named and
        the message's own send time (`sent`, default: when it was processed)."""
        if at is None: self.now += timedelta(seconds=1)  # G answers after the card and the arming, never at the same instant
        when = at or self.now
        self.db.execute("INSERT INTO approvals(sender, chat, provider_id, change_id, draft_hash, base, expires_at, approved_at, sent_at, named)"
                        " VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?)", (sender, chat, provider or f'p{self.n}-{self.now.isoformat()}', draft['change_id'],
                        draft_hash or draft['draft_hash'], (self.now + timedelta(minutes=10)).isoformat(), when.isoformat(),
                        (sent or when).isoformat(), getattr(self, 'last_code', None) if named is None else named or None))
        self.db.execute("UPDATE drafts SET state = 'approved' WHERE change_id = ? AND chat = ?", (draft['change_id'], chat))
        self.db.commit()
        return self.live.apply(draft['change_id'], draft['draft_hash'], chat=chat)

    def admission(self): return json.loads(self.admit_path.read_text())

    def assert_nothing_sent(self, before, pushes=0):
        self.assertEqual((self.push_calls, self.remote_head()), (pushes, before))

    def assert_not_published(self, step):
        self.assertEqual((self.entry()['state'], self.entry()['step']), ('not-published', step))
        self.assertEqual(git(self.site, 'rev-parse', 'HEAD'), self.site_before)

    def test_1_only_gs_fresh_coded_yes_after_arming_publishes_and_only_once(self):
        listing, before = self.draft(), self.remote_head()
        self.assertEqual(self.live.admit(listing['change_id']), {'result': 'refused', 'reason': 'bare-id'})
        self.assert_refused_unchanged(listing)  # nothing armed: refused
        armed = self.arm(listing)
        self.assert_refused_unchanged(listing)  # a direct editor call (the stock queue's form): no chat, no yes
        self.assertEqual(self.yes(listing, at=self.now - timedelta(seconds=1))['result'], 'refused')  # a yes from before arming
        self.db.execute("DELETE FROM approvals"); self.db.execute("UPDATE drafts SET state = 'proposed'"); self.db.commit()
        self.assertEqual(self.yes(listing, chat=GROUP)['result'], 'refused')  # not an owner chat
        self.assertEqual(self.yes(listing, draft_hash='0' * 64)['result'], 'refused')  # a yes for another version of it
        self.assert_nothing_sent(before)
        self.db.execute("DELETE FROM approvals"); self.db.execute("UPDATE drafts SET state = 'proposed'"); self.db.commit()
        self.assertEqual(self.admission()['state'], 'armed')
        self.now += timedelta(seconds=5)
        self.assertEqual(self.yes(listing)['result'], 'applied')
        self.assertEqual(self.push_calls, 1)
        self.assertEqual(git(self.bare, 'log', '-1', '--format=%s'), 'hass live: ' + listing['change_id'] + f" ({listing['change_id'][-4:]})")
        fact = self.admission()
        self.assertEqual((fact['state'], fact['generation'], fact['site_commit']), ('spent', armed['generation'], self.remote_head()))
        self.settle()
        self.assertEqual(self.entry()['state'], 'live')
        self.assertEqual(self.live.apply(listing['change_id'], listing['draft_hash'], chat=CHAT)['result'], 'refused')  # replay
        self.assertEqual(self.push_calls, 1)

    def test_2_a_competing_yes_neither_publishes_nor_spends_the_admission(self):
        listing, other = self.draft(), self.draft(['Fixture other hours'])
        self.arm(listing)
        self.offer(other)
        before = self.remote_head()
        self.assertEqual(self.yes(other)['result'], 'refused')  # G's genuine yes, but for a change that was not armed
        self.assertEqual(self.admission()['state'], 'armed')
        self.assert_nothing_sent(before)
        self.now += timedelta(seconds=1)
        for _ in range(2):  # two yes rows for the admitted change (should never happen): ambiguous, refused
            self.db.execute("INSERT INTO approvals(sender, chat, provider_id, change_id, draft_hash, base, expires_at, approved_at)"
                            " VALUES (?, ?, ?, ?, ?, '', ?, ?)", (OWNER, CHAT, f'dup-{_}', listing['change_id'], listing['draft_hash'],
                            (self.now + timedelta(minutes=10)).isoformat(), self.now.isoformat()))
        self.db.execute("UPDATE drafts SET state = 'approved' WHERE change_id = ?", (listing['change_id'],)); self.db.commit()
        self.assertEqual(self.live.apply(listing['change_id'], listing['draft_hash'], chat=CHAT)['result'], 'refused')
        self.assert_nothing_sent(before)
        self.assertEqual(self.admission()['state'], 'armed')

    def test_3_the_deadline_is_checked_at_launch_build_and_pushing_write_included(self):
        for i, when in enumerate(('build', 'pushing-at-expiry', 'pushing-after')):
            with self.subTest(when=when):
                if i: self.setUp()  # a fresh fixture each time: a not-published release holds the session until G checks it
                d, before = self.draft([f'Fixture {when} hours']), self.remote_head()
                expires = journal_instant(self.arm(d, 1)['expires'])
                real = self.live.build
                if when == 'build':
                    def slow(*args, **kwargs):
                        if kwargs.get('checks') or (len(args) > 4 and args[4]): self.now = expires
                        return real(*args, **kwargs)
                    self.live.build = slow
                else:
                    self.on_pushing = lambda: setattr(self, 'now', expires if when == 'pushing-at-expiry' else expires + timedelta(seconds=30))
                self.assertEqual(self.yes(d)['result'], 'applied')  # the writer took the yes; the site remote did not
                self.live.build, self.on_pushing = real, None
                self.assert_not_published('not-admitted')
                self.assert_nothing_sent(before)
                self.assertNotEqual(self.admission()['state'], 'armed')  # used: cannot be used again
                self.assertEqual(self.live.apply(d['change_id'], d['draft_hash'], chat=CHAT)['result'], 'refused')

    def test_4_revoke_replace_or_stop_before_dispatch_wins_and_the_control_pushes_once(self):
        for i, how in enumerate(('unadmit', 'replace', 'stop', 'none')):
            with self.subTest(how=how):
                if i: self.setUp()
                d, before = self.draft([f'Fixture {how} hours']), self.remote_head()
                self.arm(d)
                if how == 'unadmit': self.on_pushing = self.live.unadmit
                elif how == 'replace': self.on_pushing = lambda: r.atomic(self.admit_path, {**self.admission(), 'generation': 'f' * 16})
                elif how == 'stop': self.on_pushing = lambda: Path(self.cfg['stopFile']).touch()
                pushes = self.push_calls
                self.assertEqual(self.yes(d)['result'], 'applied')
                self.on_pushing = None
                if how == 'none':
                    self.assertEqual(self.push_calls, pushes + 1)
                    self.assertEqual(self.remote_head(), self.entry()['site_commit'])
                    continue
                self.assert_not_published('stopped' if how == 'stop' else 'not-admitted')
                self.assert_nothing_sent(before, pushes)

    def test_5_no_side_doors_and_the_read_only_capability_check(self):
        self.live.cfg.pop('admitFile')
        earlier = self.draft(['Earlier fixture hours'])
        self.assertEqual(self.apply(earlier)['result'], 'applied'); self.settle()  # a live change revert-last could take back
        self.live.cfg['admitFile'] = str(self.admit_path)
        self.now += timedelta(seconds=61)
        unrelated, before, pushes = self.draft(), self.remote_head(), self.push_calls
        self.arm(unrelated)
        refused = {'result': 'refused', 'reason': 'attended-session'}
        for args in (('baseline',), ('baseline', None, 'anything'), ('retry', earlier['change_id']), ('revert-last',)):
            with self.subTest(args=args): self.assertEqual(self.live.operate(*args), refused)
        self.assertEqual(self.live.revert_last()['result'], 'refused')  # called directly: no chat yes behind it
        self.assertEqual(self.apply(unrelated)['result'], 'refused')  # the stock queue's live.apply(cid, hash): no yes
        self.assert_nothing_sent(before, pushes)
        self.assertEqual(self.admission()['state'], 'armed')  # the unrelated admission is untouched
        cap = self.live.capability()
        self.assertEqual((cap['attended'], cap['stopped'], cap['pushAttempts'], cap['admission']['state']), (True, False, 1, 'armed'))
        self.assertEqual(self.live.operate('status')['result'], 'ok')
        self.live.cfg.pop('admitFile')  # control: outside an attended session the operator commands still run
        self.assertEqual(self.live.operate('baseline')['result'], 'preview')
        self.assertEqual(self.live.capability()['attended'], False)

    def test_6_uncertain_delivery_and_a_crash_after_spend_never_send_twice(self):
        d, before = self.draft(), self.remote_head()
        self.arm(d)
        def lost_reply(cwd, args):
            if args[0] == 'push':
                git(cwd, *args)  # the remote accepted it ...
                raise subprocess.CalledProcessError(128, 'git', stderr=b'fatal: the remote end hung up unexpectedly')  # ... reply lost
        self.fault = lost_reply
        self.assertEqual(self.yes(d)['result'], 'applied')
        self.fault = None
        self.assertEqual((self.entry()['state'], self.push_calls), ('unknown', 1))
        self.assertEqual(self.live.apply(d['change_id'], d['draft_hash'], chat=CHAT)['result'], 'refused')  # the yes replayed
        self.assertEqual(self.live.operate('retry', d['change_id']), {'result': 'refused', 'reason': 'attended-session'})
        self.restart()
        self.assertEqual(self.push_calls, 1)
        self.assertIn(self.entry()['state'], r.LANDED)  # settled from the remote + served bytes, never by sending again
        # A crash after spend, before launch: the restarted engine holds no reservation and sends nothing.
        self.now += timedelta(seconds=61)
        e, head = self.draft(['Fixture crash hours']), self.remote_head()
        self.arm(e)
        def crash(cwd, args):
            if args[0] == 'push': raise KeyboardInterrupt  # the process dies at launch, after the admission was spent
        self.fault = crash
        with self.assertRaises(KeyboardInterrupt): self.yes(e)
        self.fault = None
        self.assertEqual(self.admission()['state'], 'spent')
        self.live = self.open()
        self.live.pipeline({**self.entry(), 'state': 'applied'})
        self.assertEqual(self.remote_head(), head)
        self.assertEqual(self.live.apply(e['change_id'], e['draft_hash'], chat=CHAT)['result'], 'refused')

    def test_attended_connect_refused_is_one_attempt(self):
        d, before = self.draft(), self.remote_head()
        self.arm(d)
        def refuse_connect(cwd, args):
            if args[0] == 'push': raise subprocess.CalledProcessError(128, 'git', stderr=b'connect to host fixture port 22: Connection refused')
        self.fault = refuse_connect
        self.yes(d)
        self.assertEqual((self.entry()['step'], self.push_calls, self.remote_head()), ('connect', 1, before))

    def test_a_receipt_bound_undo_needs_its_own_admission_and_yes(self):
        listing = self.draft()
        self.arm(listing)
        self.assertEqual(self.yes(listing)['result'], 'applied'); self.settle()
        undo = editor.prepare(_req(('history.revert', {'changeId': listing['change_id']})), state=self.repo.state, registry=self.live.registry)['draft']
        self.now += timedelta(seconds=61)
        pushes = self.push_calls
        self.offer(undo)
        self.assertEqual(self.yes(undo)['result'], 'refused')  # G's yes alone: the undo was not armed
        self.db.execute("DELETE FROM approvals WHERE change_id = ?", (undo['change_id'],))
        self.db.execute("UPDATE drafts SET state = 'expired' WHERE change_id = ?", (undo['change_id'],)); self.db.commit()
        self.arm(undo)
        self.assertEqual(self.push_calls, pushes)
        self.now += timedelta(seconds=1)
        self.assertEqual(self.yes(undo)['result'], 'applied')
        self.assertEqual((self.entry()['kind'], self.entry()['orig'], self.push_calls), ('undo', listing['change_id'], pushes + 1))

    def test_admit_refuses_malformed_records_unknown_refs_and_an_open_release(self):
        d = self.draft()
        self.assertEqual(self.live.admit('ZZZZ'), {'result': 'not-found'})
        for minutes in (0, p.ADMIT_MAX_MINUTES + 1, '3'):
            self.assertEqual(self.live.admit(self.offer(d), minutes), {'result': 'refused', 'reason': 'minutes'})
        self.arm(d)
        good = self.admission()
        rows = [dict(good, expires=(self.now + timedelta(minutes=p.ADMIT_MAX_MINUTES + 1)).isoformat()), dict(good, state='weird'),
                {k: v for k, v in good.items() if k != 'generation'}, dict(good, expires='2026-01-01T00:00:00')]
        for row in rows:
            with self.subTest(row=row):
                r.atomic(self.admit_path, row)
                self.assertFalse(self.live.admitted(d['change_id'], d['draft_hash'], CHAT))
        r.atomic(self.admit_path, good)
        os.chmod(self.admit_path, 0o644)
        self.assertIsNone(self.live._read_admission())  # readable by others: not the operator's admission
        os.chmod(self.admit_path, 0o600)
        self.assertEqual(self.yes(d)['result'], 'applied')
        self.settle()
        self.assertEqual(self.live.admit(self.offer(d))['result'], 'refused')  # already released
        open_cfg = dict(self.cfg); open_cfg.pop('admitFile')
        self.assertEqual(p.LiveEditor(self.repo.state, open_cfg, self.hostdir).admit('C001'), {'result': 'refused', 'reason': 'no-admit-file'})

    def test_a_delivered_listing_card_is_admitted_by_its_job_version_and_nothing_stale_is(self):
        from hass.npp import job as npp_job
        self.db.executescript(npp_job.SCHEMA)
        listing, before = self.draft(), self.remote_head()
        def card(job, n, current, state='card_out', delivered='delivered', chat=CHAT):
            self.db.execute("INSERT INTO npp_jobs(job_id, chat, sender, photo_sha, open_request_id, state, created_at, current_version)"
                            " VALUES (?, ?, ?, 'x', 1, ?, ?, ?)", (job, chat, OWNER, state, self.now.isoformat(), current))
            self.db.execute("INSERT INTO npp_versions(job_id, n, segment_id, listing_json, listing_sha, patch_json, change_id, draft_hash,"
                            " state, delivered_at) VALUES (?, ?, ?, '{}', 'x', '{}', ?, ?, ?, ?)",
                            (job, n, self.db.execute('SELECT COUNT(*) FROM npp_versions').fetchone()[0] + 1, listing['change_id'], listing['draft_hash'], delivered,
                             self.now.isoformat() if delivered == 'delivered' else None))
            self.db.commit()
        card('job-old', 1, 2)  # replaced by a newer version
        card('job-queued', 1, 1, delivered='queued')  # never reached G
        card('job-group', 1, 1, chat=GROUP)  # not an owner chat
        card('job-done', 1, 1, state='published')
        for ref in ('job-old-1', 'job-queued-1', 'job-group-1', 'job-done-1', 'job-none-1'):
            with self.subTest(ref=ref): self.assertEqual(self.live.admit(ref), {'result': 'not-found'})
        card('job-ok', 1, 1)
        self.assertEqual(self.live.admit('job-ok-1')['change_id'], listing['change_id'])
        self.last_code = 'job-ok-1'
        self.assert_refused_unchanged(listing)  # armed is not a yes
        # G's yes on the card: the conversation writes the draft row (approved) and the approvals row, then applies.
        self.offer(listing)
        self.assertEqual(self.yes(listing)['result'], 'applied')
        self.assertEqual((self.push_calls, self.admission()['state']), (1, 'spent'))
        self.assertNotEqual(self.remote_head(), before)

    def reset_yes(self):
        self.db.execute("DELETE FROM approvals"); self.db.execute("UPDATE drafts SET state = 'proposed'"); self.db.commit()

    def test_7_the_yes_itself_must_be_sent_after_arming_name_the_card_and_come_from_its_owner(self):
        listing, before = self.draft(), self.remote_head()
        armed_at = journal_instant(self.arm(listing)['expires']) - timedelta(minutes=3)
        self.now += timedelta(seconds=20)
        cases = {  # each one a yes the conversation could have recorded after arming; none may publish
            'sent-before-arming': dict(sent=armed_at - timedelta(seconds=1)),  # already sent, only read after arming (#687 r3 item 1)
            'sent-at-arming': dict(sent=armed_at),
            'no-send-time': dict(sent=None, named=None, at=None),
            'bare-yes': dict(named=''),
            'other-code': dict(named='zzzz'),
            'other-version': dict(named='job-x-2'),
            'not-the-owner': dict(sender='+15550000000'),
        }
        for name, kw in cases.items():
            with self.subTest(case=name):
                if name == 'no-send-time':  # the conversation stores no send time it cannot prove
                    self.now += timedelta(seconds=1)
                    self.db.execute("INSERT INTO approvals(sender, chat, provider_id, change_id, draft_hash, base, expires_at, approved_at)"
                                    " VALUES (?, ?, 'p-none', ?, ?, '', ?, ?)", (OWNER, CHAT, listing['change_id'], listing['draft_hash'],
                                    (self.now + timedelta(minutes=10)).isoformat(), self.now.isoformat()))
                    self.db.execute("UPDATE drafts SET state = 'approved'"); self.db.commit()
                    self.assertEqual(self.live.apply(listing['change_id'], listing['draft_hash'], chat=CHAT)['result'], 'refused')
                else:
                    self.assertEqual(self.yes(listing, **kw)['result'], 'refused')
                self.assert_nothing_sent(before)
                self.assertEqual(self.admission()['state'], 'armed')
                self.reset_yes()
        # A message id that already carries another approval (a redelivered or replayed yes) is not a fresh yes.
        other = self.draft(['Fixture replay hours'])
        self.yes(other, provider='p-replayed', named=self.offer(other))  # that yes was for another change (not armed: refused)
        self.assertEqual(self.yes(listing, provider='p-replayed')['result'], 'refused')
        self.assert_nothing_sent(before)
        self.reset_yes()
        self.assertEqual(self.yes(listing)['result'], 'applied')  # control: G's fresh coded yes from the card's chat
        self.assertEqual((self.push_calls, self.admission()['state']), (1, 'spent'))

    def test_8_the_push_goes_only_to_the_one_proved_destination(self):
        d, before = self.draft(), self.remote_head()
        for urls in ('git@example.invalid:other/site.git', p.REMOTE + '\n' + p.REMOTE, ''):
            with self.subTest(urls=urls):
                self.push_urls = urls  # a different pushurl or a rewrite (as git expands it), several push URLs, none
                self.assertEqual(self.live.admit(self.offer(d)), {'result': 'refused', 'reason': 'destination'})
        self.push_urls = p.REMOTE
        self.assertEqual(self.arm(d)['result'], 'ok')
        self.assertEqual(self.admission()['destination'], p.REMOTE)
        self.on_pushing = lambda: setattr(self, 'push_urls', 'git@example.invalid:other/site.git')  # changed after arming
        self.assertEqual(self.yes(d)['result'], 'applied')
        self.on_pushing = None
        self.assert_not_published('not-admitted')
        self.assert_nothing_sent(before)

    def test_push_destination_reads_gits_own_expansion(self):
        # Real git, no wrapper: pushurl, pushInsteadOf and insteadOf all change where `git push origin` goes.
        repo = self.root / 'dest'
        git(self.root, 'init', '-q', str(repo))
        git(repo, 'remote', 'add', 'origin', p.REMOTE)
        live = SimpleNamespace(cfg=self.cfg, git=lambda *args: git(repo, *args))
        self.assertEqual(p.LiveEditor.push_destination(live), p.REMOTE)
        for key, value in (('remote.origin.pushurl', '/tmp/elsewhere.git'), ('url./tmp/elsewhere.git.pushInsteadOf', p.REMOTE),
                           ('url./tmp/elsewhere.git.insteadOf', 'git@github-avocadoman:')):
            with self.subTest(key=key):
                git(repo, 'config', key, value)
                self.assertIsNone(p.LiveEditor.push_destination(live))
                git(repo, 'config', '--unset', key)
        git(repo, 'config', '--add', 'remote.origin.pushurl', p.REMOTE)
        git(repo, 'config', '--add', 'remote.origin.pushurl', '/tmp/elsewhere.git')
        self.assertIsNone(p.LiveEditor.push_destination(live))  # two push URLs: one push would go to both

    def test_release_config_accepts_only_an_absolute_admit_file(self):
        cfg = dict(siteCheckout='/fixture/site', siteRemote=p.REMOTE, liveUrl=p.URL, stopFile='/fixture/STOP')
        self.assertEqual(p.release_config({**cfg, 'admitFile': '/fixture/admit.json'})['admitFile'], '/fixture/admit.json')
        self.assertNotIn('admitFile', p.release_config(cfg))
        for bad in ('admit.json', 3, None):
            with self.subTest(bad=bad), self.assertRaises(ValueError): p.release_config({**cfg, 'admitFile': bad})


def journal_instant(value): return datetime.fromisoformat(value)


for _name in dir(ReleaseCase):  # the engine's own tests run once, in ReleaseCase; only this class's tests run here
    if _name.startswith('test') and _name not in AdmittedSession.__dict__:
        setattr(AdmittedSession, _name, None)


class PureTests(unittest.TestCase):
    def test_privacy_exact_values_per_path_and_owner_even_unchanged(self):
        before = {'index.html': b'first@gmail.com 555-111-2222'}
        rows = [({'index.html': b'first@gmail.com 555-111-2222'}, '', (), []),
                ({'index.html': b'other@gmail.com 555-111-2222'}, '', (), ['email']),
                ({'index.html': b'first@gmail.com 555-333-4444'}, '', (), ['phone']),
                ({**before, 'new.html': before['index.html']}, '', (), ['email', 'phone']),
                (before, 'ghp_' + 'a' * 25, (), ['github']),
                (before, '', ('first@gmail.com',), ['owner'])]
        for files, message, forbidden, expected in rows:
            with self.subTest(expected=expected): self.assertEqual(p.privacy(files, before, message, forbidden), expected)
        for value in ('-----BEGIN', 'AKIA' + 'A'*16, 'sk-' + 'a'*20, 'xoxb-abc', '/home/fixture/data', '127.0.0.1', 'x.sqlite3', 'iMessage;fixture'):
            self.assertTrue(p.privacy({'new': value.encode()}, {}, ''))

    def test_privacy_ignores_only_reserved_example_addresses(self):
        # HASS-BASELINE-FIX-1: the live form placeholder you@example.com cannot be personal; nothing else is relaxed.
        ignored = ['you@example.com', 'You@Mail.Example.COM', 'a@EXAMPLE.ORG', 'a@x.y.example.net', 'a@example.net',
                   'a@site.example', 'a@host.test', 'a@host.INVALID', 'a@host.localhost', '<input placeholder="you@example.com">']
        for value in ignored:
            for path in ('index.html', 'community.js', 'hike/index.html'):
                with self.subTest(value=value, path=path): self.assertEqual(p.privacy({path: value.encode()}, {}, ''), [])
        blocked = ['person@gmail.com', 'you@notexample.com', 'you@example.com.evil.org', 'you@example.comx', 'you@xexample.org',
                   'you@example.co', 'you@mytest.org', 'you@test.example.com.au', 'you@example-com.com', 'you@invalid.com']
        for value in blocked:
            with self.subTest(value=value): self.assertEqual(p.privacy({'index.html': value.encode()}, {}, ''), ['email'])
        mixed = b'you@example.com and person@gmail.com'
        self.assertEqual(p.privacy({'index.html': mixed}, {}, ''), ['email'])
        # Other kinds are untouched next to a placeholder.
        self.assertEqual(p.privacy({'index.html': b'you@example.com 555-111-2222'}, {}, ''), ['phone'])
        self.assertEqual(p.privacy({'a.js': b'you@example.com ghp_' + b'a' * 25}, {}, ''), ['github'])
        self.assertEqual(p.privacy({'a.js': b'you@example.com'}, {}, '', ('you@example.com',)), ['owner'])
        self.assertEqual(p.privacy({'a.js': b'ok'}, {}, 'msg you@example.com person@gmail.com'), ['email'])
        self.assertEqual(p.privacy({'a.js': b'ok'}, {}, 'msg you@example.com'), [])

    def test_email_screen_ignores_random_image_bytes_but_finds_real_addresses_anywhere(self):
        # HASS-BASELINE-FIX-2: the exact runs from the live store.jpg and photo-product-054.webp never count, in any file.
        for path, data in (('assets/store.jpg', junk_jpg()), ('assets/products/photo-product-054.webp', junk_webp()),
                           ('blob', junk_jpg()), ('index.html', b'x w@J.Wa y .@0y.Ty z'), ('a.js', b'"w@J.Wa",".@0y.Ty"')):
            with self.subTest(path=path):
                self.assertEqual(p.privacy({path: data}, {}, ''), [])
                self.assertEqual(p.pattern_hits('email', p.PATTERNS['email'], data.decode('latin1')), set())
        real = (b'person@gmail.com', b'PERSON@GMAIL.COM', b'first.last+tag@mail.Gmail.Com', b'abc@site.co.uk')
        for value in real:
            for path, data in (('index.html', b'<p>Email ' + value + b'.</p>'), ('a.js', b'x="...' + value + b'"'),
                               ('community.json', b'{"e": "' + value + b'"}'), ('notes.txt', value),
                               ('menu.pdf', b'%PDF-1.4\n(' + value + b') Tj'), ('assets/store.jpg', junk_jpg(exif(value))),
                               ('assets/products/photo-product-054.webp', junk_webp(exif(value))), ('blob', junk_jpg(exif(value)))):
                with self.subTest(value=value, path=path): self.assertEqual(p.privacy({path: data}, {}, ''), ['email'])
        # A binary file also needs a local part of 3+ characters and a listed top-level domain; text needs neither.
        for value in (b'ab@gmail.com', b'person@site.zz'):
            with self.subTest(value=value):
                self.assertEqual(p.privacy({'index.html': value}, {}, ''), ['email'])
                self.assertEqual(p.privacy({'assets/store.jpg': junk_jpg(exif(value))}, {}, ''), [])
        # Reserved example addresses stay ignored, in text and in images.
        for value in (b'you@example.com', b'person@mail.example.org', b'You@Mail.Example.COM'):
            for path, data in (('index.html', value), ('assets/store.jpg', junk_jpg(exif(value)))):
                with self.subTest(value=value, path=path): self.assertEqual(p.privacy({path: data}, {}, ''), [])
        # Other kinds still fire inside binary bytes.
        self.assertEqual(p.privacy({'assets/store.jpg': junk_jpg(b'\x00555-111-2222\x00')}, {}, ''), ['phone'])
        self.assertEqual(p.privacy({'assets/store.jpg': junk_jpg(b'Mike')}, {}, '', ('Mike',)), ['owner'])

    def test_fetch_rejects_redirect_http_and_foreign_host(self):
        for url in ('http://theavocadoman.com/x', 'https://elsewhere.invalid/x', 'https://theavocadoman.com:444/x'):
            with self.assertRaises(ValueError): p.fetch_live(url, p.URL)
        with self.assertRaises(ValueError): p.NoRedirect().redirect_request(None, None, None, None, None, None)
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'a' * (2*1024*1024 + 1)
        opener = mock.Mock(); opener.open.return_value = response
        with mock.patch.object(p.urllib.request, 'build_opener', return_value=opener):
            with self.assertRaises(ValueError): p.fetch_live(p.URL + '/x', p.URL)

    def test_the_live_check_names_its_agent_and_accept_so_the_cdn_serves_the_published_bytes(self):
        # Cloudflare answers "Python-urllib/x" with 403 on the live site, and adds its analytics script to a page requested
        # without an Accept header; either way a published change never reads back byte for byte.
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'page'
        opener = mock.Mock(); opener.open.return_value = response
        with mock.patch.object(p.urllib.request, 'build_opener', return_value=opener):
            self.assertEqual(p.fetch_live(p.URL + '/x?hass=chg-0', p.URL), b'page')
        [(request,), _kw] = opener.open.call_args
        self.assertEqual(request.full_url, p.URL + '/x?hass=chg-0')
        self.assertEqual(request.get_header('User-agent'), 'hass-live-check/1 (+https://theavocadoman.com)')
        self.assertEqual(request.get_header('Accept'), '*/*')

    def test_release_config_is_closed_and_bounded(self):
        cfg = dict(siteCheckout='/fixture/site', siteRemote=p.REMOTE, liveUrl=p.URL, stopFile='/fixture/STOP')
        self.assertEqual(p.release_config(cfg)['dailyCap'], 10)
        for over in ({'extra': True}, {'dailyCap': True}, {'dailyCap': 51}, {'minIntervalSeconds': 59},
                     {'verifyMinutes': 61}, {'siteRemote': 'other'}, {'liveUrl': 'http://theavocadoman.com'}, {'stopFile': 'relative'}):
            with self.subTest(over=over), self.assertRaises(ValueError): p.release_config({**cfg, **over})


def exif(value): return b'Exif\x00\x00MM\x00*\x00\x00\x00\x08Artist\x00' + value + b'\x00\x01\x02'


# Fake images around the exact byte runs found in the live site's images, with non-alphanumeric and digit neighbours.
def junk_jpg(extra=b''):
    return b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01' + extra + b'\x8fw@J.Wa\x03\xc1\x00w@J.Wa7\xffw@J.Wa'


def junk_webp(extra=b''):
    return b'RIFF\x02\x1b\x01\x00WEBPVP8 ' + extra + b'\xe2.@0y.Ty\x9a\x00.@0y.Ty3\x0c.@0y.Ty'


if __name__ == '__main__': unittest.main()
