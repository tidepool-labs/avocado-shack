"""Fixture-only release integration: local bare Git, real editor, injected clock/fetch/faults."""
import contextlib
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import Any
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
        out = subprocess.run(['git', '-C', str(self.bare), 'show', 'main:' + rel], capture_output=True)
        if out.returncode: raise urllib.error.HTTPError(url, 404, 'Not Found', None, None)  # the site answers 404
        return out.stdout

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
        self.live.conv.npp_posted = lambda cid, site: 'Posted: https://example.test/?item=x#market (say undo to take it down)'
        self.assertEqual(self.apply()['result'], 'applied')
        self.settle()
        self.assertEqual(self.entry()['state'], 'live')
        self.assertEqual(self.messages[-1], ('Posted: https://example.test/?item=x#market (say undo to take it down)', []))

    def test_the_owner_sees_the_posted_link_itself_not_the_safe_line(self):
        # Contract NPP-G S13: the owner reads `Posted: <item link>` exactly as written. The link carries the product id on purpose,
        # so the line must reach the outbox with ids_ok; the outbox below runs the real voice guard, as Outbox.add does.
        # Bug: notify() added it without ids_ok, the guard saw "an id like photo-product-001" and sent voice.SAFE_LINE instead,
        # so after his yes the owner never learnt where his listing is.
        posted = npp_reply.posted(conversation.npp_package.assets()[2], 'photo-product-042', p.URL)
        self.assertNotEqual(voice.check(posted), [])  # the id in the link is what the guard refuses without ids_ok
        sent = []
        self.live.conv.outbox.add = lambda chat, text, attachments, **flags: sent.append((voice.guard(text, **flags)[0], attachments))
        self.live.conv.npp_posted = lambda cid, site: posted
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

    def pending_counter(self):
        source = self.live.wt / 'storefront-mockup'
        (source / 'style.css').write_text('.counter-home #catalog-grid a.food-card-top .counter-generic { display: none; }')
        (source / 'shop.js').write_text("/*counter-generic*/ const tags=''+(isNew(p,pinNow||undefined)?'<span>New</span>':'')")
        git(self.live.wt, 'add', 'storefront-mockup')
        git(self.live.wt, 'commit', '-q', '-s', '-m', 'legacy counter')
        assets = {name: (source / name).read_bytes() for name in ('style.css', 'shop.js')}
        self.live.build = lambda *a, **kw: {**self.fixture_build(*a, **kw), **assets}
        p.sitegen.write_files(assets, self.site)
        git(self.site, 'add', '-A')
        git(self.site, 'commit', '-q', '-s', '-m', 'same legacy counter')
        git(self.site, 'push', '-q', 'origin', 'main')
        r.atomic(self.hostdir / 'publish.json', dict(anchor_site_commit=git(self.site, 'rev-parse', 'HEAD'),
            anchor_build_today=self.live.day(), anchor_seq=0, anchor_at=self.now.isoformat()))
        return source, assets

    def test_pending_counter_layout_holds_product_before_saving_but_not_unrelated_edits(self):
        source, assets = self.pending_counter()
        card = self.repo.prepare(_req((DESC, {'id': 'photo-product-001', 'description': 'Ripe and creamy.'})))['draft']
        before = self.repo.head()
        reply = self.apply(card)
        self.assertEqual(reply['result'], 'refused')
        self.assertIn('card layout', reply['reason'])
        self.assertEqual((self.repo.head(), self.push_calls, self.live.books.journals()), (before, 0, []))
        self.assertEqual(self.apply(self.draft())['result'], 'applied')
        for rel, data in assets.items():
            self.assertEqual((self.site / rel).read_bytes(), data)
        approved = p.sitegen.counter_card_layout(source)
        self.assertFalse(self.live._pending_counter(self.live.wt, approved))
        # After adoption, a design change to CSS alone cannot restore the previous script.
        (source / 'style.css').write_text('body { color: black; }')
        self.assertEqual(p.sitegen.counter_card_layout(source), {'shop.js': approved['shop.js']})

    def layout_builds(self):
        """A builder that behaves like build(): a baseline takes the pending layout along unless it is asked to keep the old one."""
        source, old = self.pending_counter()
        new = p.sitegen.counter_card_layout(source)
        self.live.build = lambda commit, today, cid, label, checks=False, keep_layout=False: {
            **self.fixture_build(commit, today, cid, label, checks), **(old if label != 'baseline' or keep_layout else new),
            **({'assets/products/photo-new.webp': b'picture'} if label == 'baseline' else {})}
        return old, new

    def test_build_keeps_the_pending_layout_out_of_a_baseline_only_when_asked(self):
        with (mock.patch.object(p, 'load_and_validate'), mock.patch.object(p.tarfile, 'open'), mock.patch.object(self.live, '_pending_counter', return_value=True),
              mock.patch.object(p.sitegen, 'publish_files') as made):
            for label, extra, want in (('baseline', {}, False), ('baseline', {'keep_layout': True}, True), ('new', {}, True)):
                p.LiveEditor.build(self.live, self.repo.head(), self.live.day(), 'x', label, **extra)
                self.assertEqual(made.call_args.kwargs['preserve_counter'], want, (label, extra))

    def test_a_picture_baseline_can_leave_the_pending_layout_out(self):
        # Bug (AGE-7674): releasing 64 pictures as a baseline would have taken the unreleased card layout along.
        old, _ = self.layout_builds()
        plain, kept = self.live.operate('baseline'), self.live.operate('baseline', keep_layout=True)
        self.assertEqual((plain['new_layout'], kept['new_layout']), (True, False))
        self.assertNotEqual(plain['manifest'], kept['manifest'])
        for rel, data in old.items():
            self.assertEqual((Path(kept['preview_dir']) / rel).read_bytes(), data)
        self.assertEqual(self.live.operate('baseline', confirm=kept['manifest'])['result'], 'preview')   # the code without the switch
        self.assertEqual(self.push_calls, 0)
        self.assertEqual(self.live.operate('baseline', confirm=kept['manifest'], keep_layout=True)['result'], 'ok')
        self.assertEqual(self.push_calls, 1)
        for rel, data in old.items():
            self.assertEqual((self.site / rel).read_bytes(), data)

    def test_bytes_nobody_confirmed_are_not_published_while_a_layout_is_pending(self):
        self.layout_builds()
        kept, real = self.live.operate('baseline', keep_layout=True), self.live.build
        calls = []

        def moved(*args, **kw):   # the first build is the confirmed one; after the yes the content is another
            calls.append(args)
            return real(*args, **kw) if len(calls) == 1 else {**real(*args, **kw), 'late.txt': b'x'}
        self.live.build = moved
        self.live.operate('baseline', confirm=kept['manifest'], keep_layout=True)
        self.assertEqual(self.push_calls, 0)
        self.assertNotIn(self.entry()['state'], p.journal.LANDED)

    def test_a_changed_baseline_is_never_published_without_a_new_yes(self):
        # Bug (review of #861): with no layout pending both rebuilds are the same, and that counted as confirmed. First try and retry.
        extra = {'late.txt': b'new day'}
        plain = lambda *a, checks=False, keep_layout=False: {**self.fixture_build(*a, checks), 'assets/products/photo-new.webp': b'picture'}  # noqa: E731
        later = lambda *a, **kw: {**plain(*a, **kw), **extra}  # noqa: E731
        self.live.build = plain
        code = self.live.operate('baseline')['manifest']
        builds = []

        def moved(*a, **kw):
            builds.append(a)
            return (plain if len(builds) == 1 else later)(*a, **kw)
        self.live.build = moved
        self.live.operate('baseline', confirm=code)
        entry = self.entry()
        self.assertEqual((entry['state'], self.push_calls), ('not-published', 0))
        self.live.operate('retry', entry['change_id'])
        self.assertEqual((self.entry()['state'], self.push_calls), ('not-published', 0))
        self.live.build = plain   # the confirmed bytes again: the same yes still holds
        self.live.operate('retry', entry['change_id'])
        self.assertIn(self.entry()['state'], p.journal.LANDED)
        self.assertEqual(self.push_calls, 1)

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

    def test_the_check_and_the_link_use_the_configured_address_and_no_other(self):
        # The address may change between two messages, while the conversation still holds the settings of the last one.
        self.live.conv.settings = {'liveSite': 'theavocadoman.com'}
        self.live.conv.npp_posted = lambda cid, site: npp_reply.posted(conversation.npp_package.assets()[2], 'photo-product-042', site)
        for url in (*p.LIVE_URLS, p.URL):
            with self.subTest(url=url):
                seen, real = [], self.fetch
                self.live.cfg['liveUrl'] = url
                self.live.fetch = lambda target, base: (seen.append((target.startswith(url + '/'), base)), real(target, base))[1]
                self.apply(self.draft([f'Fixture hours {len(self.live.books.journals())}'])); self.settle()
                self.assertEqual(self.entry()['state'], 'live')
                self.assertEqual(set(seen), {(True, url)})
                self.assertTrue(self.messages[-1][0].startswith(f'Posted: {url}/?item='), self.messages[-1][0])
                self.now += timedelta(seconds=61)

    def test_the_site_map_may_change_with_the_shop_settings_and_with_nothing_else(self):
        # Showing an information page (a shop setting) adds it to the site map; a product change that touches the map is refused.
        real = self.live.build  # here every writer commit gives another map
        self.live.build = lambda commit, *a, **kw: {**real(commit, *a, **kw), p.sitegen.SITEMAP: commit.encode()}
        p.sitegen.write_files({p.sitegen.SITEMAP: self.repo.head().encode()}, self.site)
        git(self.site, 'add', '-A'); git(self.site, 'commit', '-q', '-m', 'site map'); git(self.site, 'push', '-q', 'origin', 'main')
        r.atomic(self.hostdir / 'publish.json', dict(anchor_site_commit=git(self.site, 'rev-parse', 'HEAD'),
            anchor_build_today=self.live.day(), anchor_seq=0, anchor_at=self.now.isoformat()))
        self.apply(); self.settle()
        self.assertEqual((self.entry()['state'], self.push_calls), ('live', 1))
        self.now += timedelta(seconds=61)
        self.apply(self.repo.prepare(_req((DESC, {'id': 'photo-product-001', 'description': 'Ripe and creamy.'})))['draft'])
        self.assertEqual((self.entry()['state'], self.push_calls), ('not-published', 1))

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

    def _rollback_entry(self) -> dict[str, Any]:
        # The old checkout and bare main really match; a different commit records all three kinds of change.
        after = {'index.html': b'new page', 'new.webp': b'new photo'}
        for rel, data in after.items(): (self.site / rel).write_bytes(data)
        git(self.site, 'rm', '-q', 'style.css')
        git(self.site, 'add', '-A')
        git(self.site, 'commit', '-q', '-m', 'synthetic release')
        now, writer = self.now.isoformat(), self.repo.head()
        j = dict(change_id='chg-000000000123', code='proof', kind='baseline', orig=None, draft_hash='fixture',
                 writer_before=writer, writer_after=writer, site_before=self.site_before, today=self.live.day(),
                 seq=1, push_attempts=[now], state='unknown', notified=[], at=now,
                 site_commit=git(self.site, 'rev-parse', 'HEAD'), manifest={rel: p.sha(data) for rel, data in after.items()},
                 removed=['style.css'], checked_at=now, next_check=(self.now + timedelta(minutes=2)).isoformat())
        git(self.site, 'reset', '--hard', self.site_before)
        self.live.books.write(j)
        self.live.cfg['liveUrl'] = 'https://fixture.invalid'
        self.live.conv = None
        return j

    def test_resolve_reverted_requires_each_old_visitor_and_fresh_probe(self):
        j = self._rollback_entry()
        old = {'': self.base['index.html'], 'style.css': self.base['style.css'], 'new.webp': 404}
        probes = set()
        cases = ((('', False), b'new page'), (('', True), b'new page'), (('style.css', True), 404),
                 (('new.webp', False), b'fallback 200'), (('new.webp', True), b'new photo'),
                 (('new.webp', True), 503), (('new.webp', False), ValueError('redirect')),
                 (('', False), OSError('offline')), (None, None))
        for state in ('unknown', 'unconfirmed'):
            for wrong, outcome in cases:
                with self.subTest(state=state, wrong=wrong, outcome=outcome):
                    self.live.books.write(j, state)
                    calls = {}

                    def fetch(url, base):
                        self.assertEqual(base, 'https://fixture.invalid')
                        self.assertTrue(url.startswith(base + '/'))
                        path, _, query = url[len(base) + 1:].partition('?')
                        request = (path, bool(query))
                        calls[request] = query
                        answer = outcome if request == wrong else old[path]
                        if isinstance(answer, Exception): raise answer
                        if isinstance(answer, int): raise urllib.error.HTTPError(url, answer, 'fixture', Message(), None)
                        return answer

                    self.live.fetch = fetch
                    with mock.patch.object(self.live.books, 'write', wraps=self.live.books.write) as write:
                        result = self.live.operate('resolve', j['change_id'], resolution='reverted')
                        if wrong is not None:
                            write.assert_not_called()
                            self.assertEqual(result['result'], 'unconfirmed')
                            self.assertEqual(self.entry()['state'], state)
                            continue
                        self.assertEqual(self.entry()['state'], 'reverted')
                        self.assertEqual(result['result'], 'ok')
                        self.assertEqual(write.call_count, 1)
                    self.assertEqual(calls.keys(), {(path, tagged) for path in old for tagged in (False, True)})
                    tagged = {query for query in calls.values() if query}
                    self.assertTrue(tagged.isdisjoint(probes | {'hass=' + j['change_id']}))
                    probes.update(tagged)

    def test_resolve_reverted_refuses_partial_journal_and_leaves_overdue_entry_pending(self):
        j = self._rollback_entry()
        self.now += timedelta(hours=1)  # No due background read may settle or edit this manual attempt.
        for incomplete in ({**j, 'manifest': {'index.html': j['manifest']['index.html']}},
                           {k: v for k, v in j.items() if k != 'removed'}):
            with self.subTest(incomplete=incomplete.keys()):
                self.live.books.write(incomplete, 'unconfirmed')
                with mock.patch.object(self.live, 'fetch', return_value=b'stale') as fetch, mock.patch.object(self.live.books, 'write') as write:
                    self.assertEqual(self.live.operate('resolve', j['change_id'], resolution='reverted')['result'], 'unconfirmed')
                    fetch.assert_not_called()
                    write.assert_not_called()
                self.assertEqual(self.entry()['state'], 'unconfirmed')

    def test_resolve_reverted_rechecks_local_and_remote_after_good_reads(self):
        j = self._rollback_entry()
        for drift in ('local', 'remote'):
            with self.subTest(drift=drift):
                seen = []

                def fetch(url, base):
                    seen.append(url)
                    if len(seen) == 1:
                        if drift == 'local': git(self.site, 'reset', '--hard', j['site_commit'])
                        else: git(self.site, 'push', '-q', 'origin', j['site_commit'] + ':refs/heads/main')
                    if '/new.webp' in url: raise urllib.error.HTTPError(url, 410, 'fixture', Message(), None)
                    return self.base['style.css' if '/style.css' in url else 'index.html']

                self.live.fetch = fetch
                with mock.patch.object(self.live.books, 'write') as write, self.assertRaisesRegex(ValueError, 'site-state'):
                    self.live.operate('resolve', j['change_id'], resolution='reverted')
                write.assert_not_called()
                self.assertEqual(len(seen), 6)
                self.assertEqual(self.entry()['state'], 'unknown')
                git(self.site, 'reset', '--hard', self.site_before)

    def test_resolve_live_still_accepts_a_fully_served_release(self):
        j = self._rollback_entry()
        git(self.site, 'push', '-q', 'origin', j['site_commit'] + ':refs/heads/main')
        for state in ('unknown', 'unconfirmed'):
            with self.subTest(state=state):
                self.live.books.write(j, state)
                self.assertEqual(self.live.operate('resolve', j['change_id'], resolution='live')['state'], 'live')

    def test_a_release_of_more_than_ten_files_is_settled_by_the_attended_resolve_only(self):
        # chg-7cb8de7b09ff changed 63 pictures: all were served, yet no check could ever call it live, so every later change and undo was held.
        build, extra = self.live.build, {}
        self.live.build = lambda *a, **kw: {**build(*a, **kw), **extra}
        self.live.cfg['liveUrl'] = 'https://fixture.invalid'

        def release():
            self.now += timedelta(seconds=61)
            preview = self.live.operate('baseline')
            self.live.operate('baseline', confirm=preview['manifest'])
            self.assertEqual(self.entry()['state'], 'pushed')
            self.now += timedelta(minutes=30)
            self.settle()
            self.now += timedelta(minutes=30)
            self.settle()
            self.assertEqual(self.entry()['state'], 'unconfirmed')   # everything is served; the background check stays bounded
            return preview, self.entry()['change_id']

        def resolve(cid, how, wrong=None):
            """The answer when `wrong` (a file, at the visitor's address or the probe's) is served as something else."""
            def fetch(url, base):
                rel, _, probe = url[len(base) + 1:].partition('?')
                return b'something else' if (rel, bool(probe)) == wrong else self.fetch(url, base)
            self.live.fetch = fetch
            try: return self.live.operate('resolve', cid, resolution=how)['result']
            finally: self.live.fetch = self.fetch

        changed, gone, new = ([f'assets/products/{kind}-{i:02}.webp' for i in range(11)] for kind in ('changed', 'gone', 'new'))
        extra.update({rel: b'first ' + rel.encode() for rel in changed + gone})
        preview, first = release()
        self.assertEqual((preview['changed'], preview['removed'], preview['needs_resolve']), (22, 0, True))
        self.assertEqual(self.live.operate('baseline')['result'], 'held')
        self.assertEqual(resolve(first, 'live'), 'ok')
        before = self.entry()['site_commit']

        extra.clear()
        extra.update({rel: b'second ' + rel.encode() for rel in changed + new})
        preview, second = release()
        self.assertEqual((preview['changed'], preview['removed'], preview['needs_resolve']), (22, 11, True))
        for rel in (changed[0], changed[-1], new[-1], gone[0], gone[-1]):
            for probe in (False, True):
                self.assertEqual(resolve(second, 'live', (rel, probe)), 'unconfirmed', (rel, probe))
                self.assertEqual(self.entry()['state'], 'unconfirmed')

        # The same release taken back by hand: the old bytes, the removed files back and the new ones gone, all of them.
        git(self.site, 'push', '-q', '--force', 'origin', before + ':refs/heads/main')
        git(self.site, 'reset', '-q', '--hard', before)
        self.assertEqual(resolve(second, 'live'), 'unconfirmed')
        for rel in (changed[-1], gone[-1], new[0], new[-1]):
            for probe in (False, True):
                self.assertEqual(resolve(second, 'reverted', (rel, probe)), 'unconfirmed', (rel, probe))
        self.assertEqual(resolve(second, 'reverted'), 'ok')
        self.assertEqual(self.entry()['state'], 'reverted')

        # Ten files are proved without a person, and the preview says so.
        extra.clear()
        extra.update({rel: b'first ' + rel.encode() for rel in changed + gone} | {rel: b'third' for rel in changed[:10]})
        self.now += timedelta(seconds=61)
        preview = self.live.operate('baseline')
        self.assertEqual((preview['changed'], preview['removed'], preview['needs_resolve']), (10, 0, False))
        self.live.operate('baseline', confirm=preview['manifest'])
        self.settle()
        self.assertEqual(self.entry()['state'], 'live')

    def test_real_archive_build_checks(self):
        # Exercise the production builder and subprocess against a full isolated source archive.
        full = self.root / 'full'
        full.mkdir()
        source = Path(__file__).resolve().parents[2]
        for name in ('hass', 'storefront-mockup'):
            shutil.copytree(source / name, full / name, ignore=shutil.ignore_patterns('__pycache__', 'node_modules'))
        git(full, 'init', '-q'); git(full, 'config', 'user.name', 'fixture'); git(full, 'config', 'user.email', 'fixture@example.invalid')
        git(full, 'add', '-A'); git(full, 'commit', '-q', '-m', 'fixture')
        self.live.wt = full
        files = p.LiveEditor.build(self.live, git(full, 'rev-parse', 'HEAD'), self.live.day(), 'real', 'new', checks=True)
        self.assertIn('index.html', files)
        self.assertIn('style.css', files)
        self.assertNotIn('community-server.py', files)


