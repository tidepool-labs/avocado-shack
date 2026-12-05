#!/usr/bin/env python3
"""MONDAY-PLAN rev 3 exact receipt read (read-only). Given G's card code (`<job>-<n>`, from the card) or a chat draft code
(4 hex, from an undo prompt) or a change id, print: the draft behind it (ops + record names; the admission check), its
release journal (state, kind, orig, site_before, site_commit), the site remote's main (git ls-remote) and, for every
manifest path, whether the SERVED bytes (liveUrl + path, fetched now) match the journal's sha256. Never writes; prints no
price, cost, stock or chat text.

usage: receipt_read.py --host HOST_JSON (--card CODE | --code CODE | --change-id CID) [--no-fetch]
"""
import argparse, hashlib, json, sqlite3, subprocess, sys, urllib.error, urllib.parse, urllib.request
from pathlib import Path


def ro(path):
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def change_id_for(state, args):
    if args.change_id: return args.change_id
    db = ro(Path(state) / 'conversation.sqlite3')
    try:
        if args.card:
            job, _, n = args.card.rpartition('-')
            row = db.execute('SELECT change_id FROM npp_versions WHERE job_id=? AND n=?', (job, int(n))).fetchone()
        else:
            row = db.execute('SELECT change_id FROM drafts WHERE code=? ORDER BY rowid DESC LIMIT 1', (args.code,)).fetchone()
    finally: db.close()
    if row is None or not row['change_id']: sys.exit('no change id for that code')
    return row['change_id']


def waiting(state):
    """The admission read: every code still waiting for a yes (chat drafts proposed + listing cards out), and the inbox."""
    db = ro(Path(state) / 'conversation.sqlite3')
    try:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat(timespec='seconds')
        rows = db.execute("SELECT code, expires_at FROM drafts WHERE state = 'proposed' ORDER BY rowid").fetchall()
        drafts = [r['code'] for r in rows if not r['expires_at'] or r['expires_at'] > now]  # an expired draft takes no yes
        expired = len(rows) - len(drafts)
        try:
            cards = [f"{r['job_id']}-{r['current_version']}" for r in db.execute(
                "SELECT job_id, current_version FROM npp_jobs WHERE state = 'card_out' ORDER BY rowid")]
        except sqlite3.OperationalError:
            cards = []  # the listing pipeline has never run here (its tables are made on first use)
    finally: db.close()
    inbox = ro(Path(state) / 'inbox.sqlite3')
    try: pending = inbox.execute("SELECT COUNT(*) FROM inbound WHERE state = 'pending'").fetchone()[0]  # as install_pending_work
    except sqlite3.Error as exc: pending = f'unreadable ({type(exc).__name__})'
    finally: inbox.close()
    return {'waiting': drafts + cards, 'expired_unanswered': expired, 'inbox_pending': pending}


def chat_code(state, cid):
    """The code G's chat knows a landed change by: `undo <this>` drafts history.revert of exactly this change."""
    db = ro(Path(state) / 'conversation.sqlite3')
    try: rows = [r['code'] for r in db.execute('SELECT code FROM drafts WHERE change_id=?', (cid,))]
    finally: db.close()
    return rows[0] if len(rows) == 1 else 'none (not a chat change)' if not rows else f'not unique ({len(rows)})'


def served_path(rel):  # as LiveEditor.served_path: Pages serves index.html at the folder
    return rel[:-len('index.html')] if rel.endswith('index.html') else rel


def changed_paths(release, j, cid, LiveEditor, fetch_live):
    """TODAY-TRIAL rev 2/3 (checker items 3): every path the change touched, from the site checkout's own diff of
    site_before..site_commit, read in BOTH forms an ordinary visitor or the cache can see: the exact public URL (no query) and a
    cache-busted `?hass=` probe. Added/changed paths must be served with the commit's bytes in both forms (MATCH); removed
    paths must answer 404/410 in both forms (GONE). Anything else (STILL-SERVED, DIFFERS, unreadable, or the two forms
    disagreeing) is not a proof. Read-only (git diff/show, HTTPS GET)."""
    co, a, b = release['siteCheckout'], j.get('site_before'), j.get('site_commit')
    diff = subprocess.run(['git', '-C', co, 'diff', '--no-renames', '--name-status', a, b], capture_output=True, text=True, timeout=30)
    if not a or not b or diff.returncode != 0: return {'(diff)': f'unreadable ({diff.returncode})'}
    res = {}
    for line in diff.stdout.splitlines():
        status, rel = line.split('\t', 1)
        public = release['liveUrl'] + '/' + urllib.parse.quote(LiveEditor.served_path(rel), safe='/')
        want = None
        if status != 'D':
            shown = subprocess.run(['git', '-C', co, 'show', f'{b}:{rel}'], capture_output=True, timeout=30)
            want = hashlib.sha256(shown.stdout).digest() if shown.returncode == 0 else b''
        verdicts = [one_form(fetch_live, url, release['liveUrl'], status, want) for url in (public, public + '?hass=' + cid + '-p')]
        res[rel] = verdicts[0] if verdicts[0] == verdicts[1] else f'split (public {verdicts[0]}, probe {verdicts[1]})'
    return res