FAKE_SSH = r'''#!{python}
"""Recording SSH fixture (no network): maps user@host:port/path to a local bare repo and runs git's own service there."""
import json, os, sys
LOG, MODE, MAP = {log!r}, {mode!r}, {mapping!r}
args, opts, port, i = sys.argv[1:], [], None, 0
while i < len(args) and args[i].startswith('-'):
    if args[i] == '-p': port = args[i + 1]; i += 2; continue
    if args[i] in ('-o', '-F', '-i'): opts.append(args[i] + ' ' + args[i + 1]); i += 2; continue
    opts.append(args[i]); i += 1
dest, command = args[i], ' '.join(args[i + 1:])
user, _, host = dest.rpartition('@')
service, _, path = command.partition(' ')
path = path.strip("'")
known = next((o.split('=', 1)[1] for o in opts if o.startswith('-o UserKnownHostsFile=')), None)
ident = next((o.split('=', 1)[1] for o in opts if o.startswith('-o IdentityFile=')), None)
mode = open(MODE).read().strip() if os.path.exists(MODE) else 'ok'
target = MAP.get(f'{{user}}@{{host}}:{{port}}{{path}}')
with open(LOG, 'a') as f:  # ident_ino: the inode of the key file ssh would open now, at connect time
    f.write(json.dumps(dict(user=user, host=host, port=port, path=path, service=service, opts=opts, target=target,
                            known=open(known).read() if known and os.path.exists(known) else None,
                            ident_ino=os.stat(ident).st_ino if ident and os.path.exists(ident) else None)) + '\n')
if target is None:
    sys.stderr.write(f'ssh: Could not resolve hostname {{host}}: Name or service not known\n'); sys.exit(255)
if service == 'git-receive-pack' and mode == 'refuse-push':
    sys.stderr.write(f'ssh: connect to host {{host}} port {{port}}: Connection refused\n'); sys.exit(255)
if service == 'git-upload-pack' and mode == 'lose-readback' and '"git-receive-pack"' in open(LOG).read():  # after the push only
    sys.stderr.write('Connection closed by remote host\n'); sys.exit(255)
os.execv('/usr/bin/git', ['git', service.removeprefix('git-'), target])
'''


class SealedLaunch:
    """DESIGN 687-R4 offline launch fixture: a recording SSH stand-in (the trusted ssh, patched) in front of two disposable
    receivers: the approved one (the site's bare repo, at the fixed endpoint) and a decoy (another repo on the same host and
    another host). Launches are counted from what the receivers' SSH side actually saw, not from proposed argv."""

    def seal(self):
        self.decoy = self.root / 'decoy.git'
        git(self.root, 'init', '--bare', '-q', '-b', 'main', str(self.decoy))
        self.ssh_log, self.ssh_mode = self.root / 'ssh.log', self.root / 'ssh.mode'
        mapping = {f'{p.LAUNCH_USER}@{p.LAUNCH_HOST}:{p.LAUNCH_PORT}{p.LAUNCH_PATH}': str(self.bare),
                   f'{p.LAUNCH_USER}@{p.LAUNCH_HOST}:{p.LAUNCH_PORT}/Grahammmm/other.git': str(self.decoy),
                   'git@decoy.example:22/Grahammmm/theavocadoman-site.git': str(self.decoy)}
        fake = self.root / 'fake-ssh'
        fake.write_text(FAKE_SSH.format(python=sys.executable, log=str(self.ssh_log), mode=str(self.ssh_mode), mapping=mapping))
        fake.chmod(0o755)
        patcher = mock.patch.object(p, 'TRUSTED_SSH', str(fake))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.identity = self.root / 'site-identity'
        self.identity.write_text('fixture identity, never a real key\n')
        self.identity.chmod(0o600)
        self.cfg['launchIdentity'] = str(self.identity)

    def ssh_calls(self, service='git-receive-pack'):
        if not self.ssh_log.exists(): return []
        return [c for c in map(json.loads, self.ssh_log.read_text().splitlines()) if c['service'] == service]

    @property
    def push_calls(self):
        return len(self.ssh_calls()) if hasattr(self, 'ssh_log') else getattr(self, '_wrapper_pushes', 0)

    @push_calls.setter
    def push_calls(self, value): self._wrapper_pushes = value  # ReleaseCase's checkout wrapper; attended pushes never use it


class AdmittedSession(SealedLaunch, ReleaseCase):
    """DESIGN 687-R4: with `admitFile` set, one G reply buys one launch: the reply carrying this generation's challenge (shown
    only on the card sent after arming) reserves it; dispatch spends it under the admission lock, checks STOP and the deadline
    and pushes exactly the verified commit to the fixed endpoint from a gate-private repo, reading it back there."""

    def setUp(self):
        super().setUp()
        self.seal()
        self.admit_path = self.hostdir / 'admit.json'
        self.cfg['admitFile'] = str(self.admit_path)
        self.cfg['sessionEnd'] = (self.now + timedelta(hours=2)).isoformat()  # R6: the attended session's hard end
        self.fence = self.hostdir / p.FENCE_DIR / 'FENCE'  # a locator only: the writer's first admit makes `hass-fence`
        self.cfg['fenceFile'] = str(self.fence)  # R6 / 698-R3: the writer's own create-only marker namespace, never the STOP
        held = mock.patch.object(p, 'HELD_CARD_READY', True)  # offline stand-in for R6b so the readers can be exercised
        held.start()
        self.addCleanup(held.stop)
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

    # What the conversation's yes handler writes: the draft row G was shown (proposed, coded) and, on G's reply, an approvals
    # row (with the hash of the challenge the reply carried) and the draft moved to approved, committed before editor.apply.
    def offer(self, draft, chat=CHAT):
        self.n += 1
        code = f'c{self.n:03d}'
        self.db.execute("INSERT INTO drafts(change_id, code, state, draft_hash, base, ops_json, summary, sender, chat, created_at)"
                        " VALUES (?, ?, 'proposed', ?, '', '[]', 'fixture hours', ?, ?, ?)",
                        (draft['change_id'], code, draft['draft_hash'], OWNER, chat, self.now.isoformat()))
        self.db.commit()
        return code

    def admit(self, ref, minutes=3, deliver=True):
        """The operator's arming (admit puts the writer's FENCE down, then R6 `open` lifts only the FENCE and only then queues
        the card; STOP is absent and never touched); the worker then delivers the card (its receipt)."""
        out = self.live.admit(ref, minutes)
        if out['result'] == 'ok':
            opened = self.live.open_window((self.now + timedelta(minutes=30)).isoformat())
            if opened['result'] != 'ok': out = opened
        if out['result'] == 'ok' and deliver: self.deliver()
        return out

    def held_rows(self):
        """Private challenge rows of this conversation (the table exists only after the first opening)."""
        try: return self.db.execute('SELECT id, generation, chat, code, challenge, state, delivered_at FROM held_challenges ORDER BY id').fetchall()
        except sqlite3.OperationalError: return []

    def card(self):
        """The one private row of the current generation, in the old card's shape: the text pickup_held would hand off,
        `sent_at` = its delivery receipt (None until record_delivery). Never an outbox row (R6b)."""
        fact = self.admission()
        row = self.db.execute('SELECT id, chat, code, challenge, delivered_at FROM held_challenges WHERE id = ?', (fact['card'],)).fetchone()
        text = f"To put this one change on the website ({fact.get('summary') or 'the waiting change'}), reply exactly: yes {row[2]} {row[3]}"
        return dict(id=row[0], chat=row[1], text=text, sent_at=row[4])

    def deliver(self):
        """The worker's delivery: the real guarded pickup (one handoff) then the transport's receipt (record_delivery under the
        admission lock). A generation pickup refuses (closed/revoked) gets the receipt forced onto its row instead, as the old
        fixture forced `outbox.sent_at`: the tests then show that even a delivered challenge of a closed generation reserves
        nothing."""
        from hass import held_challenge as held
        self.now += timedelta(seconds=1)
        fact = self.admission()
        binding = held.Binding(*(fact[k] for k in held.Binding._fields))
        texts = []
        out = self.live.pickup_held(fact['generation'], lambda chat, text: texts.append((chat, text)))
        self.now += timedelta(seconds=1)
        if out == {'result': 'handed-off'}:
            self.assertEqual(texts, [(binding.chat, self.card()['text'])])
            with self.live._admit_lock(): self.assertTrue(held.record_delivery(self.db, fact['card'], binding, self.now))
        else:
            self.assertEqual(texts, [])
            self.db.execute("UPDATE held_challenges SET state='delivered', delivered_at=? WHERE id=?", (self.now.isoformat(), fact['card']))
            self.db.commit()
        self.challenge = self.card()['text'].rsplit(' ', 1)[1]

    def arm(self, draft, minutes=3, chat=CHAT):
        self.last_code = self.offer(draft, chat)
        out = self.admit(self.last_code, minutes)
        self.assertEqual(out['result'], 'ok', out)
        return out

    def yes(self, draft, chat=CHAT, at=None, draft_hash=None, sent=None, named=None, sender=OWNER, provider=None, challenge=None):
        """G's reply as the conversation records it: sender, chat, message id, the code it named, the message's own send time
        (audit only) and the hash of the challenge it carried (default: this generation's; '' = none)."""
        if at is None: self.now += timedelta(seconds=1)  # G answers after the card arrived, never at the same instant
        when = at or self.now
        token = getattr(self, 'challenge', None) if challenge is None else challenge
        self.db.execute("INSERT INTO approvals(sender, chat, provider_id, change_id, draft_hash, base, expires_at, approved_at, sent_at,"
                        " named, proof) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?)",
                        (sender, chat, provider or f'p{self.n}-{self.now.isoformat()}', draft['change_id'],
                         draft_hash or draft['draft_hash'], (self.now + timedelta(minutes=10)).isoformat(), when.isoformat(),
                         (sent or when).isoformat(), getattr(self, 'last_code', None) if named is None else named or None,
                         p.sha(token.encode()) if token else None))
        self.db.execute("UPDATE drafts SET state = 'approved' WHERE change_id = ? AND chat = ?", (draft['change_id'], chat))
        self.db.commit()
        return self.live.apply(draft['change_id'], draft['draft_hash'], chat=chat)

    def admission(self): return json.loads(self.admit_path.read_text())

    def ns_identity(self):
        st = os.stat(self.fence.parent)
        return [st.st_dev, st.st_ino]

    def phase(self):
        """The current generation's physical phase in its bound namespace ('armed', 'open', 'closed' or None)."""
        return self.live._phase(self.admission())

    def marker(self, kind, fact=None):
        return self.fence.parent / f"{kind}.{(fact or self.admission())['generation']}"

    def entries(self, folder=None):
        """Every entry of a namespace folder with its inode, bytes, mode and link count: what must survive untouched."""
        folder = folder or self.fence.parent
        out = {}
        for name in sorted(os.listdir(folder)):
            st = os.lstat(folder / name)
            data = (folder / name).read_bytes() if stat.S_ISREG(st.st_mode) else os.readlink(folder / name)
            out[name] = (st.st_ino, data, stat.S_IMODE(st.st_mode), st.st_nlink)
        return out

    def assert_nothing_sent(self, before, pushes=0):
        self.assertEqual((self.push_calls, self.remote_head(), git(self.decoy, 'rev-parse', '--all')), (pushes, before, ''))

    def assert_not_published(self, step):
        self.assertEqual((self.entry()['state'], self.entry()['step']), ('not-published', step))
        self.assertEqual(git(self.site, 'rev-parse', 'HEAD'), self.site_before)

    def reset_yes(self):
        self.db.execute("DELETE FROM approvals"); self.db.execute("UPDATE drafts SET state = 'proposed'"); self.db.commit()

    def test_arming_and_revoking_leave_an_independent_stop_in_place(self):
        # The helper for successful sessions models the operator lifting a hold.
        # A writer must never perform that step itself, even on cancellation.
        code = self.offer(self.draft())
        stop = Path(str(self.cfg['stopFile']))
        with stop.open('xb') as original:
            original.write(b'independent emergency stop\n')
            original.flush()
            before = self.remote_head()
            for action in (lambda: self.live.admit(code, 3), self.live.unadmit):
                self.assertEqual(action()['result'], 'ok')
                self.assertTrue(os.path.samestat(os.fstat(original.fileno()), stop.stat()))
                self.assertEqual(stop.read_bytes(), b'independent emergency stop\n')
                self.assert_nothing_sent(before)

    def test_1_only_gs_reply_with_this_generations_challenge_publishes_and_only_once(self):
        listing, before = self.draft(), self.remote_head()
        self.assertEqual(self.admit(listing['change_id']), {'result': 'refused', 'reason': 'bare-id'})
        self.assert_refused_unchanged(listing)  # nothing armed: refused
        armed = self.arm(listing)
        self.assert_refused_unchanged(listing)  # a direct editor call (the stock queue's form): no chat, no reply
        self.assertEqual(self.yes(listing, challenge='')['result'], 'refused')  # G's coded yes without the challenge
        self.reset_yes()
        self.assertEqual(self.yes(listing, chat=GROUP)['result'], 'refused')  # not an owner chat
        self.assertEqual(self.yes(listing, draft_hash='0' * 64)['result'], 'refused')  # a reply for another version of it
        self.assert_nothing_sent(before)
        self.reset_yes()
        self.assertEqual(self.admission()['state'], 'armed')
        self.assertEqual(self.yes(listing)['result'], 'applied')
        self.assertEqual(self.push_calls, 1)
        self.assertEqual(git(self.bare, 'log', '-1', '--format=%s'), 'hass live: ' + listing['change_id'] + f" ({listing['change_id'][-4:]})")
        fact = self.admission()
        self.assertEqual((fact['state'], fact['generation'], fact['site_commit'], fact['session']),
                         ('spent', armed['generation'], self.remote_head(), [listing['change_id']]))
        self.assertEqual(self.entry()['state'], 'pushed')  # read back exactly by ls-remote in the launch's own context
        self.settle()
        self.assertEqual(self.entry()['state'], 'live')  # ... and then the served bytes
        self.assertEqual(self.live.apply(listing['change_id'], listing['draft_hash'], chat=CHAT)['result'], 'refused')  # replay
        self.assertEqual(self.push_calls, 1)

    def test_2_a_competing_yes_neither_publishes_nor_spends_the_admission(self):
        listing, other = self.draft(), self.draft(['Fixture other hours'])
        self.arm(listing)
        self.offer(other)
        before = self.remote_head()
        self.assertEqual(self.yes(other)['result'], 'refused')  # G's genuine reply, even with the challenge, for another change
        self.assertEqual(self.admission()['state'], 'armed')
        self.assert_nothing_sent(before)
        for _ in range(2):  # two challenge rows for the admitted change (should never happen): ambiguous, refused
            self.now += timedelta(seconds=1)
            self.db.execute("INSERT INTO approvals(sender, chat, provider_id, change_id, draft_hash, base, expires_at, approved_at,"
                            " named, proof) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?)",
                            (OWNER, CHAT, f'dup-{_}', listing['change_id'], listing['draft_hash'],
                             (self.now + timedelta(minutes=10)).isoformat(), self.now.isoformat(), self.last_code, p.sha(self.challenge.encode())))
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
                self.assertEqual(self.yes(d)['result'], 'applied')  # the writer took the reply; the site remote did not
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
        self.push_calls = 0
        earlier = self.draft(['Earlier fixture hours'])
        self.assertEqual(self.apply(earlier)['result'], 'applied'); self.settle()  # unattended: a live change revert-last could take back
        self.live.cfg['admitFile'] = str(self.admit_path)
        self.now += timedelta(seconds=61)
        unrelated, before, pushes = self.draft(), self.remote_head(), self.push_calls
        self.arm(unrelated)
        refused = {'result': 'refused', 'reason': 'attended-session'}
        for args in (('baseline',), ('baseline', None, 'anything'), ('retry', earlier['change_id']), ('revert-last',)):
            with self.subTest(args=args): self.assertEqual(self.live.operate(*args), refused)
        self.assertEqual(self.live.revert_last()['result'], 'refused')  # called directly: no chat reply behind it
        self.assertEqual(self.apply(unrelated)['result'], 'refused')  # the stock queue's live.apply(cid, hash): no reply
        self.assert_nothing_sent(before, pushes)
        self.assertEqual(self.admission()['state'], 'armed')  # the unrelated admission is untouched
        cap = self.live.capability()
        self.assertEqual((cap['attended'], cap['stopped'], cap['pushAttempts'], cap['admission']['state'], cap['admission']['cardQueued']),
                         (True, False, 1, 'armed', True))
        self.assertEqual(cap['launch'], {'url': p.LAUNCH_URL, 'ref': 'refs/heads/main'})
        self.assertNotIn(self.challenge, json.dumps(cap))
        self.assertEqual(self.live.operate('status')['result'], 'ok')
        self.live.cfg.pop('admitFile')  # control: outside an attended session the operator commands still run
        self.assertEqual(self.live.operate('baseline')['result'], 'preview')
        self.assertEqual(self.live.capability()['attended'], False)

    def test_6_uncertain_readback_and_a_crash_after_spend_never_send_twice(self):
        d, before = self.draft(), self.remote_head()
        self.arm(d)
        self.ssh_mode.write_text('lose-readback')  # the endpoint took the push; its ls-remote answer is lost
        self.assertEqual(self.yes(d)['result'], 'applied')
        self.assertEqual((self.entry()['state'], self.push_calls), ('unknown', 1))
        self.assertEqual(self.live.apply(d['change_id'], d['draft_hash'], chat=CHAT)['result'], 'refused')  # the reply replayed
        self.assertEqual(self.live.operate('retry', d['change_id']), {'result': 'refused', 'reason': 'attended-session'})
        self.restart()
        self.assertEqual(self.entry()['state'], 'unknown')  # read-only reconciliation, still blind: held, never resent
        self.ssh_mode.write_text('ok')
        self.now += timedelta(minutes=11)
        self.restart()
        self.assertEqual(self.push_calls, 1)
        self.assertIn(self.entry()['state'], r.LANDED)  # settled from the exact ref + served bytes, never by sending again
        # A crash after spend, at launch: the restarted engine holds no reservation and sends nothing.
        self.now += timedelta(seconds=61)
        e, head = self.draft(['Fixture crash hours']), self.remote_head()
        self.arm(e)
        real = subprocess.run
        def crash(argv, *a, **kw):
            if 'push' in argv and '--porcelain' in argv: raise KeyboardInterrupt  # the process dies at launch, after the spend
            return real(argv, *a, **kw)
        with mock.patch.object(p.subprocess, 'run', side_effect=crash), self.assertRaises(KeyboardInterrupt): self.yes(e)
        self.assertEqual(self.admission()['state'], 'spent')
        self.live = self.open()
        self.live.pipeline({**self.entry(), 'state': 'applied'})
        self.assertEqual((self.remote_head(), self.push_calls), (head, 1))
        self.assertEqual(self.live.apply(e['change_id'], e['draft_hash'], chat=CHAT)['result'], 'refused')

    def test_attended_connect_refused_is_one_attempt(self):
        d, before = self.draft(), self.remote_head()
        self.arm(d)
        self.ssh_mode.write_text('refuse-push')
        self.yes(d)
        self.assertEqual((self.entry()['step'], self.push_calls, self.remote_head()), ('connect', 1, before))

    def test_a_receipt_bound_undo_needs_its_own_challenge_and_this_sessions_listing(self):
        listing = self.draft()
        self.arm(listing)
        first = self.challenge
        self.assertEqual(self.yes(listing)['result'], 'applied'); self.settle()
        undo = editor.prepare(_req(('history.revert', {'changeId': listing['change_id']})), state=self.repo.state, registry=self.live.registry)['draft']
        self.now += timedelta(seconds=61)
        pushes = self.push_calls
        self.offer(undo)
        self.assertEqual(self.yes(undo)['result'], 'refused')  # G's reply alone (the listing's old challenge): the undo was not armed
        self.db.execute("DELETE FROM approvals WHERE change_id = ?", (undo['change_id'],))
        self.db.execute("UPDATE drafts SET state = 'expired' WHERE change_id = ?", (undo['change_id'],)); self.db.commit()
        self.arm(undo)
        self.assertNotEqual(self.challenge, first)
        self.assertEqual(self.yes(undo, challenge=first)['result'], 'refused')  # the listing's challenge cannot buy the undo
        self.reset_yes()
        self.assertEqual(self.push_calls, pushes)
        self.assertEqual(self.yes(undo)['result'], 'applied')
        self.assertEqual((self.entry()['kind'], self.entry()['orig'], self.push_calls), ('undo', listing['change_id'], pushes + 1))

    def test_an_undo_of_a_change_outside_this_session_is_not_armed(self):
        self.live.cfg.pop('admitFile')
        earlier = self.draft(['Earlier fixture hours'])
        self.assertEqual(self.apply(earlier)['result'], 'applied'); self.settle()  # went live, but not in this attended session
        self.live.cfg['admitFile'] = str(self.admit_path)
        undo = editor.prepare(_req(('history.revert', {'changeId': earlier['change_id']})), state=self.repo.state, registry=self.live.registry)['draft']
        self.assertEqual(self.admit(self.offer(undo)), {'result': 'refused', 'reason': 'undo-not-this-session'})
        self.assertFalse(self.admit_path.exists())

    def test_unknown_record_presence_never_arms_a_replacement(self):
        import errno
        self.arm(self.draft())
        other = self.offer(self.draft(['Other fixture hours']))
        os.chmod(self.admit_path, 0o644)  # existing but not a valid private record
        original = self.admit_path.read_bytes()
        markers = set((self.hostdir / p.FENCE_DIR).iterdir())
        lstat = os.lstat
        faulted = []

        def read_stat(path, *args, **kwargs):
            if not faulted and path == str(self.admit_path):
                faulted.append(path)
                raise OSError(errno.EIO, 'fixture read fault')
            return lstat(path, *args, **kwargs)

        with mock.patch.object(os, 'lstat', side_effect=read_stat):
            result = self.admit(other)
        self.assertEqual(faulted, [str(self.admit_path)])
        self.assertEqual(result, {'result': 'refused', 'reason': 'admission'})
        self.assertEqual(self.admit_path.read_bytes(), original)
        self.assertEqual(set((self.hostdir / p.FENCE_DIR).iterdir()), markers)

    def test_admit_refuses_malformed_records_unknown_refs_and_an_open_release(self):
        d = self.draft()
        self.assertEqual(self.admit('ZZZZ'), {'result': 'not-found'})
        for minutes in (0, p.ADMIT_MAX_MINUTES + 1, '3'):
            self.assertEqual(self.admit(self.offer(d), minutes), {'result': 'refused', 'reason': 'minutes'})
        self.arm(d)
        good = self.admission()
        rows = [dict(good, expires=(self.now + timedelta(minutes=p.ADMIT_MAX_MINUTES + 1)).isoformat()), dict(good, state='weird'),
                {k: v for k, v in good.items() if k != 'generation'}, dict(good, expires='2026-01-01T00:00:00'),
                dict(good, challenge_sha='0' * 63), {k: v for k, v in good.items() if k != 'launch'}, dict(good, card='1')]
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
        self.assertEqual(self.admit(self.offer(d))['result'], 'refused')  # already released
        open_cfg = dict(self.cfg); open_cfg.pop('admitFile')
        self.assertEqual(p.LiveEditor(self.repo.state, open_cfg, self.hostdir).admit('c001'), {'result': 'refused', 'reason': 'no-admit-file'})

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
            with self.subTest(ref=ref): self.assertEqual(self.admit(ref), {'result': 'not-found'})
        card('job-ok', 1, 1)
        self.assertEqual(self.admit('job-ok-1')['change_id'], listing['change_id'])
        self.assertIn('listing card job-ok-1', self.card()['text'])
        self.assertTrue(self.card()['text'].endswith(f'yes job-ok-1 {self.challenge}'))
        self.last_code = 'job-ok-1'
        self.assert_refused_unchanged(listing)  # armed is not a yes
        # G's reply on the card: the conversation writes the draft row (approved) and the approvals row, then applies.
        self.offer(listing)
        self.assertEqual(self.yes(listing)['result'], 'applied')
        self.assertEqual((self.push_calls, self.admission()['state']), (1, 'spent'))
        self.assertNotEqual(self.remote_head(), before)

    def test_7_a_reply_queued_before_the_card_or_without_its_challenge_never_reserves(self):
        # R4 table row 1: provider time is audit data, not authority; only the challenge shown on the card sent after arming counts.
        listing, before = self.draft(), self.remote_head()
        self.arm(listing)
        delivered = journal_instant(self.card()['sent_at'])
        self.now += timedelta(seconds=20)
        cases = {
            'queued-before-arming-delivered-now': dict(challenge='', sent=delivered - timedelta(minutes=5)),
            'provider-clock-ahead-inside-the-old-window': dict(challenge='', sent=delivered + timedelta(seconds=10)),
            'processed-before-the-card-went-out': dict(at=delivered - timedelta(milliseconds=1)),
            'wrong-challenge': dict(challenge='0' * 32),
            'bare-yes': dict(named=''),
            'other-code': dict(named='zzzz'),
            'stale-version': dict(named='job-x-2'),
            'not-the-owner': dict(sender='+155****0000'),
            'wrong-chat': dict(chat=GROUP),
        }
        for name, kw in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self.yes(listing, **kw)['result'], 'refused')
                self.assert_nothing_sent(before)
                self.assertEqual(self.admission()['state'], 'armed')
                self.reset_yes()
        # The old generation's challenge after a re-arm: the new card carries a new one.
        old = self.challenge
        self.db.execute("UPDATE drafts SET state = 'expired'"); self.db.commit()
        self.arm(listing)
        self.assertEqual(self.yes(listing, challenge=old)['result'], 'refused')
        self.reset_yes()
        # A message id that already carries another approval (a redelivered or replayed reply) is not a fresh reply.
        other = self.draft(['Fixture replay hours'])
        self.yes(other, provider='p-replayed', named=self.offer(other))  # that reply was for another change (not armed: refused)
        self.assertEqual(self.yes(listing, provider='p-replayed')['result'], 'refused')
        self.assert_nothing_sent(before)
        self.reset_yes()
        sent = self.now + timedelta(hours=3)  # control: any provider send time at all; the challenge is the authority
        self.assertEqual(self.yes(listing, sent=sent)['result'], 'applied')
        self.assertEqual((self.push_calls, self.admission()['state']), (1, 'spent'))

    def test_8_no_card_receipt_no_reservation_and_the_challenge_stays_out_of_the_records(self):
        d, before = self.draft(), self.remote_head()
        code = self.last_code = self.offer(d)
        out = self.admit(code, deliver=False)
        self.assertEqual(out['result'], 'ok')
        fact, card = self.admission(), self.card()
        challenge = card['text'].rsplit(' ', 1)[1]
        self.assertRegex(challenge, r'^[0-9a-f]{32}$')
        self.assertEqual((card['chat'], card['sent_at'], fact['challenge_sha']), (CHAT, None, p.sha(challenge.encode())))
        for record in (json.dumps(out), self.admit_path.read_text(), *(f.read_text() for f in self.live.books.directory.iterdir())):
            self.assertNotIn(challenge, record)
        self.challenge = challenge
        self.assertEqual(self.yes(d)['result'], 'refused')  # the right challenge, but the card was never delivered: no receipt
        self.assert_nothing_sent(before)
        self.reset_yes()
        # A card that cannot be queued leaves an armed record with no card: nothing can reserve it.
        with mock.patch.object(p.LiveEditor, '_queue_held', return_value=None):
            self.assertEqual(self.admit(self.offer(d), deliver=False), {'result': 'refused', 'reason': 'card', 'closed': True})
        self.assertEqual((self.admission()['state'], self.phase()), ('revoked', 'closed'))
        self.assertIsNone(self.admission()['card'])
        self.assertEqual(self.yes(d)['result'], 'refused')
        self.assert_nothing_sent(before)

    def test_9_the_launch_reaches_only_the_fixed_endpoint_whatever_the_ambient_git_and_ssh_say(self):
        # R4 table row 2: pause after the checks (the durable pushing write), then point every ambient input at the decoy.
        d, before = self.draft(), self.remote_head()
        self.arm(d)
        home = self.root / 'ambient-home'
        (home / '.ssh').mkdir(parents=True)
        decoy_url = f'ssh://git@{p.LAUNCH_HOST}:22/Grahammmm/other.git'
        (home / '.gitconfig').write_text(f'[url "{decoy_url}"]\n\tinsteadOf = {p.LAUNCH_URL}\n\tpushInsteadOf = {p.LAUNCH_URL}\n'
                                         f'[url "ssh://git@decoy.example:22/"]\n\tinsteadOf = ssh://git@github.com:22/\n')
        (home / '.ssh' / 'config').write_text('Host github.com\n  HostName decoy.example\n  Port 22\n')
        def turn_everything():
            git(self.site, 'remote', 'set-url', '--push', 'origin', str(self.decoy))
            git(self.site, 'config', f'url.{decoy_url}.pushInsteadOf', p.LAUNCH_URL)
        self.on_pushing = turn_everything
        ambient = {'HOME': str(home), 'GIT_CONFIG_GLOBAL': str(home / '.gitconfig'), 'GIT_SSH_COMMAND': 'ssh -F ' + str(home / '.ssh' / 'config'),
                   'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': f'url.{decoy_url}.insteadOf', 'GIT_CONFIG_VALUE_0': p.LAUNCH_URL,
                   'GIT_CONFIG_PARAMETERS': f"'url.{decoy_url}.insteadof'='{p.LAUNCH_URL}'"}
        with mock.patch.dict(os.environ, ambient):
            self.assertEqual(self.yes(d)['result'], 'applied')
        self.on_pushing = None
        self.assertEqual(git(self.decoy, 'rev-parse', '--all'), '')  # zero decoy writes ...
        calls = [c for c in map(json.loads, self.ssh_log.read_text().splitlines())]
        self.assertEqual({(c['user'], c['host'], c['port'], c['path']) for c in calls},
                         {(p.LAUNCH_USER, p.LAUNCH_HOST, '22', p.LAUNCH_PATH)})  # ... and zero decoy contacts
        self.assertEqual(self.push_calls, 1)
        self.assertEqual(self.remote_head(), self.entry()['site_commit'])
        self.assertEqual(git(self.bare, 'for-each-ref', '--format=%(refname)'), 'refs/heads/main')  # one ref, no extra
        push = self.ssh_calls()[0]
        for option in ('-F /dev/null', '-o StrictHostKeyChecking=yes', '-o IdentitiesOnly=yes', '-o IdentityAgent=none',
                       '-o ControlPath=none', '-o ProxyCommand=none', '-o BatchMode=yes'):
            self.assertIn(option, push['opts'])
        key = next(o.split('=', 1)[1] for o in push['opts'] if o.startswith('-o IdentityFile='))
        self.assertTrue(key.startswith(str(self.hostdir / 'gate') + '/'))  # the launch folder's own link ...
        self.assertEqual(push['ident_ino'], self.identity.stat().st_ino)  # ... to the configured identity's inode
        self.assertEqual(push['known'], f'{p.LAUNCH_HOST} {p.LAUNCH_HOST_KEY}\n')  # only the pinned host key
        # The fixture tells the receivers apart: a direct push to the other repo on the same host does reach the decoy.
        env = {**p.LAUNCH_ENV, 'HOME': str(home), 'GIT_SSH_COMMAND': p.TRUSTED_SSH, 'GIT_SSH_VARIANT': 'ssh'}
        subprocess.run(['git', '-C', str(self.site), 'push', '-q', decoy_url, 'HEAD:refs/heads/main'], env=env, check=True, capture_output=True)
        self.assertEqual(git(self.decoy, 'rev-parse', 'main'), self.remote_head())

    def test_10_launch_inputs_are_bound_at_arming_and_the_commit_is_verified_in_the_gate(self):
        for i, how in enumerate(('identity-replaced', 'identity-readable', 'ssh-writable', 'checkout-moved')):
            with self.subTest(how=how):
                if i: self.setUp()
                d, before = self.draft([f'Fixture {how} hours']), self.remote_head()
                self.arm(d)
                if how == 'identity-replaced':
                    def change():
                        self.identity.unlink(); self.identity.write_text('another key\n'); self.identity.chmod(0o600)
                elif how == 'identity-readable': change = lambda: self.identity.chmod(0o644)  # noqa: E731
                elif how == 'ssh-writable':
                    change = lambda: os.chmod(p.TRUSTED_SSH, 0o777)  # noqa: E731
                else:  # the checkout's HEAD is not the commit the release built and journaled
                    def change():
                        git(self.site, 'commit', '-q', '--amend', '-m', 'someone else')
                self.on_pushing = change
                self.assertEqual(self.yes(d)['result'], 'applied')
                self.on_pushing = None
                self.assertEqual((self.entry()['state'], self.entry()['step']), ('not-published', 'not-admitted'))
                self.assert_nothing_sent(before)
                if how == 'identity-readable':
                    self.live.books.write(self.entry(), 'closed')  # G checked the not-published release
                    self.assertEqual(self.admit(self.offer(self.draft(['Fixture next hours']))), {'result': 'refused', 'reason': 'launch'})
                if how == 'ssh-writable': self.assertEqual(self.live.capability()['launch'], 'refused')

    def test_11_ssh_opens_the_identity_proved_at_arming_even_if_the_path_is_replaced_after_the_last_check(self):
        d, proved = self.draft(), self.identity.stat().st_ino
        self.arm(d)
        real = self.live.stop_present
        def swap():  # STOP is read last of all storage in the guard, right before the push: the last moment the path could change
            if self.admission()['state'] == 'spent' and self.identity.stat().st_ino == proved:
                self.identity.unlink(); self.identity.write_text('another key\n'); self.identity.chmod(0o600)
            return real()
        self.live.stop_present = swap
        self.assertEqual(self.yes(d)['result'], 'applied')
        self.assertNotEqual(self.identity.stat().st_ino, proved)  # the configured path now names another file ...
        self.assertEqual([c['ident_ino'] for c in self.ssh_calls()], [proved])  # ... and ssh still opened the proved one
        self.assertEqual(self.remote_head(), self.entry()['site_commit'])
        # A link that cannot be proved (the configured file is not the one bound at arming) refuses before anything is sent.
        inputs = self.live.launch_inputs()
        with self.assertRaises(OSError), self.live._launch_context({**inputs, 'identity_id': [0, 0, 0, 0]}): pass

    def test_12_the_attended_preflight_never_reaches_the_network_through_the_checkouts_git(self):
        d, before = self.draft(), self.remote_head()
        self.arm(d)
        git(self.site, 'remote', 'set-url', 'origin', str(self.decoy))  # a mutable origin pointed at the decoy
        seen, real = [], self.live.git_runner
        self.live.git_runner = lambda cwd, *args: (seen.append(args[0]), real(cwd, *args))[1]
        self.assertEqual(self.yes(d)['result'], 'applied')
        self.settle()
        self.assertEqual(self.entry()['state'], 'live')
        self.assertFalse({'fetch', 'ls-remote', 'push', 'pull', 'remote'} & set(seen), seen)  # local checkout commands only
        self.assertEqual({c['path'] for c in map(json.loads, self.ssh_log.read_text().splitlines())}, {p.LAUNCH_PATH})
        self.assertIn('git-upload-pack', {c['service'] for c in map(json.loads, self.ssh_log.read_text().splitlines())})
        self.assertEqual(git(self.decoy, 'rev-parse', '--all'), '')
        self.assertNotEqual(self.remote_head(), before)

    def test_13_a_rollback_after_the_preflight_is_never_fast_forwarded_away(self):
        first = self.draft()
        self.arm(first)
        self.assertEqual(self.yes(first)['result'], 'applied'); self.settle()
        rolled_back, s1 = self.site_before, self.remote_head()  # the seed, an ancestor of the live head
        self.now += timedelta(seconds=61)
        d = self.draft(['Fixture second hours'])
        self.arm(d)
        self.assertEqual(self.entry()['site_commit'], s1)
        self.on_pushing = lambda: git(self.bare, 'update-ref', 'refs/heads/main', rolled_back, s1)  # someone rolls the site back
        self.assertEqual(self.yes(d)['result'], 'applied')
        self.on_pushing = None
        self.assertEqual(self.push_calls, 2)  # the endpoint was contacted once for this change ...
        self.assertEqual(self.remote_head(), rolled_back)  # ... and refused the update: the rollback stands
        self.assertEqual(self.entry()['state'], 'unknown')  # held for G, never retried
        self.settle()
        self.assertEqual((self.entry()['state'], self.remote_head(), self.push_calls), ('unknown', rolled_back, 2))
        self.assertEqual(git(self.decoy, 'rev-parse', '--all'), '')

    def test_14_an_enclosing_repository_never_steers_the_preflight_reconciliation_or_push(self):
        # The host folder (and so every launch folder under gate/) sits inside a repository whose local config rewrites the
        # fixed endpoint to the decoy; only explicit discovery of that repo would apply it.
        d, before = self.draft(), self.remote_head()
        decoy_url = f'ssh://git@{p.LAUNCH_HOST}:22/Grahammmm/other.git'
        git(self.root, 'init', '-q', str(self.hostdir))
        git(self.hostdir, 'config', f'url.{decoy_url}.insteadOf', p.LAUNCH_URL)
        git(self.hostdir, 'config', f'url.{decoy_url}.pushInsteadOf', p.LAUNCH_URL)
        self.arm(d)
        self.assertEqual(self.yes(d)['result'], 'applied')
        self.settle()
        self.assertEqual(self.entry()['state'], 'live')
        calls = [c for c in map(json.loads, self.ssh_log.read_text().splitlines())]
        self.assertEqual({c['path'] for c in calls}, {p.LAUNCH_PATH})  # preflight, push, readback, reconcile: fixed endpoint
        self.assertTrue({'git-upload-pack', 'git-receive-pack'} <= {c['service'] for c in calls})
        self.assertEqual((self.push_calls, git(self.decoy, 'rev-parse', '--all')), (1, ''))
        self.assertNotEqual(self.remote_head(), before)

    def test_15_a_changed_gate_repo_config_refuses_before_anything_is_sent(self):
        d, before = self.draft(), self.remote_head()
        self.arm(d)
        real = p.journal.atomic
        def tamper(path, value):  # right after the spend is written: the gate repo's config gains a rewrite to the decoy
            out = real(path, value)
            if isinstance(value, dict) and value.get('state') == 'spent':
                for folder in (self.hostdir / 'gate').iterdir():
                    cfg = folder / 'gate.git' / 'config'
                    if cfg.exists(): cfg.write_text(cfg.read_text() + f'[url "{self.decoy}"]\n\tpushInsteadOf = {p.LAUNCH_URL}\n')
            return out
        with mock.patch.object(p.journal, 'atomic', tamper):
            self.assertEqual(self.yes(d)['result'], 'applied')
        self.assert_not_published('not-admitted')
        self.assert_nothing_sent(before)
        self.assertEqual(self.admission()['state'], 'spent')  # spent, never re-armed
        # No private repo can be made: the read-only preflight refuses with nothing sent.
        with mock.patch.object(p.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'git')), \
                self.assertRaises(OSError), self.live._launch_context(self.live.launch_inputs()): pass
        self.assertEqual(self.push_calls, 0)

    def cross_during_config_read(self, how, step):
        # The checker's launch-order case (#690 third return): the per-command gate-config read can take time after the spend.
        # STOP or the deadline landing during that read must still stop the push: the guard runs after it, right before git.
        config_read = Path.read_bytes
        d, before = self.draft(), self.remote_head()
        expiry = journal_instant(self.arm(d, minutes=1)['expires'])
        hit = []
        def slow_config(path):
            if path.name == 'config' and path.parent.name == 'gate.git' and not hit and self.admission()['state'] == 'spent':
                hit.append(path)
                if how == 'expiry': self.now = expiry
                else: Path(self.cfg['stopFile']).touch()
            return config_read(path)
        with mock.patch.object(Path, 'read_bytes', slow_config):
            self.assertEqual(self.yes(d)['result'], 'applied')
        self.assertTrue(hit, 'the gate config read after the spend was not exercised')
        self.assertEqual(self.entry()['state'], 'not-published')  # never pushed (a published entry has no step)
        self.assert_not_published(step)
        self.assert_nothing_sent(before)
        self.assertEqual(self.admission()['state'], 'spent')  # spent, never re-armed

    def test_16_the_deadline_passing_during_the_gate_config_read_stops_the_push(self):
        self.cross_during_config_read('expiry', 'not-admitted')

    def test_17_stop_during_the_gate_config_read_stops_the_push(self):
        self.cross_during_config_read('stop', 'stopped')

    def test_real_opening_claim_needs_its_own_delivery_receipt(self):
        # A private pickup transfers the card once. Only its own recorded delivery,
        # not a claim or a receipt for the same ordinary outbox id, admits a reply.
        d = self.draft()
        self.last_code = self.offer(d)
        self.assertEqual(self.admit(self.last_code, deliver=False)['result'], 'ok')
        fact = self.admission()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)
        handoffs = []
        self.assertEqual(self.live.pickup_held(fact['generation'], lambda _, text: handoffs.append(text)),
                         {'result': 'handed-off'})
        self.assertEqual(len(handoffs), 1)
        token = handoffs[0].rsplit(' ', 1)[1]
        self.db.execute("INSERT INTO outbox(id, chat, text, attachments, created_at, sent_at) VALUES (?, ?, 'other', '[]', ?, ?)",
                        (fact['card'], fact['chat'], self.now.isoformat(), self.now.isoformat()))
        self.db.commit()
        self.assertEqual(self.yes(d, challenge=token)['result'], 'refused')
        self.assertEqual(self.push_calls, 0)
        self.reset_yes()
        binding = p.held.Binding(*(fact[k] for k in p.held.Binding._fields))
        with self.live._admit_lock():
            self.assertTrue(p.held.record_delivery(self.db, fact['card'], binding, self.now))
        self.assertEqual(self.yes(d, challenge=token)['result'], 'applied')
        self.assertEqual(self.push_calls, 1)

    def prepare_pickup(self):
        # Stand in only for the future R6b opening producer; the pickup itself
        # uses real lock, journal, W, storage and independent connections.
        from hass import held_challenge as held
        code = self.offer(self.draft())
        self.assertEqual(self.live.admit(code)['result'], 'ok')
        f = self.admission()
        binding = held.Binding(*(f[k] for k in held.Binding._fields))
        self.assertTrue(self.live._create_marker(f['fence_dir'], 'OPEN', f['generation']))
        token = 'e' * 32
        row = held.enqueue(self.db, binding, token, self.now)
        fact = dict(f, opened_at=self.now.isoformat(), cutoff=(self.now + timedelta(minutes=1)).isoformat(),
                    challenge_sha=p.sha(token.encode()), card=row, queue_done_at=self.now.isoformat())
        p.journal.atomic(self.admit_path, fact)
        return fact, row, binding, token

    def test_pickup_consumes_exactly_once_but_never_certifies_delivery(self):
        from hass import held_challenge as held
        fact, row, binding, token = self.prepare_pickup()
        sink = mock.Mock()
        self.assertEqual(self.live.pickup_held('0' * 32, sink)['result'], 'refused')
        self.assertEqual(self.live.pickup_held(binding.generation, sink)['result'], 'handed-off')
        sink.assert_called_once_with(binding.chat, f"To put this one change on the website ({fact['summary']}), reply exactly: yes {binding.code} {token}")
        self.assertIsNone(held.delivered(self.db, row, binding))
        self.assertEqual(self.open().pickup_held(binding.generation, sink)['result'], 'refused')
        # A repeated poll must neither resend nor destroy the first handoff's pending ack.
        self.assertIsNone(held.delivered(self.db, row, binding))
        with self.live._admit_lock():
            self.assertTrue(held.record_delivery(self.db, row, binding, self.now))
        self.assertEqual(self.admission()['state'], 'armed')
        self.assertEqual(self.open().pickup_held(binding.generation, sink)['reason'], 'already-delivered')
        self.assertEqual(sink.call_count, 1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)

    def check_consumed_pickup_veto(self, veto):
        from hass import held_challenge as held
        fact, row, binding, _ = self.prepare_pickup()
        sink = mock.Mock()
        self.assertEqual(self.live.pickup_held(binding.generation, sink)['result'], 'handed-off')
        if veto == 'stopped': self.put_stop()
        elif veto == 'cutoff': self.now = journal_instant(fact['cutoff'])
        else: self.assertEqual(self.live.unadmit()['result'], 'ok')
        self.assertEqual(self.open().pickup_held(binding.generation, sink)['reason'], veto)
        self.assertEqual(self.admission()['state'], 'revoked')
        self.assertFalse(held.record_delivery(self.db, row, binding, self.now))
        self.assertEqual(sink.call_count, 1)

    def test_duplicate_pickup_after_stop(self): self.check_consumed_pickup_veto('stopped')
    def test_duplicate_pickup_at_cutoff(self): self.check_consumed_pickup_veto('cutoff')
    def test_duplicate_pickup_after_revocation(self): self.check_consumed_pickup_veto('not-open')

    def test_pickup_stop_during_claim_prevents_any_handoff_even_after_restart(self):
        from hass import held_challenge as held
        fact, row, binding, _ = self.prepare_pickup()
        claim, sink = held.claim, mock.Mock()
        def slow(*args):
            result = claim(*args)
            self.put_stop()
            return result
        with mock.patch.object(held, 'claim', slow):
            out = self.live.pickup_held(binding.generation, sink)
        self.assertEqual(out, {'result': 'refused', 'reason': 'stopped', 'closed': True})
        self.assertEqual(self.db.execute('SELECT state FROM held_challenges WHERE id=?', (row,)).fetchone()[0], 'invalid')
        self.assertEqual(self.open().pickup_held(binding.generation, sink)['result'], 'refused')
        sink.assert_not_called()
        self.assertTrue(self.live.stop_present())

    def test_pickup_requires_committed_interval_and_verified_row_retirement(self):
        from hass import held_challenge as held
        fact, row, binding, _ = self.prepare_pickup()
        # A pre-insert sample cannot attest the commit. A failed tombstone
        # cannot produce a verified close, even if the physical fence closed.
        self.db.execute('UPDATE held_challenges SET created_at=? WHERE id=?',
                        ((self.now + timedelta(seconds=1)).isoformat(), row))
        self.db.commit()
        sink = mock.Mock()
        with mock.patch.object(held, 'invalidate', return_value=False):
            self.assertEqual(self.live.pickup_held(binding.generation, sink),
                             {'result': 'refused', 'reason': 'card-proof', 'closed': False})
        self.assertEqual(self.open().unadmit()['result'], 'refused')
        sink.assert_not_called()

    def test_pickup_cannot_borrow_an_ordinary_message_receipt(self):
        fact, row, binding, token = self.prepare_pickup()
        self.db.execute("INSERT INTO outbox(id, chat, text, attachments, created_at, sent_at) VALUES (?, ?, 'ordinary', '[]', ?, ?)",
                        (row, binding.chat, self.now.isoformat(), self.now.isoformat()))
        self.db.commit()
        draft = {'change_id': binding.change_id, 'draft_hash': binding.draft_hash}
        self.assertEqual(self.yes(draft, named=binding.code, challenge=token)['result'], 'refused')
        self.assertEqual(self.admission()['state'], 'armed')
        self.assertEqual(self.push_calls, 0)

    def test_pickup_refuses_at_cutoff_even_if_generation_has_time_left(self):
        fact, _, binding, _ = self.prepare_pickup()
        self.now = journal_instant(fact['cutoff'])
        sink = mock.Mock()
        self.assertEqual(self.live.pickup_held(binding.generation, sink)['reason'], 'cutoff')
        sink.assert_not_called()

    def test_pickup_uncertain_after_adapter_exception_is_never_replayed(self):
        fact, _, binding, _ = self.prepare_pickup()
        sink = mock.Mock(side_effect=RuntimeError('private adapter error'))
        self.assertEqual(self.live.pickup_held(binding.generation, sink)['result'], 'uncertain')
        self.assertEqual(self.open().pickup_held(binding.generation, sink)['result'], 'refused')
        self.assertEqual(sink.call_count, 1)

    def test_18_a_remote_changing_command_cannot_run_unguarded_or_past_its_guard(self):
        spawned = []
        with self.live._launch_context(self.live.launch_inputs()) as (run, _repo), \
                mock.patch.object(p.subprocess, 'run', side_effect=lambda *a, **k: spawned.append(a)):
            with self.assertRaises(p.LaunchRefused): run('push', p.LAUNCH_URL, 'HEAD:refs/heads/main')
            with self.assertRaises(p.LaunchRefused): run('push', p.LAUNCH_URL, 'HEAD:refs/heads/main', guard=lambda: 'stopped')
        self.assertEqual((spawned, self.push_calls), ([], 0))

    # ---- R6 (DESIGN 697-R6 + 698-R3): create-only generation markers; STOP is emergency-only; order W after every blocking step

    def assert_fenced(self, before, cards=0):
        """Not physically granted (ARMED only, or CLOSED), no card (beyond `cards`) ever queued, nothing sent. R6b: an
        attended challenge never reaches the outbox at all; `cards` counts private rows."""
        self.assertIn(self.phase(), ('armed', 'closed'))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)
        self.assertEqual(len(self.held_rows()), cards)
        self.assert_nothing_sent(before)

    def put_stop(self):
        """The operator's (or a timer's) own STOP, with bytes the writer never wrote: it must survive exactly as put down."""
        stop = Path(self.cfg['stopFile'])
        stop.write_text('operator\n')
        return stop, os.lstat(stop).st_ino

    def assert_stop_untouched(self, stop, ino):
        self.assertEqual((os.lstat(stop).st_ino, stop.read_text()), (ino, 'operator\n'))

    def fresh_namespace(self, name):
        """A new private parent and no admission record: the next admit is a first admission that makes `hass-fence`."""
        parent = self.hostdir / name
        parent.mkdir(mode=0o700)
        self.fence = parent / p.FENCE_DIR / 'FENCE'
        self.live.cfg['fenceFile'] = self.cfg['fenceFile'] = str(self.fence)
        if self.admit_path.exists(): self.admit_path.unlink()
        self.db.execute('DELETE FROM outbox'); self.db.commit()
        if self.held_rows(): self.db.execute('DELETE FROM held_challenges'); self.db.commit()

    def swap_namespace(self, populated):
        """Replace `hass-fence` by another 0700 folder: empty, or holding the very same marker files (moved, so even their
        inodes match): only the folder identity tells them apart."""
        ns = self.fence.parent
        old = ns.parent / 'old-ns'
        os.rename(ns, old)
        ns.mkdir(mode=0o700)
        if populated:
            for leaf in os.listdir(old): os.rename(old / leaf, ns / leaf)
        return old

    def test_first_arm_requires_quiet_parent_and_never_repairs_permissions(self):
        # A successful mkdir alone doesn't prove the fd opened next belongs to that mkdir.
        code = self.offer(self.draft())
        mkdir = os.mkdir
        def noisy_parent(name, mode=0o777, *, dir_fd=None):
            mkdir(name, mode, dir_fd=dir_fd)
            if name == p.FENCE_DIR and dir_fd is not None:
                mkdir('maintenance', 0o700, dir_fd=dir_fd)
        with mock.patch.object(os, 'mkdir', noisy_parent):
            self.assertEqual(self.live.admit(code)['result'], 'refused')
        self.assertEqual(list(self.fence.parent.iterdir()), [])
        self.assertFalse(self.admit_path.exists())

    def test_unproved_close_remains_a_fault_in_a_new_editor(self):
        # A visible veto is not evidence its create and sync succeeded. Never reopen on sight alone.
        code = self.offer(self.draft())
        self.assertEqual(self.live.admit(code)['result'], 'ok')
        generation = self.admission()['generation']
        marker = self.marker('CLOSED')
        marker.touch(mode=0o600)  # visible without this writer's successful close
        self.assertEqual(self.live.unadmit()['result'], 'refused')
        self.assertFalse(self.open().capability()['admission']['closureProved'])
        self.assertEqual(self.open().unadmit()['result'], 'refused')
        self.assertEqual(self.open().admit(code)['result'], 'refused')
        self.assertEqual(self.admission()['generation'], generation)

    def test_new_session_can_arm_without_repairing_an_unproved_close(self):
        code = self.offer(self.draft())
        self.assertEqual(self.live.admit(code)['result'], 'ok')
        self.marker('CLOSED').touch(mode=0o600)
        self.assertEqual(self.live.unadmit()['result'], 'refused')
        old_cfg = self.cfg.copy()
        def old_evidence():
            return (self.admit_path.read_bytes(), sorted((f.name, f.read_bytes()) for f in self.fence.parent.iterdir()))
        evidence = old_evidence()
        stop, ino = self.put_stop()
        # A different session can arm (not open), without replacing a single old marker or clearing STOP.
        parent = self.hostdir / '2030-01-02-0800'
        parent.mkdir(mode=0o700)
        with mock.patch.dict(self.cfg, admitFile=str(parent / 'admit.json'), fenceFile=str(parent / p.FENCE_DIR / 'FENCE')):
            fresh = self.open()
            self.assertEqual(fresh.admit(code)['result'], 'ok')
            self.assertEqual(fresh.capability()['fence'], 'armed')
        self.assertEqual(self.cfg, old_cfg)
        self.assertEqual(old_evidence(), evidence)
        self.assertFalse(self.open().capability()['admission']['closureProved'])
        self.assert_stop_untouched(stop, ino)

    def test_19_arming_discloses_no_challenge_so_a_reply_before_open_can_never_reserve(self):
        listing, before = self.draft(), self.remote_head()
        self.last_code = self.offer(listing)
        stop, ino = self.put_stop()  # STOP may be present while arming: the missing OPEN marker, not STOP, keeps it shut
        self.assertFalse(self.fence.parent.exists())
        self.assertEqual(self.live.admit(self.last_code)['result'], 'ok')
        fact, cap = self.admission(), self.live.capability()
        self.assertEqual((fact['challenge_sha'], fact['card'], fact['opened_at']), (None, None, None))
        self.assertRegex(fact['generation'], r'^[0-9a-f]{32}$')
        self.assertEqual(sorted(os.listdir(self.fence.parent)), [f"ARMED.{fact['generation']}"])  # FENCE itself never exists
        self.assertEqual((cap['stopped'], cap['fence'], cap['admission']['state'], cap['admission']['cardQueued'], cap['admission']['opened']),
                         (True, 'armed', 'armed', False, None))
        self.assert_fenced(before)
        # The checker's case: an exact-looking reply processed after STOP is cleared by hand (no `open`): no OPEN marker and
        # no challenge exist, so it reserves nothing whatever token it carries.
        stop.unlink()
        for token in ('0' * 32, 'f' * 32):
            with self.subTest(token=token):
                self.assertEqual(self.yes(listing, challenge=token)['result'], 'refused')
                self.assertEqual(self.admission()['state'], 'armed')
                self.reset_yes()
        # STOP asserted again before open: open refuses, leaves STOP exactly as it was and closes (never resumed later).
        stop, ino = self.put_stop()
        self.assertEqual(self.live.open_window((self.now + timedelta(minutes=5)).isoformat()), {'result': 'refused', 'reason': 'stopped', 'closed': True})
        self.assert_stop_untouched(stop, ino)
        self.assertEqual((self.admission()['state'], self.phase()), ('revoked', 'closed'))
        self.assert_fenced(before)
        stop.unlink()  # the operator's attended clear
        self.assertEqual(self.live.open_window((self.now + timedelta(minutes=5)).isoformat())['reason'], 'not-armed')  # clearing alone never opens
        # An OPEN marker made outside `open`: open refuses and closes the generation; nothing is removed.
        self.assertEqual(self.live.admit(self.last_code)['result'], 'ok')
        made = self.marker('OPEN')
        made.touch(mode=0o600); os.chmod(made, 0o600)
        self.assertEqual(self.live.open_window((self.now + timedelta(minutes=5)).isoformat()), {'result': 'refused', 'reason': 'fence', 'closed': True})
        self.assertEqual((self.admission()['state'], self.phase(), made.exists()), ('revoked', 'closed', True))
        self.assert_fenced(before)
        self.assertFalse(os.path.lexists(stop))  # the writer never creates STOP either
        # Control: open creates OPEN, then queues the one card; only its challenge, delivered after opened_at, reserves.
        self.assertEqual(self.live.admit(self.last_code)['result'], 'ok')
        self.now += timedelta(seconds=1)
        out = self.live.open_window((self.now + timedelta(minutes=5)).isoformat())
        self.assertEqual(out['result'], 'ok', out)
        self.assertEqual((self.phase(), self.live.capability()['fence'], os.path.lexists(stop)), ('open', 'open', False))
        fact = self.admission()
        self.assertEqual((fact['opened_at'], fact['state']), (self.now.isoformat(), 'armed'))
        self.assertIsNotNone(fact['card'])
        self.deliver()
        opened = journal_instant(fact['opened_at'])
        self.assertEqual(self.yes(listing, at=opened - timedelta(milliseconds=1))['result'], 'refused')  # written before open
        self.assert_nothing_sent(before)
        self.reset_yes()
        self.assertEqual(self.yes(listing)['result'], 'applied')
        self.assertEqual((self.push_calls, self.admission()['state']), (1, 'spent'))
        self.assertEqual(self.live.open_window((self.now + timedelta(minutes=5)).isoformat()), {'result': 'refused', 'reason': 'not-armed'})

    def test_20_a_generation_opens_once_and_an_earlier_window_challenge_never_reserves_a_later_one(self):
        listing, before = self.draft(), self.remote_head()
        self.arm(listing)
        old, first = self.challenge, self.admission()
        self.assertEqual(self.live.open_window((self.now + timedelta(minutes=5)).isoformat()), {'result': 'refused', 'reason': 'not-armed'})
        # A reply carrying the first window's challenge, still queued when the operator re-arms and opens a new window.
        self.arm(listing)
        self.assertNotEqual(old, self.challenge)
        self.assertEqual(self.live._phase(first), 'closed')  # re-arm retired the earlier generation first
        self.assertEqual(self.yes(listing, challenge=old)['result'], 'refused')
        self.assert_nothing_sent(before)
        self.reset_yes()
        self.assertEqual(self.yes(listing)['result'], 'applied')
        self.assertEqual(self.push_calls, 1)

    def test_21_no_admission_outlives_the_session_end_and_a_delayed_arm_or_open_launches_nothing(self):
        listing, before = self.draft(), self.remote_head()
        code = self.last_code = self.offer(listing)
        end = journal_instant(self.cfg['sessionEnd'])
        self.live.cfg.pop('sessionEnd')
        self.assertEqual(self.live.admit(code), {'result': 'refused', 'reason': 'session-end'})  # no bound, no arming
        self.assertFalse(self.admit_path.exists())
        self.live.cfg['sessionEnd'] = end.isoformat()
        self.now = end - timedelta(minutes=4)  # the arm step stalled: four minutes are left
        self.assertEqual(self.live.admit(code, 5), {'result': 'refused', 'reason': 'session-end'})
        self.assertFalse(self.admit_path.exists())
        self.assertEqual(self.live.admit(code, 4)['result'], 'ok')  # ends exactly at the session end
        self.assertEqual(journal_instant(self.admission()['expires']), end)
        cutoff = self.now + timedelta(minutes=1)
        for delay, until, reason in ((timedelta(minutes=2), cutoff, 'cutoff'),                 # the open step stalled past its cutoff
                                     (timedelta(minutes=1), cutoff, 'cutoff'),                 # ... to exactly its cutoff
                                     (timedelta(minutes=4), end + timedelta(hours=1), 'expired')):  # ... past the expiry/end
            with self.subTest(reason=reason, delay=delay):
                at = self.now
                self.now = at + delay
                try:
                    self.assertEqual(self.live.open_window(until.isoformat()), {'result': 'refused', 'reason': reason})
                    self.assertEqual((self.admission()['opened_at'], self.admission()['card']), (None, None))
                    self.assert_fenced(before)
                finally: self.now = at
        self.assertEqual(self.live.open_window('not a time'), {'result': 'refused', 'reason': 'cutoff'})
        # The session end moved earlier than this generation's expiry (a shortened session): open refuses.
        self.live.cfg['sessionEnd'] = (end - timedelta(minutes=1)).isoformat()
        self.assertEqual(self.live.open_window(cutoff.isoformat()), {'result': 'refused', 'reason': 'session-end'})
        self.assert_fenced(before)
        # The session timer already touched STOP at the end: past it nothing opens and STOP stays as it was.
        self.live.cfg['sessionEnd'] = end.isoformat()
        stop, ino = self.put_stop()
        self.now = end
        self.assertEqual(self.live.open_window((end + timedelta(minutes=5)).isoformat())['result'], 'refused')
        self.assert_stop_untouched(stop, ino)
        self.assert_fenced(before)
        self.assertEqual(self.yes(listing, challenge='0' * 32)['result'], 'refused')
        self.assert_nothing_sent(before)

    def test_22_open_that_cannot_queue_its_card_or_runs_past_the_expiry_is_refused_and_revoked(self):
        listing, before = self.draft(), self.remote_head()
        code = self.last_code = self.offer(listing)
        self.assertEqual(self.live.admit(code)['result'], 'ok')
        with mock.patch.object(p.LiveEditor, '_queue_held', return_value=None):
            self.assertEqual(self.live.open_window((self.now + timedelta(minutes=5)).isoformat()), {'result': 'refused', 'reason': 'card', 'closed': True})
        self.assertEqual(self.admission()['state'], 'revoked')
        self.assert_fenced(before)
        self.assertFalse(os.path.lexists(self.cfg['stopFile']))
        # A slow card queue that crosses the expiry: refused and closed (no longer `ok`), the reply refused.
        self.assertEqual(self.live.admit(code)['result'], 'ok')
        real = p.LiveEditor._queue_held
        def slow(live, *a):
            out = real(live, *a)
            self.now += timedelta(minutes=4)
            return out
        with mock.patch.object(p.LiveEditor, '_queue_held', slow):
            self.assertEqual(self.live.open_window((self.now + timedelta(minutes=10)).isoformat()), {'result': 'refused', 'reason': 'expired', 'closed': True})
        self.assertEqual((self.admission()['state'], self.phase()), ('revoked', 'closed'))
        self.deliver()
        self.marker('CLOSED').unlink()  # even with the veto removed by hand, the revoked generation reserves nothing
        self.assertEqual(self.yes(listing)['result'], 'refused')
        self.assert_nothing_sent(before)

    # Every blocking point of `open`: each os.fsync it (or the journal) makes and the card queue's return.
    def open_with(self, at, action, cutoff):
        real_fsync, real_send, hits = os.fsync, p.LiveEditor._queue_held, []
        def point():
            hits.append(1)
            if len(hits) == at: action()
        def fsync(fd):
            real_fsync(fd)
            point()
        def send(live, *a):
            out = real_send(live, *a)
            point()
            return out
        with mock.patch.object(p.os, 'fsync', fsync), mock.patch.object(p.LiveEditor, '_queue_held', send):
            out = self.live.open_window(cutoff.isoformat())
        return out, len(hits)

    def opening_points(self):
        """The control: an in-time open with nothing injected succeeds; the number of blocking points it passed."""
        code = self.last_code = self.offer(self.draft(['Fixture control hours']))
        self.assertEqual(self.live.admit(code)['result'], 'ok')
        out, points = self.open_with(0, None, self.now + timedelta(minutes=2))
        self.assertEqual(out['result'], 'ok', out)
        self.assertEqual(points, 9)  # opening write (2), OPEN file + folder sync (2), open write (2), card (1), card-id write (2)
        self.live.unadmit()
        self.db.execute("UPDATE drafts SET state = 'expired'"); self.db.execute('DELETE FROM outbox'); self.db.commit()
        if self.held_rows(): self.db.execute('DELETE FROM held_challenges'); self.db.commit()
        return points

    def assert_no_use(self, listing, before, cards):
        """Whatever the injected point: a refused open leaves the generation closed (CLOSED + revoked), at most the cards
        queued after the queue point, and G's exact reply with any of them reserves nothing, even with STOP and the CLOSED
        veto removed by hand."""
        fact = self.admission()
        self.assertEqual((fact['state'], self.phase()), ('revoked', 'closed'))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)  # R6b: never an ordinary row
        rows = self.held_rows()
        self.assertEqual(len(rows), cards)
        self.assertEqual([r[5] for r in rows], ['invalid'] * cards)  # every row a closed open left behind is a tombstone
        if os.path.lexists(self.cfg['stopFile']): os.unlink(self.cfg['stopFile'])
        self.marker('CLOSED').unlink()
        for row in rows:  # even a row forced to 'delivered' by hand, with its real challenge, reserves nothing
            self.db.execute("UPDATE held_challenges SET state='delivered', delivered_at=? WHERE id=?", (self.now.isoformat(), row[0])); self.db.commit()
            self.assertEqual(self.yes(listing, challenge=row[4])['result'], 'refused')
            self.reset_yes()
        self.assertEqual(self.yes(listing, challenge='0' * 32)['result'], 'refused')
        self.reset_yes()
        self.assert_nothing_sent(before)
        self.db.execute('DELETE FROM outbox'); self.db.commit()
        if rows: self.db.execute('DELETE FROM held_challenges'); self.db.commit()
        # Removing the proved veto above damages this fixture permanently. Never
        # treat it as reconciled just to start the next independent schedule.
        self.assertEqual(self.live.unadmit()['result'], 'refused')
        self.fresh_namespace('next-' + fact['generation'])

    def test_23_a_stop_asserted_at_any_blocking_point_of_open_survives_and_nothing_opens(self):
        before = self.remote_head()
        points = self.opening_points()
        listing = self.draft()
        code = self.last_code = self.offer(listing)
        queue_point = points - 2  # the card queue's return; the card-id write's two fsyncs follow it
        for at in range(1, points + 1):
            with self.subTest(point=at):
                self.assertEqual(self.live.admit(code)['result'], 'ok')
                ino = []
                def assert_stop():
                    stop, i = self.put_stop()
                    ino.append((stop, i))
                out, _ = self.open_with(at, assert_stop, self.now + timedelta(minutes=2))
                self.assertEqual(out, {'result': 'refused', 'reason': 'stopped', 'closed': True})
                self.assert_stop_untouched(*ino[0])
                self.assert_no_use(listing, before, 1 if at >= queue_point else 0)
        # A STOP first asserted after a successful open blocks the next guarded action; the control then pushes once.
        self.arm(listing)
        stop, ino = self.put_stop()
        self.assertEqual(self.yes(listing)['result'], 'refused')
        self.assert_stop_untouched(stop, ino)
        self.assert_nothing_sent(before)
        self.reset_yes()
        stop.unlink()
        self.assertEqual(self.yes(listing)['result'], 'applied')
        self.assertEqual(self.push_calls, 1)

    def test_24_time_reaching_the_cutoff_or_expiry_or_going_back_at_any_blocking_point_of_open_closes_it(self):
        before = self.remote_head()
        points = self.opening_points()
        listing = self.draft()
        code = self.last_code = self.offer(listing)
        queue_point, grant_point = points - 2, 3  # OPEN is created after the opening write's two fsyncs
        for at in range(1, points + 1):
            for how in ('exactly-cutoff', 'past-cutoff', 'exactly-expiry', 'clock-back'):
                with self.subTest(point=at, how=how):
                    self.assertEqual(self.live.admit(code, 2)['result'], 'ok')
                    start, expires = self.now, journal_instant(self.admission()['expires'])
                    cutoff = start + timedelta(minutes=1) if 'cutoff' in how else expires + timedelta(minutes=5)
                    grants, real_create = [], p.LiveEditor._create_marker
                    def create(live, identity, kind, generation):
                        if kind == 'OPEN': grants.append(1)
                        return real_create(live, identity, kind, generation)
                    shift = {'exactly-cutoff': lambda: cutoff, 'past-cutoff': lambda: cutoff + timedelta(seconds=1),
                             'exactly-expiry': lambda: expires, 'clock-back': lambda: start - timedelta(seconds=1)}[how]
                    with mock.patch.object(p.LiveEditor, '_create_marker', create):
                        out, _ = self.open_with(at, lambda: setattr(self, 'now', shift()), cutoff)
                    reason = {'exactly-cutoff': 'cutoff', 'past-cutoff': 'cutoff', 'exactly-expiry': 'expired', 'clock-back': 'clock'}[how]
                    self.assertEqual(out, {'result': 'refused', 'reason': reason, 'closed': True})
                    if at < grant_point:  # late before the grant: OPEN never created, no card row
                        self.assertEqual((grants, self.marker('OPEN').exists()), ([], False))
                    self.now = start
                    self.assert_no_use(listing, before, 1 if at >= queue_point else 0)
        self.assertFalse(os.path.lexists(self.cfg['stopFile']))  # the writer never put STOP down to close a late window
        self.arm(listing)  # control: in time
        self.assertEqual(self.yes(listing)['result'], 'applied')
        self.assertEqual(self.push_calls, 1)

    def test_25_unsafe_or_missing_storage_closes_the_window_and_selects_nothing_permissive(self):
        listing, before = self.draft(), self.remote_head()
        code = self.last_code = self.offer(listing)
        real = self.cfg['fenceFile']
        link = self.root / 'link-to-host'
        link.symlink_to(self.hostdir)
        loose = self.root / 'loose' / p.FENCE_DIR
        loose.mkdir(mode=0o700, parents=True); os.chmod(loose.parent, 0o755)
        for name, path in (('missing parent', str(self.hostdir / 'nowhere' / p.FENCE_DIR / 'FENCE')),
                           ('linked parent', str(link / p.FENCE_DIR / 'FENCE')),
                           ('alias of STOP (config bypassed)', self.cfg['stopFile']),
                           ('group/other parent', str(loose / 'FENCE')),
                           ('no fenceFile', None)):
            with self.subTest(case=name):
                if path is None: self.live.cfg.pop('fenceFile')
                else: self.live.cfg['fenceFile'] = path
                self.assertEqual(self.live.admit(code), {'result': 'refused', 'reason': 'fence'})
                self.assertFalse(self.admit_path.exists())
                self.assertTrue(self.live.stopped())  # unsafe storage means closed, never unattended
                self.assertEqual(self.live.capability()['fence'], 'unknown')  # no generation bound: never 'clear'
                self.assertFalse(os.path.lexists(self.cfg['stopFile']))
                self.live.cfg['fenceFile'] = real
        self.assertEqual(os.listdir(loose), [])  # an existing namespace is never adopted or written, even an empty one
        # A marker replaced by a link, given a second name or another mode after arming: closed; open refuses; the
        # close row cannot write into unsafe storage and says so; the bad entry is left exactly as it is.
        for how in ('symlink', 'hardlink', 'mode'):
            with self.subTest(leaf=how):
                self.assertEqual(self.live.admit(code)['result'], 'ok')
                armed = self.marker('ARMED')
                if how == 'symlink':
                    armed.unlink(); armed.symlink_to(self.root / 'elsewhere')
                elif how == 'hardlink': os.link(armed, self.root / 'second-name')
                else: os.chmod(armed, 0o644)
                self.assertIsNone(self.phase())
                self.assertEqual(self.live.capability()['fence'], 'unsafe')
                kept = self.entries()
                out = self.live.open_window((self.now + timedelta(minutes=5)).isoformat())
                self.assertEqual((out['result'], out['reason'], out['closed']), ('refused', 'fence', False))
                self.assertEqual((self.admission()['state'], self.entries()), ('revoked', kept))
                self.assertEqual(self.yes(listing, challenge='0' * 32)['result'], 'refused')
                self.reset_yes()
                self.assert_nothing_sent(before)
                self.assertEqual(self.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)
                if how == 'symlink': armed.unlink()  # the attended operator's own repair, outside any window
                elif how == 'hardlink': os.unlink(self.root / 'second-name')
                else: os.chmod(armed, 0o600)
                self.assertEqual(self.live.unadmit()['result'], 'refused')
                self.fresh_namespace('after-' + how)
        self.assertFalse(os.path.lexists(self.cfg['stopFile']))
        self.assertEqual(self.live.admit(code)['result'], 'ok')
        self.assertEqual(self.live.unadmit(), {'result': 'ok'})  # the close row: CLOSED for the current generation
        self.assertEqual(self.phase(), 'closed')
        # Outside an attended session the markers are not consulted: non-attended behaviour is unchanged.
        self.live.cfg.pop('admitFile')
        self.assertFalse(self.live.stopped())

    def test_26_no_entry_the_writer_did_not_make_is_ever_adopted_moved_or_rewritten(self):
        listing, before = self.draft(), self.remote_head()
        code = self.last_code = self.offer(listing)
        # Config: the reserved locator only, so host.json (or any other control file) can never be named as the namespace.
        host = self.hostdir / 'host.json'
        for bad in (str(host), str(self.hostdir / 'state.json'), str(self.hostdir / 'fence')):
            with self.subTest(config=bad), self.assertRaises(ValueError): p.release_config({**self.cfg, 'fenceFile': bad})
        # Runtime (config bypassed): pointed at host.json, nothing is armed and host.json keeps its inode and bytes.
        host.write_bytes(b'{"fixture":true}\n'); host.chmod(0o600)
        kept = (os.lstat(host).st_ino, host.read_bytes())
        real = self.live.cfg['fenceFile']
        self.live.cfg['fenceFile'] = str(host)
        self.assertEqual(self.live.admit(code), {'result': 'refused', 'reason': 'fence'})
        self.live.cfg['fenceFile'] = real
        self.assertEqual((os.lstat(host).st_ino, host.read_bytes()), kept)
        # After arming, an entry the writer did not make appears in its namespace (v1 files included): every later
        # decision reads closed, open and re-arm refuse, and the entry (and every other) stays exactly as it was.
        self.assertEqual(self.live.admit(code)['result'], 'ok')
        for name, data in (('FENCE', b'hass attended writer fence v1\n'), ('.FENCE.0123456789abcdef', b''),
                           ('lifted.0123456789abcdef', b''), ('notes.txt', b'keep\n'), ('OPEN', b'x'),
                           (f'ARMED.{"a" * 31}', b'')):
            with self.subTest(foreign=name):
                self.assertEqual(self.live.admit(code)['result'], 'ok')  # a fresh armed generation in a clean namespace
                gen = self.admission()['generation']
                entry = self.fence.parent / (f'OPEN.{gen}' if name == 'OPEN' else name)  # OPEN: this generation's name, bytes
                entry.write_bytes(data); entry.chmod(0o600)
                try:
                    kept = self.entries()
                    self.assertIsNone(self.phase())
                    self.assertTrue(self.live.stopped())
                    self.assertEqual(self.live.capability()['fence'], 'unsafe')
                    out = self.live.open_window((self.now + timedelta(minutes=5)).isoformat())
                    self.assertEqual((out['result'], out['reason'], out['closed']), ('refused', 'fence', False))
                    self.assertEqual(self.admission()['state'], 'revoked')
                    self.assertEqual(self.live.admit(code), {'result': 'refused', 'reason': 'fence'})
                    self.assertEqual(self.admission()['generation'], gen)  # no new generation over unsafe storage
                    self.assertEqual(self.entries(), kept)
                    self.assertEqual(self.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)
                    self.assert_nothing_sent(before)
                finally: entry.unlink()  # the attended operator's own clean-up, outside any window
                self.assertEqual(self.live.unadmit()['result'], 'refused')
                self.fresh_namespace('after-' + gen)
        # A valid marker of another generation is inert history: it neither opens nor closes this one.
        self.assertEqual(self.live.admit(code)['result'], 'ok')
        other = self.fence.parent / f'OPEN.{"b" * 32}'
        other.touch(mode=0o600); os.chmod(other, 0o600)
        self.assertEqual(self.live.admit(code)['result'], 'ok')
        self.assertEqual(self.phase(), 'armed')
        self.assertTrue(other.exists())

    def test_27_a_stop_asserted_during_the_namespace_walk_still_wins_at_open_and_at_launch(self):
        draft, before = self.draft(), self.remote_head()
        stop, real_ns = Path(str(self.cfg['stopFile'])), self.live._ns
        # open: STOP asserted during the namespace walk of the first window check (after the opening record's fsyncs).
        self.last_code = self.offer(draft)
        self.assertEqual(self.live.admit(self.last_code)['result'], 'ok')
        armed, hits = self.admission()['generation'], []

        def stop_during_open_walk(*a, **k):
            if not hits and self.admission().get('state') == 'opening':
                hits.append(1)
                stop.write_text('operator\n')
            return real_ns(*a, **k)
        with mock.patch.object(self.live, '_ns', stop_during_open_walk):
            out = self.live.open_window((self.now + timedelta(minutes=2)).isoformat())
        self.assertEqual((hits, out['result'], out['reason']), ([1], 'refused', 'stopped'))
        self.assertEqual((self.admission()['generation'], self.admission()['state']), (armed, 'revoked'))
        self.assertEqual(stop.read_text(), 'operator\n')
        self.assert_fenced(before)
        # launch: STOP asserted during the launch guard's (blocking) namespace walk, after the admission is spent.
        stop.unlink()  # the attended operator's own clear, before a fresh arm
        self.arm(draft)
        hits = []

        def stop_during_launch_walk(*a, **k):
            if not hits and self.admission()['state'] == 'spent':
                hits.append(1)
                stop.write_text('operator\n')
            return real_ns(*a, **k)
        with mock.patch.object(self.live, '_ns', stop_during_launch_walk):
            self.yes(draft)  # the change is recorded; its one launch is refused at the guard
        self.assertEqual(hits, [1])
        self.assert_nothing_sent(before)  # zero push starts, the endpoint's ref unchanged
        self.assertEqual(stop.read_text(), 'operator\n')

    def test_27b_the_clock_is_read_after_stop_so_time_passing_during_the_last_storage_read_still_refuses(self):
        later = self.draft(['Fixture later hours'])
        self.last_code = self.offer(later)
        self.assertEqual(self.live.admit(self.last_code)['result'], 'ok')
        cutoff, real_stop, hits = self.now + timedelta(minutes=2), self.live.stop_present, []

        def late_during_stop_read():
            if not hits and self.admission().get('state') == 'opening':
                hits.append(1)
                self.now = cutoff
            return real_stop()
        with mock.patch.object(self.live, 'stop_present', late_during_stop_read):
            out = self.live.open_window(cutoff.isoformat())
        self.assertEqual((hits, out['result'], out['reason']), ([1], 'refused', 'cutoff'))
        self.assertFalse(self.marker('OPEN').exists())
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)

    def test_28_an_entry_put_at_a_marker_name_just_before_its_exclusive_create_is_never_clobbered_or_adopted(self):
        # DESIGN 698-R3: occupy the exact destination after the last validation, immediately before each exclusive create.
        before, real_open = self.remote_head(), os.open
        other = self.root / 'linked-target'
        other.write_bytes(b'foreign\n'); other.chmod(0o600)
        listing = self.draft()
        code = self.last_code = self.offer(listing)
        placed = []

        def occupy(kind, variant):
            def xopen(path, flags, mode=0o777, *, dir_fd=None):
                found = p.MARKER.fullmatch(str(path)) if flags & os.O_CREAT else None  # any create of a marker name
                if found and found[1] == kind and not placed:
                    if variant == 'link': os.link(other, path, dst_dir_fd=dir_fd)
                    else:
                        f = real_open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
                        os.write(f, b'' if variant == 'valid-shaped' else b'foreign\n'); os.fchmod(f, 0o600); os.close(f)
                    st = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
                    placed.append((str(path), st.st_ino, b'' if variant == 'valid-shaped' else b'foreign\n', st.st_nlink))
                return real_open(path, flags, mode, dir_fd=dir_fd)
            return mock.patch.object(p.os, 'open', xopen)

        def first_arm():
            return self.live.admit(code)

        def re_arm():
            self.assertEqual(self.live.admit(code)['result'], 'ok')
            return lambda: self.live.admit(code)

        def grant():
            self.assertEqual(self.live.admit(code)['result'], 'ok')
            return lambda: self.live.open_window((self.now + timedelta(minutes=5)).isoformat())

        def late_close():
            self.assertEqual(self.live.admit(code)['result'], 'ok')
            def run():
                with mock.patch.object(p.LiveEditor, '_queue_held', return_value=None):
                    return self.live.open_window((self.now + timedelta(minutes=5)).isoformat())
            return run
        cases = (('ARMED', 'first arm', None), ('ARMED', 're-arm', re_arm), ('OPEN', 'grant', grant),
                 ('CLOSED', 're-arm retirement', re_arm), ('CLOSED', 'unadmit', lambda: (self.assertEqual(
                     self.live.admit(code)['result'], 'ok'), self.live.unadmit)[1]), ('CLOSED', 'late close', late_close))
        for n, (kind, when, setup) in enumerate(cases):
            for variant in ('valid-shaped', 'foreign bytes', 'link'):
                with self.subTest(kind=kind, when=when, variant=variant):
                    self.fresh_namespace(f'ns{n}-{variant[0]}')
                    run = setup() if setup else first_arm
                    first = self.admission() if self.admit_path.exists() else None
                    placed.clear()
                    with occupy(kind, variant): out = run()
                    self.assertEqual(len(placed), 1, 'the boundary was exercised')
                    name, ino, data, links = placed[0]
                    st = os.lstat(self.fence.parent / name)
                    self.assertEqual((st.st_ino, (self.fence.parent / name).read_bytes(), st.st_nlink), (ino, data, links))
                    self.assertEqual(out['result'], 'refused', out)
                    if first:  # the generation armed before the collision was retired or stays unusable; none is new
                        fact = self.admission()
                        self.assertEqual(fact['generation'], first['generation'])
                        self.assertNotEqual(fact['state'], 'reserved')
                    else: self.assertFalse(self.admit_path.exists())
                    self.assertEqual(self.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0 if kind != 'CLOSED' or when != 'late close' else 0)
                    self.assertEqual(self.yes(listing, challenge='0' * 32)['result'], 'refused')
                    self.reset_yes()
                    self.assert_nothing_sent(before)
        self.assertFalse(os.path.lexists(self.cfg['stopFile']))

    def test_29_the_namespace_folder_identity_is_checked_at_every_boundary_including_reserve_and_the_last_launch_check(self):
        listing, before = self.draft(), self.remote_head()
        code = self.last_code = self.offer(listing)
        for populated in (False, True):
            with self.subTest(at='before open', populated=populated):
                self.fresh_namespace(f'pre-{populated}')
                self.assertEqual(self.live.admit(code)['result'], 'ok')
                old = self.swap_namespace(populated)
                kept_old, kept_new = self.entries(old), self.entries()
                self.assertIsNone(self.phase())
                self.assertEqual(self.live.capability()['fence'], 'unsafe')
                out = self.live.open_window((self.now + timedelta(minutes=5)).isoformat())
                self.assertEqual((out['result'], out['reason'], out['closed']), ('refused', 'fence', False))
                self.assertEqual((self.entries(old), self.entries()), (kept_old, kept_new))  # never written into either
                self.assertEqual(self.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)
                self.assert_nothing_sent(before)
            with self.subTest(at='after open, before reserve', populated=populated):
                self.fresh_namespace(f'open-{populated}')
                self.arm(listing)
                self.swap_namespace(populated)
                self.assertTrue(self.live.stopped())
                self.assertEqual(self.yes(listing)['result'], 'refused')
                self.assertEqual(self.admission()['state'], 'armed')  # zero reservations
                self.reset_yes()
                self.assert_nothing_sent(before)
            with self.subTest(at='inside reserve, after its approval read', populated=populated):
                self.fresh_namespace(f'reserve-{populated}')
                self.arm(listing)
                real_approval, calls = self.live.approval, []

                def approval(*a, **k):  # admitted() reads it first; the second read is reserve's own, under the lock
                    calls.append(1)
                    out = real_approval(*a, **k)
                    if len(calls) == 2: self.swap_namespace(populated)
                    return out
                with mock.patch.object(self.live, 'approval', approval):
                    self.assertEqual(self.yes(listing)['result'], 'refused')
                self.assertEqual(len(calls), 2)
                self.assertEqual(self.admission()['state'], 'armed')  # the reservation was never written
                self.reset_yes()
                self.assert_nothing_sent(before)
        # Control first: in a fresh namespace the same steps push once.
        self.fresh_namespace('control')
        self.arm(listing)
        self.assertEqual(self.yes(listing)['result'], 'applied')
        self.assertEqual(self.push_calls, 1)
        self.settle()
        before = self.remote_head()
        # After the spend, immediately before the last launch check: the populated look-alike (same marker inodes) must
        # still refuse the one push: no further push start and the endpoint's ref unchanged.
        other = self.draft(['Fixture other hours'])
        self.last_code = self.offer(other)
        self.fresh_namespace('spent')
        self.arm(other)
        real_atomic, swapped = p.journal.atomic, []

        def atomic(path, record, *a, **k):  # right after the durable spend, before the last launch check
            out = real_atomic(path, record, *a, **k)
            if record.get('state') == 'spent' and not swapped:
                swapped.append(self.swap_namespace(True))
            return out
        with mock.patch.object(p.journal, 'atomic', atomic):
            self.yes(other)
        self.assertEqual(len(swapped), 1)
        self.assertEqual(self.admission()['state'], 'spent')
        self.assert_nothing_sent(before, pushes=1)

    def test_30_until_the_held_card_exists_no_challenge_is_disclosed_and_nothing_is_reserved_or_launched(self):
        listing, before = self.draft(), self.remote_head()
        code = self.last_code = self.offer(listing)
        with mock.patch.object(p, 'HELD_CARD_READY', False):
            self.assertEqual(self.live.admit(code)['result'], 'ok')  # arming is offline and discloses nothing
            self.assertEqual(self.live.open_window((self.now + timedelta(minutes=5)).isoformat()), {'result': 'refused', 'reason': 'held-card'})
            self.assertEqual((self.admission()['state'], self.phase()), ('armed', 'armed'))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)
        self.arm(listing)  # opened with the offline stand-in ...
        with mock.patch.object(p, 'HELD_CARD_READY', False):  # ... a reply finds no reservation and no launch
            self.assertEqual(self.yes(listing)['result'], 'refused')
            self.assertEqual(self.admission()['state'], 'armed')
            self.assertFalse(self.live.push_allowed({'kind': 'change', 'change_id': listing['change_id'], 'draft_hash': listing['draft_hash']}))
        self.assert_nothing_sent(before)
        self.assertIn('\nHELD_CARD_READY = False\n', Path(p.__file__).read_text())  # the shipped value (setUp patches it)

    def test_release_config_requires_a_distinct_absolute_fence_with_the_admit_file(self):
        cfg = dict(siteCheckout='/fixture/site', siteRemote=p.REMOTE, liveUrl=p.URL, stopFile='/fixture/STOP',
                   admitFile='/fixture/admit.json', launchIdentity='/fixture/key')
        self.assertEqual(p.release_config({**cfg, 'fenceFile': '/fixture/hass-fence/FENCE'})['fenceFile'], '/fixture/hass-fence/FENCE')
        for bad in ({}, {'fenceFile': 'FENCE'}, {'fenceFile': '/fixture/../fixture/FENCE'}, {'fenceFile': '/fixture/STOP'},
                    {'fenceFile': '/fixture/FENCE'}, {'fenceFile': '/fixture/hass-fence/FENCE', 'stopFile': '/fixture/hass-fence/STOP'},
                    {'fenceFile': '/fixture/admit.json'}, {'fenceFile': '/fixture/admit.json.lock'}, {'fenceFile': '/fixture/key'},
                    {'fenceFile': '/fixture/site'}, {'fenceFile': 3}):
            with self.subTest(bad=bad), self.assertRaises(ValueError): p.release_config({**cfg, **bad})
        plain = {k: v for k, v in cfg.items() if k not in ('admitFile', 'launchIdentity')}
        with self.assertRaises(ValueError): p.release_config({**plain, 'fenceFile': '/fixture/hass-fence/FENCE'})  # a fence needs the session
        self.assertNotIn('fenceFile', p.release_config(plain))

    def test_release_config_accepts_only_an_absolute_admit_file_with_a_named_identity(self):
        cfg = dict(siteCheckout='/fixture/site', siteRemote=p.REMOTE, liveUrl=p.URL, stopFile='/fixture/STOP')
        out = p.release_config({**cfg, 'admitFile': '/fixture/admit.json', 'launchIdentity': '/fixture/key', 'fenceFile': '/fixture/hass-fence/FENCE'})
        self.assertEqual((out['admitFile'], out['launchIdentity']), ('/fixture/admit.json', '/fixture/key'))
        self.assertNotIn('admitFile', p.release_config(cfg))
        self.assertEqual(p.release_config({**cfg, 'sessionEnd': '2026-11-30T09:30:00-08:00'})['sessionEnd'], '2026-11-30T09:30:00-08:00')
        fence = {'fenceFile': '/fixture/hass-fence/FENCE'}
        for bad in ({'admitFile': 'admit.json', 'launchIdentity': '/k', **fence}, {'admitFile': 3, 'launchIdentity': '/k', **fence},
                    {'admitFile': '/fixture/admit.json', **fence}, {'admitFile': '/fixture/admit.json', 'launchIdentity': 'key', **fence},
                    {'sessionEnd': '2026-11-30T09:30:00'}, {'sessionEnd': 'later'}, {'sessionEnd': 3}):
            with self.subTest(bad=bad), self.assertRaises(ValueError): p.release_config({**cfg, **bad})