def one_form(fetch_live, url, base, status, want):
    try:
        body = fetch_live(url, base)
    except urllib.error.HTTPError as exc:
        return 'GONE' if status == 'D' and exc.code in (404, 410) else f'unreadable (HTTPError {exc.code})'
    except (OSError, ValueError) as exc:
        return f'unreadable ({type(exc).__name__})'
    if status == 'D': return 'STILL-SERVED'
    return 'MATCH' if want and hashlib.sha256(body).digest() == want else 'DIFFERS'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', required=True)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--card'); g.add_argument('--code'); g.add_argument('--change-id')
    g.add_argument('--waiting', action='store_true', help='the admission read only')
    ap.add_argument('--no-fetch', action='store_true')
    ap.add_argument('--paths', action='store_true', help='also check every changed/removed path (needs fetch)')
    ap.add_argument('--tools', default=str(Path(__file__).resolve().parent / 'tools'), help='worktree whose hass/publish_live.py is used')
    args = ap.parse_args()
    host = json.loads(Path(args.host).read_text())
    release, state = host['release'], host['state']
    if args.waiting:
        print(json.dumps(waiting(state), indent=1, sort_keys=True))
        return
    cid = change_id_for(state, args)
    out = {'change_id': cid, 'approvals': host.get('approvals'), 'live': host.get('live'), 'dailyCap': release.get('dailyCap'),
           'chat_code': chat_code(state, cid)}
    draft_path = Path(state) / 'drafts' / f'{cid}.json'
    if draft_path.is_file():
        d = json.loads(draft_path.read_text())
        out['draft'] = {'ops': [c['op'] for c in d.get('ops', [])],
                        'reverts': [c['args'].get('changeId') for c in d.get('ops', []) if c['op'] == 'history.revert'],
                        'records': [(r.get('collection'), r.get('key'), (r.get('after') or {}).get('name'), (r.get('after') or {}).get('status'))
                                    for r in d.get('records', [])],
                        'env': (d.get('environment') or {}).get('env')}
    jpath = Path(args.host).resolve().parent / 'releases' / f'{cid}.json'
    if jpath.is_file():
        j = json.loads(jpath.read_text())
        out['journal'] = {k: j.get(k) for k in ('state', 'kind', 'orig', 'seq', 'today', 'site_before', 'site_commit', 'pushed_at', 'checked_at')}
        out['journal']['manifest_paths'] = len(j.get('manifest', {}))
        remote = subprocess.run(['git', 'ls-remote', release['siteRemote'], 'refs/heads/main'], capture_output=True, text=True, timeout=30)
        out['remote_main'] = remote.stdout.split()[0] if remote.returncode == 0 and remote.stdout else f'unreadable ({remote.returncode})'
        out['remote_is_site_commit'] = out['remote_main'] == j.get('site_commit')
        if not args.no_fetch:
            sys.path.insert(0, str(Path(args.tools).resolve()))
            from hass.publish_live import LiveEditor, fetch_live  # the engine's own live check: same URL form and fetch
            served = {}
            for rel, want in sorted(j.get('manifest', {}).items()):
                url = release['liveUrl'] + '/' + urllib.parse.quote(LiveEditor.served_path(rel), safe='/') + '?hass=' + cid
                try:
                    got = hashlib.sha256(fetch_live(url, release['liveUrl'])).hexdigest()
                    served[rel] = 'MATCH' if got == want else 'DIFFERS'
                except (OSError, ValueError) as exc: served[rel] = f'unreadable ({type(exc).__name__} {getattr(exc, "code", "")})'
            out['served'] = served
            out['served_all_match'] = bool(served) and all(v == 'MATCH' for v in served.values())
            if args.paths:
                out['paths'] = changed_paths(release, j, cid, LiveEditor, fetch_live)
                out['paths_all_ok'] = bool(out['paths']) and all(v in ('MATCH', 'GONE') for v in out['paths'].values()) \
                    and out['remote_is_site_commit']
    else:
        out['journal'] = None  # no release record: nothing was ever sent for this change
    print(json.dumps(out, indent=1, sort_keys=True))


if __name__ == '__main__':
    main()