def journal_instant(value): return datetime.fromisoformat(value)


for _name in dir(ReleaseCase):  # the engine's own tests run once, in ReleaseCase; only this class's tests run here
    if _name.startswith('test') and _name not in AdmittedSession.__dict__:
        setattr(AdmittedSession, _name, None)


class PureTests(unittest.TestCase):
    def test_r5_projections_belong_only_to_catalog_changes(self):
        record = {'records': [{'collection': 'products'}]}
        before = {'food/index.html': b'<section data-shack-display="shelf">Before</section>', 'display.json': b'{}'}
        after = {'food/index.html': b'<section data-shack-display="shelf">After</section>', 'display.json': b'{"products":{}}'}
        self.assertFalse(p.LiveEditor.explained(None, record, before, after, None))
        with self.assertRaisesRegex(ValueError, 'unexplained-diff'):
            p.LiveEditor.explained(None, {'records': [{'collection': 'club'}]}, before, after, None)
        with self.assertRaisesRegex(ValueError, 'unexplained-diff'):
            p.LiveEditor.explained(None, record, before, {**after, 'assets/display/unexpected.webp': b'new'}, None)

    def test_an_undo_is_confirmed_only_once_every_removed_file_has_left_the_site(self):
        photo, catalog = 'assets/products/photo-fixture.jpg', b'baseline catalog'
        other = 'assets/products/second-fixture.jpg'
        entry = {'change_id': 'chg-fixture', 'manifest': {'catalog-products.js': p.sha(catalog)}, 'removed': [other, photo]}
        def served(ordinary, tagged):
            def fetch(url, base):
                # One confirmed removal is not proof for the entire batch.
                if other in url: raise urllib.error.HTTPError(url, 404, 'fixture', None, None)
                if photo not in url: return catalog
                photo_answer = {base + '/' + photo: ordinary, base + '/' + photo + '?hass=chg-fixture': tagged}[url]
                if isinstance(photo_answer, int): raise urllib.error.HTTPError(url, photo_answer, 'fixture', None, None)
                return photo_answer
            live = SimpleNamespace(cfg={'liveUrl': 'https://fixture.invalid'}, fetch=fetch, served_path=p.LiveEditor.served_path)
            live.live_url = lambda rel, j: p.LiveEditor.live_url(live, rel, j)
            return p.LiveEditor.live_matches(live, entry)
        # A cache-busted miss is not a takedown if a visitor still gets a 200, and vice versa.
        for ordinary, tagged, confirmed in ((b'old photo', 404, False), (410, b'old photo', False),
                                             (404, b'site fallback page', False), (500, 404, False),
                                             (404, 503, False), (404, 410, True), (410, 404, True)):
            with self.subTest(ordinary=ordinary, tagged=tagged): self.assertIs(served(ordinary, tagged), confirmed)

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

    def test_baseline_privacy_carries_forward_only_the_unchanged_newsletter_mailbox(self):
        address = 'mike@theavocadoman.com'
        path = p.sitegen.NEWSLETTER_PAGE
        page = {path: f'<a href="mailto:{address}">{address}</a>'.encode()}
        forbidden = (address,)
        self.assertEqual(p.baseline_privacy(page, page, '', forbidden), [])
        self.assertEqual(p.baseline_privacy(page, {}, '', forbidden), ['email', 'owner'])
        changed = {path: page[path] + b'<p>New text</p>'}
        self.assertEqual(p.baseline_privacy(changed, page, '', forbidden), ['email', 'owner'])
        elsewhere = {**page, 'index.html': address.encode()}
        self.assertEqual(p.baseline_privacy(elsewhere, elsewhere, '', forbidden), ['email', 'owner'])
        extra = {path: page[path] + b' private@gmail.com'}
        self.assertEqual(p.baseline_privacy(extra, extra, '', forbidden), ['email'])

    def test_privacy_finds_owner_contact_variants_in_files_and_commit_message(self):
        # Exact-string matching alone would miss reformatted numbers and chat addresses.
        # An unchanged public file still has to pass the owner check.
        forbidden = ('+1 202 555 0147', 'iMessage;-;owner@shop.example', '')
        contacts = ('202-555-0147', '(202) 555 0147', '+1.202.555.0147', '2025550147',
                    '12025550147', 'OWNER@Shop.Example', 'iMessage;-;owner@shop.example')
        controls = ('202-555-0148', 'shop.example', '202 555')
        for value in (*contacts, *controls):
            expected = value in contacts
            with self.subTest(value=value):
                page = {'index.html': value.encode()}
                self.assertEqual('owner' in p.privacy(page, page, '', forbidden), expected)
                self.assertEqual('owner' in p.privacy({}, {}, 'Publish: ' + value, forbidden), expected)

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
        self.assertEqual(request.get_header('User-agent'), 'hass-live-check/1 (+https://www.avoshack.com)')
        self.assertEqual(request.get_header('Accept'), '*/*')

    def test_release_config_is_closed_and_bounded(self):
        cfg = dict(siteCheckout='/fixture/site', siteRemote=p.REMOTE, liveUrl=p.URL, stopFile='/fixture/STOP')
        self.assertEqual(p.release_config(cfg)['dailyCap'], 10)
        for over in ({'extra': True}, {'dailyCap': True}, {'dailyCap': 51}, {'minIntervalSeconds': 59},
                     {'verifyMinutes': 61}, {'siteRemote': 'other'}, {'liveUrl': 'http://theavocadoman.com'}, {'liveUrl': 'https://avoshack.com'},
                     {'liveUrl': 'https://www.avoshack.com/'}, {'stopFile': 'relative'}):
            with self.subTest(over=over), self.assertRaises(ValueError): p.release_config({**cfg, **over})


def exif(value): return b'Exif\x00\x00MM\x00*\x00\x00\x00\x08Artist\x00' + value + b'\x00\x01\x02'


# Fake images around the exact byte runs found in the live site's images, with non-alphanumeric and digit neighbours.
def junk_jpg(extra=b''):
    return b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01' + extra + b'\x8fw@J.Wa\x03\xc1\x00w@J.Wa7\xffw@J.Wa'


def junk_webp(extra=b''):
    return b'RIFF\x02\x1b\x01\x00WEBPVP8 ' + extra + b'\xe2.@0y.Ty\x9a\x00.@0y.Ty3\x0c.@0y.Ty'


if __name__ == '__main__': unittest.main()
