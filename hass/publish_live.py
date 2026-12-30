"""Fixture-tested live release engine. Installing this module does not enable live use.
Attended operations: python3 -m hass.publish_live COMMAND --host host.json.
Attended session with `release.admitFile` (DESIGN 687-R4, R6 = DESIGN 697-R6): `admit <chat code|job-n card> --minutes N` puts
the writer's own FENCE (`release.fenceFile`) down and arms one generation for N (1-15) minutes, ending no later than
`release.sessionEnd`, disclosing nothing; `open --cutoff <instant>` then, under the admission lock, with STOP absent and only
strictly before the cutoff, the expiry and the session end (re-checked after every blocking step), moves ONLY the FENCE aside and
after that sends G one new card naming the change and `yes <card> <challenge>` (a fresh 128-bit challenge, stored only as its
hash), so no challenge exists before the window is open; only G's reply carrying that challenge can reserve it, once; `unadmit`
puts the FENCE back and revokes it. The emergency STOP is only read here, never created or cleared. `capability` reads the
policy, STOP, FENCE, the launch inputs and the admission without touching any publish path. At dispatch the
reserved generation and the exact verified commit are matched and spent under the admission lock, STOP, FENCE and the deadline are
checked, and one push of `<sha>:refs/heads/main`, leased on the journaled parent, goes from a gate-private repo to the fixed SSH
endpoint (pinned host key, the configured existing identity hard-linked into the launch folder, no ambient Git/SSH config), read
back with `ls-remote` in the same isolated context; the attended preflight reads the remote the same way, never through origin.
`baseline`, `retry` and `revert-last` are refused while admitFile is set.
"""
import argparse
import contextlib
import fcntl
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

if __package__ in (None, ''): sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # `python3 hass/publish_live.py` (runbook form)

from hass import conversation, design_check, editor, live_policy, migration_check, owner_answers, release_journal as journal, shelf, sitegen
from hass import held_challenge as held
from hass.content_model import load_and_validate

REMOTE = 'git@github-avocadoman:Grahammmm/theavocadoman-site.git'
URL = sitegen.ADDRESS
# The same Pages project also answers here. Accepted until G retires it, so the host's `liveUrl` can change after the install.
FORMER_URL = 'https://theavocadoman.com'
LIVE_URLS = (URL, FORMER_URL)
# The live check names itself and says what it accepts: Cloudflare answers the default "Python-urllib/x" agent with 403 on
# this site, and adds its analytics <script> to a page asked for without an Accept header (both seen 2026-11-28), so the
# check would never see a published change byte for byte and every release would end unconfirmed.
LIVE_CHECK_HEADERS = {'User-Agent': f'hass-live-check/1 (+{URL})', 'Accept': '*/*'}
# HASS-SITE-LOOK-1b: the published paths a design change may touch (design_check.DESIGN's storefront-mockup files and pages)
DESIGN_SITE = frozenset(p.removeprefix(sitegen.SITE_PREFIX) for p in design_check.DESIGN if p.startswith(sitegen.SITE_PREFIX))
PACIFIC = ZoneInfo('America/Los_Angeles')
LOG = logging.getLogger('hass.release')
BOOK_REASON = 'the website record needs G to check it'
# Attended sessions: with `admitFile` in the release block, only the one change the operator let through (exact change id and
# draft hash, short expiry, used once) can be applied; any other approved change, an expired or reused admission is refused.
NOT_ADMITTED = 'that change was not let through for this attended session'
ADMIT_MAX_MINUTES = 15
# DESIGN 687-R4 launch policy, fixed here: never derived from `origin`, an SSH alias or any Git/SSH config file.
LAUNCH_USER, LAUNCH_HOST, LAUNCH_PORT, LAUNCH_PATH = 'git', 'github.com', 22, '/Grahammmm/theavocadoman-site.git'
LAUNCH_URL = f'ssh://{LAUNCH_USER}@{LAUNCH_HOST}:{LAUNCH_PORT}{LAUNCH_PATH}'
LAUNCH_REF = 'refs/heads/main'
LAUNCH_HOST_KEY = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl'  # github.com, published
TRUSTED_GIT, TRUSTED_SSH = '/usr/bin/git', '/usr/bin/ssh'
LAUNCH_ENV = {'PATH': '/usr/bin:/bin', 'LANG': 'C', 'LC_ALL': 'C', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
              'GIT_TERMINAL_PROMPT': '0', 'GIT_ATTR_NOSYSTEM': '1', 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_PROTOCOL_FROM_USER': '0'}
SEALED_GIT_CONFIG = b'[core]\n\trepositoryformatversion = 0\n\tbare = true\n'  # the gate repo's whole config, re-checked per command
REMOTE_CHANGING = frozenset({'push'})  # git commands of the launch that can change the endpoint: each needs a guard


class LaunchRefused(Exception):
    """A guarded launch command was refused by its guard as the last step before spawning git: nothing was started. The
    argument is the release step to report ('stopped' or 'not-admitted')."""
CHALLENGE = re.compile(r'[0-9a-f]{32}')
UNDO_NOT_LIVE = 'that undo takes back a change that never went on the website from chat'  # HASS-SEC-2 (M1)
# The publish screen's email shape (stricter than live_policy.EMAIL, which checks typed owner text): a local part of 2 or more
# characters that begins and ends with a letter or digit, a domain whose labels begin and end with one, a final label of 2 or
# more letters, and no letter or digit touching either end. Random image bytes such as 'w@J.Wa' and '.@0y.Ty' do not fit.
SCREEN_EMAIL = re.compile(r'(?<![A-Za-z0-9])[A-Za-z0-9][A-Za-z0-9._%+-]*[A-Za-z0-9]'
                          r'@(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}(?![A-Za-z0-9])')
PATTERNS = dict(email=SCREEN_EMAIL, phone=live_policy.PHONE)
PATTERNS.update({name: re.compile(rx) for name, rx in {
    'pem': r'-----BEGIN', 'aws': r'AKIA[0-9A-Z]{16}', 'github': r'gh[pousr]_[A-Za-z0-9]{20,}',
    'key': r'sk-[A-Za-z0-9]{20,}', 'slack': r'xox[abp]-[A-Za-z0-9-]+', 'home': r'/home/[^\s"\x27]+',
    'loopback': r'127\.0\.0\.1', 'database': r'[\w./-]*\.sqlite3', 'chat': r'iMessage;[^\s"\x27]*'}.items()})


# DESIGN 698-R3 (reports: ASTRA-PUBLISH-GATE-R6B): `fenceFile` is only a locator, `<private folder>/hass-fence/FENCE`; `FENCE`
# is a reserved spelling, never a file that is read or created. The writer's namespace `hass-fence` holds only create-only
# generation markers: ARMED.<g> at arming, OPEN.<g> at the grant, CLOSED.<g> (a permanent veto) at any close. Each is an
# empty private regular file made by ONE exclusive create; the writer never renames, replaces, truncates or removes anything
# in it, so no other entry can ever be lost. Any other entry (including the v1 FENCE / .FENCE.* / lifted.* files) closes it.
FENCE_NAME = 'FENCE'
FENCE_DIR = 'hass-fence'
MARKER = re.compile(r'(ARMED|OPEN|CLOSED)\.([0-9a-f]{32})')
GENERATION = re.compile(r'[0-9a-f]{32}')  # a fresh random 128-bit id per generation, distinct from the reply challenge
# R6b (the private held challenge card and its guarded sender) is not built yet: until it is, the attended window never
# discloses a challenge, and no reservation or launch is made (open, reserve and dispatch each refuse). Tests set it to
# exercise the physical transitions and the readers offline; it is never set in a release.
HELD_CARD_READY = False
# Admission fields fixed for a generation's whole lifetime: every window check compares them with the generation it expects.
BOUND = ('generation', 'fence_dir', 'change_id', 'draft_hash', 'code', 'chat', 'launch', 'armed_at', 'expires', 'challenge_sha',
         'cutoff', 'opened_at', 'card', 'queue_done_at', 'summary', 'nonce', 'site_commit')


def release_config(raw):
    keys = {'siteCheckout', 'siteRemote', 'liveUrl', 'stopFile', 'dailyCap', 'minIntervalSeconds', 'verifyMinutes', 'admitFile',
            'launchIdentity', 'sessionEnd', 'fenceFile'}
    if not isinstance(raw, dict) or set(raw) - keys or not keys - {'dailyCap', 'minIntervalSeconds', 'verifyMinutes', 'admitFile',
                                                                    'launchIdentity', 'sessionEnd', 'fenceFile'} <= raw.keys():
        raise ValueError('release')
    if 'admitFile' in raw and 'launchIdentity' not in raw: raise ValueError('launchIdentity')  # R4: the existing site key, named
    if 'admitFile' in raw or 'fenceFile' in raw:  # R6 (DESIGN 697-R6): the writer's own arming fence, never the emergency STOP
        fence = raw.get('fenceFile')
        if not isinstance(fence, str) or not Path(fence).is_absolute() or os.path.normpath(fence) != fence or 'admitFile' not in raw \
                or os.path.basename(fence) != FENCE_NAME or os.path.basename(os.path.dirname(fence)) != FENCE_DIR:
            raise ValueError('fenceFile')  # a reserved leaf in the writer's own namespace: never another file such as host.json
        others = [raw.get(k) for k in ('stopFile', 'admitFile', 'launchIdentity', 'siteCheckout')] + [str(raw['admitFile']) + '.lock']
        ns = os.path.dirname(fence)
        if any(isinstance(o, str) and (os.path.normpath(o) in (fence, ns) or os.path.dirname(os.path.normpath(o)) == ns)
               for o in others): raise ValueError('fenceFile')
    if 'sessionEnd' in raw:  # R6: the attended session's hard end (an instant with its offset); no admission outlives it
        try: journal.instant(raw['sessionEnd'])
        except (TypeError, ValueError): raise ValueError('sessionEnd') from None
    cfg = {'dailyCap': 10, 'minIntervalSeconds': 120, 'verifyMinutes': 15, **raw}
    for key, low, high in [('dailyCap', 1, 50), ('minIntervalSeconds', 60, 3600), ('verifyMinutes', 5, 60)]:
        if type(cfg[key]) is not int or not low <= cfg[key] <= high: raise ValueError(key)
    if cfg['siteRemote'] != REMOTE: raise ValueError('siteRemote')
    if cfg['liveUrl'] not in LIVE_URLS: raise ValueError('liveUrl')
    for key in ('siteCheckout', 'stopFile', *(k for k in ('admitFile', 'launchIdentity') if k in cfg)):
        if not isinstance(cfg[key], str) or not Path(cfg[key]).is_absolute(): raise ValueError(key)
    return cfg


# RFC 2606 / 6761 reserved names: an address here can never reach a person (a form placeholder such as you@example.com).
RESERVED_DOMAINS = ('example.com', 'example.org', 'example.net')
RESERVED_TLDS = ('example', 'test', 'invalid', 'localhost')


def reserved_address(value):
    """True only for an email whose domain is a reserved example domain, or a subdomain of one, in any letter case."""
    domain = value.rpartition('@')[2].lower().rstrip('.')
    return domain in RESERVED_DOMAINS or domain.endswith(tuple('.' + d for d in RESERVED_DOMAINS)) \
        or domain.rpartition('.')[2] in RESERVED_TLDS


# In a binary file (a NUL byte in the first 8 KB, or one of these extensions) an email counts only with a local part of 3 or
# more characters and one of these real top-level domains, so chance byte runs in an image cannot block a release while an
# address written into image metadata or a PDF is still caught.
BINARY_EXTENSIONS = ('jpg', 'jpeg', 'png', 'webp', 'gif', 'ico', 'woff', 'woff2', 'pdf', 'zip')
BINARY_TLDS = ('com', 'org', 'net', 'edu', 'gov', 'mil', 'io', 'us', 'co', 'uk', 'ca', 'info', 'biz', 'me', 'app', 'dev', 'ai')


def is_binary(text, path=''):
    return '\0' in text[:8192] or os.path.splitext(path)[1][1:].lower() in BINARY_EXTENSIONS


def pattern_hits(name, rx, text, path=''):
    if name == 'phone' and is_binary(text, path): rx = live_policy.PHONE_STRICT  # HASS-SEC-2 (M3): image bytes keep the strict shape
    hits = {m.group() for m in rx.finditer(text)}
    if name != 'email': return hits
    binary = is_binary(text, path)
    return {h for h in hits if not reserved_address(h) and (not binary or (
        len(h.partition('@')[0]) >= 3 and h.rpartition('.')[2].lower() in BINARY_TLDS))}


# HASS-SEC-2 (M3): an owner number is found in any format: every run of digits (with spaces, dots, dashes, brackets, slashes or
# a + between them) is read as its digits, and holds the number when it holds its last 10 digits (all of a shorter one).
DIGIT_RUN = re.compile(r'\d(?:[ \t.\-()/+]{0,3}\d)*')


def owner_needles(forbidden):
    """(exact values, owner numbers as digits, owner email addresses casefolded) for the owner addresses and chat ids."""
    exact, digits, emails = [], set(), set()
    for value in forbidden:
        if not value: continue
        exact.append(value)
        key = conversation.sender_key(value.rpartition(';-;')[2])  # a chat id names its address after ;-;
        if key and key.startswith('+'): digits.add(key[1:][-10:])
        elif key: emails.add(key)
    return exact, digits, emails


def owner_found(data, needles):
    exact, digits, emails = needles
    if any(value.encode() in data for value in exact): return True
    if not (digits or emails): return False
    text = data.decode('latin1')
    if emails and any(e in text.casefold() for e in emails): return True
    return bool(digits) and any(d in re.sub(r'\D', '', m.group()) for m in DIGIT_RUN.finditer(text) for d in digits)


def privacy(files, baseline, message, forbidden=(), *, letter_change=None):
    """Compare values per path, never counts. Binary files are scanned too, with the stricter binary email rule above.
    Reserved example addresses are not personal."""
    from hass.newsletter import same_archive
    found = set()
    for path, data in {**{p: b for p, b in files.items() if baseline.get(p) != b}, '<commit>': message.encode()}.items():
        text, old = data.decode('latin1'), baseline.get(path, b'').decode('latin1') if path != '<commit>' else ''
        for name, rx in PATTERNS.items():
            if pattern_hits(name, rx, text, path) - pattern_hits(name, rx, old, path): found.add(name)
    # Apart from the unchanged, specifically approved newsletter mailbox, owner
    # identity is prohibited even in unchanged files (HASS-SEC-2, M3).
    needles = owner_needles(forbidden)
    for path, data in {**files, '<commit>': message.encode()}.items():
        if path == sitegen.NEWSLETTER_PAGE and (data == baseline.get(path) or
                same_archive(baseline.get(path), data, letter_change)):
            # Only the unchanged business address in the original published bytes.
            # Dynamic articles cannot contain an address. Keep scanning all other owner values.
            data = SCREEN_EMAIL.sub(lambda hit: ' ' if hit.group().casefold() == 'mike@theavocadoman.com'
                                    else hit.group(), data.decode('latin1')).encode('latin1')
        if owner_found(data, needles):
            found.add('owner')
    return sorted(found)


def baseline_privacy(files, published, message, forbidden=()):
    """Scan the full release, carrying forward only the reviewed business mailbox."""
    path = sitegen.NEWSLETTER_PAGE
    newsletter = files.get(path)
    previous = published.get(path)
    address = 'mike@theavocadoman.com'
    if newsletter is not None and (newsletter == previous or (
            sitegen.same_newsletter_signup(published, files) and newsletter.lower().count(address.encode()) == previous.lower().count(address.encode()))):
        text = newsletter.decode('latin1')
        text = SCREEN_EMAIL.sub(lambda hit: ' ' if hit.group().casefold() == address
                                else hit.group(), text)
        files = {**files, path: text.encode('latin1')}
    return privacy(files, {}, message, forbidden)


def sha(data): return hashlib.sha256(data).hexdigest()
def utcnow(): return datetime.now(timezone.utc)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs): raise ValueError('redirect')


KEPT = 'kept-copies'  # the reason of a live chat change whose removed files the host still serves at their old address
PROOF_FILES = 10  # the background live check reads at most this many files of a release, and as many removals


def fetch_live(url, base):
    target, allowed = urllib.parse.urlsplit(url), urllib.parse.urlsplit(base)
    if target.scheme != 'https' or target.netloc != allowed.netloc or target.username or target.fragment:
        raise ValueError('live-url')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(urllib.request.Request(url, headers=LIVE_CHECK_HEADERS), timeout=10) as response:
        data = response.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024: raise ValueError('live-size')
        return data


def manifest_code(files):
    """The confirm code of a build: every path with its bytes."""
    return sha(json.dumps({p: sha(b) for p, b in files.items()}, sort_keys=True).encode())[:12]


class LiveEditor(conversation.Editor):
    def __init__(self, state, release, host_dir, *, registry=None, clock=utcnow, sleep=time.sleep,
                 git=None, fetch=fetch_live):
        super().__init__(state, registry)
        self.cfg, self.root = release, Path(host_dir)
        self.books = journal.Books(self.root)
        self.wt = editor._load(state)[2]
        self.state_dir = state
        self.site = Path(release['siteCheckout'])
        self.clock, self.sleep, self.git_runner, self.fetch = clock, sleep, git, fetch
        self.conv = None
        self.settings = conversation.load_settings(Path(state))
        self.alerts = set()
        self.grant = None  # (change id, draft hash, expiry) of the admission spent by the transaction now in apply

    def git(self, *args, cwd=None):
        if self.git_runner: return self.git_runner(Path(cwd or self.site), *args)
        return subprocess.run(['git', '-C', str(cwd or self.site), *args], capture_output=True, timeout=60, check=True).stdout.decode().strip()

    def private_values(self):
        """Every owner address and chat id (Mike's and, with gIsOwner, G's): none may appear in a published file."""
        st = self.settings
        return (*st['ownerSenders'], st['ownerChat'], *st.get('ownerChats', ()), *st.get('gSenders', ()), st.get('gChat'))

    def alert(self, code):
        if code not in self.alerts:
            LOG.error('ALERTS %s', code)
            self.alerts.add(code)

    def load(self):
        try: out = self.books.load()
        except journal.BooksError:
            self.alert('release-books')
            raise
        self.alerts.discard('release-books')
        return out

    def stop_present(self):
        """The emergency STOP (operator, window guard, session timer). Present, or not provably absent, means stopped. The
        writer only reads it: no code path here creates, clears, replaces or truncates it (DESIGN 697-R6)."""
        try: os.lstat(self.cfg['stopFile'])
        except FileNotFoundError: return False
        except OSError: return True
        return True

    def stopped(self):
        """Veto-only compatibility reader (DESIGN 698-R3; also `clover/bundle.py:_paused`): True unless the window of the
        current admission is physically granted (its namespace, ARMED + OPEN, no CLOSED) and logically open, and then STOP,
        read LAST, is absent. It can never approve anything; every attended transaction runs its own bound check (`_window`)."""
        if self.attended():
            fact = self._read_admission()
            if not fact or fact['state'] in ('opening', 'revoked') or not fact.get('opened_at') or self._phase(fact) != 'open':
                return True
        return self.stop_present()

    # ---- Attended admission (DESIGN 687-R4: one G reply buys one launch) --------------------------------------------------
    # One private record per generation, every change of it under the admission lock shared by admit, open, unadmit and
    # dispatch: armed (operator: ARMED.<g> created in the bound namespace, a fresh generation bounded by the session end, no
    # challenge yet) -> opening (R6 `open`, STOP absent: the challenge hash and cutoff are persisted; this state authorizes
    # nothing) -> armed + opened_at (only after a fresh check following both journal fsyncs, the exclusive create of OPEN.<g>
    # and its syncs, and a second check; then one card is queued) -> reserved (in apply, by the one authenticated reply that
    # carried that challenge, after the card's delivery receipt) -> spent (at dispatch) | revoked (`unadmit`, re-arm, or any
    # late/failed opening: CLOSED.<g> created first). Writer code never touches the emergency STOP.
    # `session` lists this session's spent changes: an undo is admitted only for one of them.

    def attended(self): return 'admitFile' in self.cfg

    # ---- DESIGN 698-R3: create-only generation markers in the writer's own namespace ------------------------------------

    @staticmethod
    def _marker_ok(st):
        """A valid marker: an empty regular file of this user, mode exactly 0600, one link."""
        return stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o600 \
            and st.st_size == 0

    def _ns(self, create=False):
        """(fd, identity, markers) of the writer's namespace, resolved afresh from '/': every component down to the private
        parent opened with O_NOFOLLOW, the parent this user's own and not group/other accessible, then `hass-fence` itself
        (`create`: made by ONE exclusive mkdir, never adopted when it already exists), this user's own with mode exactly 0700.
        Every entry must be a valid marker named by the grammar; `markers` = {(kind, generation)}. `identity` = (dev, ino).
        OSError (KeyError: no fenceFile) when any of that cannot be shown."""
        path = self.cfg['fenceFile']
        parent, name = os.path.split(path)
        top, ns = os.path.split(parent)
        if not os.path.isabs(path) or os.path.normpath(path) != path or name != FENCE_NAME or ns != FENCE_DIR:
            raise OSError('fence-path')
        fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in [c for c in top.split('/') if c]:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = nxt
            pst = os.fstat(fd)
            if pst.st_uid != os.getuid() or stat.S_IMODE(pst.st_mode) & 0o077: raise OSError('fence-parent')
            if create:
                from hass.fence_bootstrap import create_directory
                nxt = create_directory(fd, ns)
            else:
                nxt = os.open(ns, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
            st = os.fstat(fd)
            if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700: raise OSError('fence-dir')
            markers = set()
            for entry in os.listdir(fd):
                found = MARKER.fullmatch(entry)
                if not found or not self._marker_ok(os.stat(entry, dir_fd=fd, follow_symlinks=False)): raise OSError('fence-stray')
                markers.add((found[1], found[2]))
            for other in (self.cfg['stopFile'], self.cfg.get('admitFile'), str(self.cfg.get('admitFile')) + '.lock',
                          self.cfg.get('launchIdentity')):
                if not isinstance(other, str): continue
                try: ost = os.stat(os.path.dirname(other))
                except FileNotFoundError: continue
                if (ost.st_dev, ost.st_ino) == (st.st_dev, st.st_ino): raise OSError('fence-alias')
        except BaseException:
            os.close(fd)
            raise
        return fd, (st.st_dev, st.st_ino), markers

    def _bootstrap(self):
        """First admission only (no admission record exists at all): make the namespace by one exclusive mkdir and return its
        identity; None when it already exists (never adopted, even empty) or cannot be made and shown valid."""
        try: fd, ident, markers = self._ns(create=True)
        except (OSError, KeyError): return None
        os.close(fd)
        return ident if not markers else None

    def _phase(self, fact):
        """The physical phase of `fact`'s generation in the namespace it is bound to: 'armed' (ARMED only), 'open' (ARMED +
        OPEN), 'closed' (any CLOSED) or None (another namespace folder, an impossible combination, unsafe or unknown storage).
        Markers of other generations are inert history."""
        try: fd, ident, markers = self._ns()
        except (OSError, KeyError): return None
        os.close(fd)
        if not fact or ident != tuple(fact.get('fence_dir') or ()): return None
        kinds = {kind for kind, gen in markers if gen == fact['generation']}
        if 'CLOSED' in kinds: return 'closed'
        return {frozenset({'ARMED'}): 'armed', frozenset({'ARMED', 'OPEN'}): 'open'}.get(frozenset(kinds))

    def _create_marker(self, identity, kind, generation):
        """The whole marker mutation primitive: ONE descriptor-relative O_CREAT|O_EXCL|O_NOFOLLOW create of `<kind>.<g>` in
        the bound namespace, the new file and the folder synced, then the folder re-resolved from '/' and the name proved to be
        that very file. Nothing is ever renamed, replaced, truncated or removed: an existing entry (EEXIST, even a perfect
        marker) is a refused create and stays exactly as it is; a failure after the create leaves the entry where it is."""
        try: fd, ident, _markers = self._ns()
        except (OSError, KeyError): return False
        try:
            if ident != tuple(identity): return False
            name = f'{kind}.{generation}'
            if not MARKER.fullmatch(name): return False
            f = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
            try:
                os.fchmod(f, 0o600)  # the file this call just made, whatever the umask did
                os.fsync(f)
                made = os.fstat(f)
            finally: os.close(f)
            os.fsync(fd)
        except OSError: return False
        finally: os.close(fd)
        try: fd, again, markers = self._ns()
        except (OSError, KeyError): return False
        try:
            now = os.stat(name, dir_fd=fd, follow_symlinks=False)
            return again == ident and (kind, generation) in markers and self._marker_ok(made) \
                and (now.st_dev, now.st_ino) == (made.st_dev, made.st_ino)
        except OSError: return False
        finally: os.close(fd)

    def _window(self, expect, states, phase, *, stop=True, after=None, until=None):
        """Order W (DESIGN 698-R3), the one window reader, called after the caller's blocking work: the admission re-read and
        matched with the generation the caller expects (every bound field it carries, state in `states`), the bound namespace
        walked for that generation's `phase`, then emergency STOP read LAST of all storage (`stop=False`: arming and closing,
        which STOP never blocks), then a fresh host clock sample, not behind `after`, strictly before `until` (default: the
        admission's expiry) and the session end. (now, fact, None) or (None, None, reason)."""
        fact = self._read_admission()
        if not fact or not expect or fact['state'] not in states \
                or any(expect.get(k) is not None and fact.get(k) != expect[k] for k in BOUND): return None, None, 'not-armed'
        if self._phase(fact) != phase: return None, None, 'fence'
        if stop and self.stop_present(): return None, None, 'stopped'  # after the blocking namespace walk: a STOP then wins
        now, end = self.clock(), self._session_end()
        if after is not None and now < after: return None, None, 'clock'  # unknown or regressing time is refused
        expires = journal.instant(fact['expires'])
        if end is None: return None, None, 'session-end'
        late = self._late(now, expires if until is None else until, expires, end)
        return (None, None, late) if late else (now, fact, None)

    def _close(self, fact):
        """The close row for a bound generation, under the admission lock: any local grant dropped, CLOSED.<g> created in
        that generation's own namespace, then the generation revoked durably (nonce cleared, spent history kept), attempted
        even when the marker cannot be made. True only when both are shown; a CLOSED that was already there is a veto, not a
        new receipt, except for a generation already proved closed and revoked before (read-only, idempotent)."""
        self.grant = None
        before = self._phase(fact)
        if fact['state'] == 'revoked':
            return before == 'closed' and fact.get('proved_close') == fact['generation']
        marked = before != 'closed' and self._create_marker(fact['fence_dir'], 'CLOSED', fact['generation'])
        retired = True
        if 'queue_done_at' in fact:  # R6b receipt-bearing generation, never an ordinary outbox ID
            try:
                db = self._conversation_db(write=True)
                retired = False
                if db is not None:
                    with contextlib.closing(db):
                        retired = held.invalidate(db, fact['card'], held.Binding(*(fact[k] for k in held.Binding._fields)))
            except (OSError, KeyError, ValueError, sqlite3.Error, editor.UnsafeState): retired = False
        revoked = {**fact, 'state': 'revoked', 'nonce': None, 'proved_close': None}
        try:
            journal.atomic(self.cfg['admitFile'], revoked)
            if not marked or not retired or self._phase(revoked) != 'closed': return False
            # Record proof only AFTER both vetoes are durable. A crash before this
            # receipt leaves a permanent veto, not authority to re-arm on restart.
            journal.atomic(self.cfg['admitFile'], {**revoked, 'proved_close': fact['generation']})
        except (OSError, ValueError, journal.BooksError): return False
        return True

    @contextlib.contextmanager
    def _admit_lock(self):
        fd = os.open(self.cfg['admitFile'] + '.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally: os.close(fd)

    def _admit_present(self):
        """Is anything at admitFile? Only ENOENT means absent. Every other error (EIO, EACCES, ...) raises: an admission that
        cannot be examined is 'unreadable', never 'absent' (os.path.lexists would answer False and `unadmit` would report
        `ok` with the window still open; `admit` would bootstrap a new generation over a record it never read)."""
        try: os.lstat(self.cfg['admitFile'])
        except FileNotFoundError: return False
        return True

    def _read_admission(self):
        """The admission record, or None: missing, linked, not the operator's, group/other-readable or malformed is None."""
        try:
            st = os.lstat(self.cfg['admitFile'])
            if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.getuid(): return None
            fact = json.loads(Path(self.cfg['admitFile']).read_text())
            armed, expires = journal.instant(fact['armed_at']), journal.instant(fact['expires'])
            if (not GENERATION.fullmatch(str(fact.get('generation'))) or fact.get('state') not in ('armed', 'opening', 'reserved', 'spent', 'revoked')
                    or not journal.CID.fullmatch(str(fact.get('change_id'))) or not isinstance(fact.get('draft_hash'), str)
                    or not isinstance(fact.get('code'), str) or not fact['code'] or not isinstance(fact.get('chat'), str)
                    or not isinstance(fact.get('launch'), dict) or not (fact.get('card') is None or type(fact['card']) is int)
                    or not isinstance(fact.get('session'), list) or not all(journal.CID.fullmatch(str(c)) for c in fact['session'])
                    or not (isinstance(fact.get('fence_dir'), list) and len(fact['fence_dir']) == 2
                            and all(type(v) is int for v in fact['fence_dir']))
                    or not armed < expires <= armed + timedelta(minutes=ADMIT_MAX_MINUTES)): return None
            # R6: a challenge (and so a card) exists only after `open`; opened_at lies inside the generation's own lifetime and
            # before its bound cutoff. `opening` (and a revoked opening) carries the hash but no opened_at and no card.
            opened, hexed = fact.get('opened_at'), re.fullmatch(r'[0-9a-f]{64}', str(fact.get('challenge_sha')))
            cutoff = None if fact.get('cutoff') is None else journal.instant(fact['cutoff'])
            if opened is None:
                if fact.get('card') is not None: return None
                if fact.get('challenge_sha') is not None and not (hexed and cutoff and fact['state'] in ('opening', 'revoked')): return None
            elif not (hexed and cutoff and armed <= journal.instant(opened) < min(expires, cutoff)): return None
            if fact['state'] == 'opening' and (opened is not None or not hexed or not cutoff): return None
        except (OSError, ValueError, KeyError, TypeError, AttributeError, journal.BooksError): return None
        return fact

    def _live_admission(self, fact, change_id, draft_hash, state):
        return bool(fact) and fact['state'] == state and (fact['change_id'], fact['draft_hash']) == (change_id, draft_hash) \
            and self.clock() < journal.instant(fact['expires'])

    def _owner_chats(self):
        st = self.settings
        return {st['ownerChat'], *st.get('ownerChats', ()), *((st['gChat'],) if st.get('gOwner') and st.get('gChat') else ())}

    def _conversation_db(self, write=False):
        path = Path(editor.open_state(self.state_dir)) / 'conversation.sqlite3'
        if not path.is_file(): return None
        db = sqlite3.connect(path if write else f'file:{path}?mode=ro', uri=not write, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def _owner_sender(self, sender, chat):
        """G's own chat takes only G's addresses; every other owner chat only the owner addresses (as the conversation checks)."""
        st, key = self.settings, conversation.sender_key(sender)
        if st.get('gOwner') and chat == st.get('gChat'): return key in st.get('gKeys', ())
        return key in st['ownerKeys']

    def approval(self, fact, chat):
        """The id of the one approvals row that carries this generation's challenge: written by the conversation's authenticated
        yes handler in the admission's own owner chat, from that chat's owner, naming the admitted card or undo code, for this
        change id and draft hash, after this generation's card was delivered to that chat (its outbox receipt) and before the
        admission expires, from a message id no other approval row carries; its draft is in state approved now. The message's
        provider send time is audit data, never authority. None when absent, ambiguous, reused or undelivered."""
        if not fact or ('queue_done_at' in fact and not fact.get('queue_done_at')): return None  # row never proved in time
        if not chat or chat != fact.get('chat') or chat not in self._owner_chats() or type(fact.get('card')) is not int:
            return None
        try:
            db = self._conversation_db()
            if db is None: return None
            try:
                if 'queue_done_at' in fact:  # R6b: the held card's own receipt (record_delivery after the provider's
                    # acknowledgment, state 'delivered'); a pickup handoff, a claim or an outbox row is never a receipt
                    when = held.delivered(db, fact['card'], held.Binding(*(fact[k] for k in held.Binding._fields)))
                    card = None if when is None else {'chat': fact['chat'], 'sent_at': when}
                else:
                    card = db.execute('SELECT chat, sent_at FROM outbox WHERE id = ?', (fact['card'],)).fetchone()
                rows = db.execute('SELECT id, sender, provider_id, approved_at, named, proof FROM approvals'
                                  ' WHERE change_id = ? AND draft_hash = ? AND chat = ?',
                                  (fact['change_id'], fact['draft_hash'], chat)).fetchall()
                waiting = db.execute("SELECT 1 FROM drafts WHERE change_id = ? AND draft_hash = ? AND chat = ? AND state = 'approved'",
                                     (fact['change_id'], fact['draft_hash'], chat)).fetchall()
                reused = {r['provider_id'] for r in db.execute('SELECT provider_id FROM approvals GROUP BY provider_id HAVING COUNT(*) > 1')}
            finally: db.close()
            if card is None or card['chat'] != chat or not card['sent_at']: return None  # no delivery receipt, no reservation
            armed, delivered = journal.instant(fact['armed_at']), journal.instant(card['sent_at'])
            expires, now = journal.instant(fact['expires']), self.clock()
            if not fact.get('opened_at') or not armed <= journal.instant(fact['opened_at']) <= delivered: return None  # R6
            fresh = [r['id'] for r in rows
                     if isinstance(r['proof'], str) and hmac.compare_digest(r['proof'], fact['challenge_sha'])
                     and isinstance(r['named'], str) and r['named'].casefold() == fact['code'].casefold()
                     and delivered <= journal.instant(r['approved_at']) <= now and journal.instant(r['approved_at']) < expires
                     and r['provider_id'] not in reused and self._owner_sender(r['sender'], chat)]
        except (OSError, ValueError, TypeError, KeyError, IndexError, sqlite3.Error, journal.BooksError, editor.UnsafeState): return None
        return fresh[0] if len(fresh) == 1 and waiting else None

    def admitted(self, change_id, draft_hash, chat=None):
        """True when not attended, or when an armed admission of exactly this change has G's challenge reply (see approval)."""
        if not self.attended(): return True
        fact = self._read_admission()
        if not self._live_admission(fact, change_id, draft_hash, 'armed') or not fact.get('opened_at'): return False
        if self.approval(fact, chat) is None: return False
        return self._window(fact, ('armed',), 'open')[2] is None  # W after the blocking chat-record reads

    def reserve_admission(self, change_id, draft_hash, chat):
        """armed -> reserved by this transaction (a fresh nonce kept in memory only), before the release record exists. A second
        apply, a retry or a restart holds no nonce, so it can never dispatch this generation. Refused while R6b is not built."""
        self.grant = None
        if not self.attended(): return True
        if not HELD_CARD_READY: return False
        with self._admit_lock():
            fact = self._read_admission()
            if not self._live_admission(fact, change_id, draft_hash, 'armed') or not fact.get('opened_at'): return False
            approval = self.approval(fact, chat)
            if approval is None: return False
            if self._window(fact, ('armed',), 'open')[2]: return False  # W after the blocking chat-record read
            nonce = secrets.token_hex(16)
            reserved = {**fact, 'state': 'reserved', 'nonce': nonce, 'approval_id': approval, 'reserved_at': self.clock().isoformat()}
            journal.atomic(self.cfg['admitFile'], reserved)
            if self._window(reserved, ('reserved',), 'open')[2]: return False  # W again before the grant is exposed
            self.grant = (fact['generation'], nonce)
        return True

    def push_allowed(self, j):
        """Early, cheap refusal: in an attended session only the transaction holding this generation's reservation, before its
        expiry, may go on to dispatch. A baseline, a retry or any other entry into the pipeline holds none."""
        if not self.attended(): return True
        if not HELD_CARD_READY: return False
        fact, grant = self._read_admission(), getattr(self, 'grant', None)
        return bool(grant) and j['kind'] != 'baseline' and self._live_admission(fact, j['change_id'], j['draft_hash'], 'reserved') \
            and (fact['generation'], fact.get('nonce')) == grant

    # ---- Sealed launch (R4): fixed endpoint, pinned host key, the existing identity, a gate-private repo, no ambient config --

    def launch_inputs(self):
        """Every input of an attended launch, from the fixed policy above and the configured existing identity, proved now: the
        trusted git and ssh are regular files no group/other can write; the identity is a private regular file of this user
        (named by its device, inode, size and change time, never read). None when any cannot be proved: no launch."""
        try:
            for binary in (TRUSTED_GIT, TRUSTED_SSH):
                st = os.lstat(binary)
                if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022 or st.st_uid not in (0, os.getuid()): return None
            path = self.cfg['launchIdentity']
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.getuid(): return None
        except (OSError, KeyError): return None
        return dict(url=LAUNCH_URL, ref=LAUNCH_REF, host_key=LAUNCH_HOST_KEY, git=TRUSTED_GIT, ssh=TRUSTED_SSH, identity=path,
                    identity_id=self._identity_id(st))

    @staticmethod
    def _identity_id(st):
        """Device, inode, size and modification time: the change time is left out because the launch context's own hard
        link to the file changes it."""
        return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]

    @contextlib.contextmanager
    def _launch_context(self, inputs):
        """A fresh private folder under the host's gate/ with an empty HOME, a known_hosts holding only the pinned key and an
        allowlisted environment; yields run(*git args, repo=None). Git reads no system, global or HOME config, no hooks and no
        URL rewrites; ssh reads no config file, agent, proxy or shared connection, and accepts only the pinned host key. The
        identity ssh opens is a hard link, inside that private folder, to the very file proved at arming (same device and
        inode, private to this user): replacing the configured path later cannot change what ssh reads. A link that
        cannot be made there (another file system) or does not match refuses the launch."""
        if inputs is None: raise OSError('launch-inputs')
        gate = self.root / 'gate'
        gate.mkdir(mode=0o700, exist_ok=True)
        if gate.is_symlink() or os.lstat(gate).st_mode & 0o077: raise OSError('gate')
        folder = Path(tempfile.mkdtemp(dir=gate))
        try:
            home, template, known, key = folder / 'home', folder / 'template', folder / 'known_hosts', folder / 'identity'
            home.mkdir(mode=0o700); template.mkdir(mode=0o700)
            os.link(inputs['identity'], key, follow_symlinks=False)
            st = os.lstat(key)
            if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.getuid() \
                    or self._identity_id(st) != inputs['identity_id']: raise OSError('identity')
            host = inputs['url'].split('@', 1)[1].split('/', 1)[0].rsplit(':', 1)[0]
            known.write_text(f"{host} {inputs['host_key']}\n")
            ssh = shlex.join([inputs['ssh'], '-F', '/dev/null', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                              '-o', f'UserKnownHostsFile={known}', '-o', 'GlobalKnownHostsFile=/dev/null', '-o', 'IdentitiesOnly=yes',
                              '-o', 'IdentityAgent=none', '-o', f"IdentityFile={key}", '-o', 'ControlMaster=no',
                              '-o', 'ControlPath=none', '-o', 'ProxyCommand=none', '-o', 'ProxyJump=none', '-o', 'ForwardAgent=no',
                              '-o', 'CanonicalizeHostname=no', '-o', 'UpdateHostKeys=no', '-o', 'PasswordAuthentication=no'])
            env = {**LAUNCH_ENV, 'HOME': str(home), 'GIT_SSH_COMMAND': ssh, 'GIT_SSH_VARIANT': 'ssh', 'GIT_TEMPLATE_DIR': str(template),
                   'GIT_CEILING_DIRECTORIES': str(folder)}
            # Every git command of the launch (preflight, reconciliation, push, readback) names this gate-private repo:
            # Git never discovers an enclosing repository, so no local config outside the gate can rewrite the endpoint.
            repo = folder / 'gate.git'
            try: subprocess.run([inputs['git'], 'init', '-q', '--bare', str(repo)], env=env, cwd=folder, capture_output=True,
                                timeout=60, check=True)
            except subprocess.SubprocessError as exc: raise OSError('gate-init') from exc  # nothing sent: no private repo
            (repo / 'config').write_bytes(SEALED_GIT_CONFIG)

            def run(*args, local=False, raw=False, guard=None):
                # A command that can change the endpoint cannot be run unguarded. Its guard is the LAST step before git is
                # spawned, after every other check and read of this function, so no I/O can sit between authorization and launch.
                if args[0] in REMOTE_CHANGING and guard is None: raise LaunchRefused('not-admitted')
                if repo.is_symlink() or (repo / 'config').read_bytes() != SEALED_GIT_CONFIG: raise OSError('gate-config')
                allow = ('-c', 'protocol.file.allow=always') if local else ('-c', 'protocol.ssh.allow=always')
                argv = [inputs['git'], '-c', 'protocol.allow=never', *allow, '-c', 'core.hooksPath=/dev/null',
                        '-c', 'credential.helper=', '--git-dir', str(repo), *args]
                if guard is not None and (refused := guard()): raise LaunchRefused(refused)
                out = subprocess.run(argv, env=env, cwd=folder, capture_output=True, timeout=60, check=True).stdout
                return out if raw else out.decode().strip()
            yield run, repo
        finally: shutil.rmtree(folder, ignore_errors=True)

    def _gate_commit(self, run, repo, j):
        """Copy the built site commit into the gate-private repo (fixed minimal config, never the checkout's) and verify it:
        exactly j's full SHA with the one parent j's site_before, and its changed paths exactly the release manifest with the
        same bytes plus the journaled removals, each present in that parent and absent from the commit. False when anything
        differs: no launch."""
        run('fetch', '-q', '--no-tags', '--no-recurse-submodules', str(self.site), '+HEAD:refs/gate/launch', local=True)
        commit, parent, removed = j['site_commit'], j['site_before'], set(j.get('removed', ()))
        if run('rev-parse', '--verify', 'refs/gate/launch^{commit}') != commit: return False
        if run('rev-list', '--parents', '-n', '1', commit).split() != [commit, parent]: return False
        changed = set(run('diff-tree', '--no-commit-id', '--name-only', '-r', '-z', parent, commit).split('\0')) - {''}
        if changed != set(j['manifest']) | removed: return False
        listed = lambda rev: set(run('ls-tree', '-r', '-z', '--name-only', rev).split('\0')) - {''}  # noqa: E731
        if removed - listed(parent) or removed & listed(commit): return False
        return all(sha(run('cat-file', 'blob', f'{commit}:{rel}', raw=True)) == digest for rel, digest in j['manifest'].items())

    def dispatch(self, j):
        """The sole caller of the site push. Attended: under the admission lock the built commit is copied into a fresh
        gate-private repo and verified (full SHA, single parent, changed paths and bytes), the reserved generation and the
        launch inputs bound at arming must match, the admission is marked spent (and this change added to the session), then STOP and
        the deadline are checked by the push's guard inside run(), after its config check, as the last step before git starts,
        and one push of exactly `<sha>:refs/heads/main`, leased on the journaled parent (refused unless the remote still holds
        it), goes to the
        fixed endpoint; `ls-remote` in the same context reads it back. Returns a not-published step (positive proof nothing
        was sent), True/False (pushed; read back exactly or not), or None (unattended: the push ran)."""
        if not self.attended():
            self.git('push', 'origin', j['site_commit'] + ':refs/heads/main')
            return None
        fact = self._read_admission()
        inputs = self.launch_inputs()
        if not fact or not self.push_allowed(j) or inputs is None or inputs != fact['launch']: return 'not-admitted'
        with contextlib.ExitStack() as stack:
            try: run, repo = stack.enter_context(self._launch_context(inputs))
            except OSError: return 'not-admitted'  # no private launch context: nothing was sent
            with self._admit_lock():
                try: verified = self._gate_commit(run, repo, j)
                except (OSError, subprocess.SubprocessError, ValueError): verified = False
                fact = self._read_admission()
                if not verified or not fact or not self.push_allowed(j) or self.launch_inputs() != fact['launch']: return 'not-admitted'
                if why := self._window(fact, ('reserved',), 'open')[2]:  # W before the spend
                    return 'stopped' if why in ('stopped', 'fence') else 'not-admitted'
                spent = {**fact, 'state': 'spent', 'site_commit': j['site_commit'], 'session': [*fact['session'], j['change_id']],
                         'spent_at': self.clock().isoformat()}
                journal.atomic(self.cfg['admitFile'], spent)
                self.grant = None  # spent: never re-armed or reused, even when the guard below refuses

                def guard():  # run() calls this as its last step before spawning git: W on this exact spent record
                    why = self._window(spent, ('spent',), 'open')[2]
                    return None if why is None else 'stopped' if why in ('stopped', 'fence') else 'not-admitted'
                # Fixed policy, in-process. The lease makes the endpoint update the ref only if it still holds the journaled
                # parent (an atomic old-value check); with the verified single parent that is a fast-forward, never a force.
                try: run('push', '--porcelain', '--no-verify', f"--force-with-lease={inputs['ref']}:{j['site_before']}",
                         inputs['url'], f"{j['site_commit']}:{inputs['ref']}", guard=guard)
                except LaunchRefused as refused: return refused.args[0]  # STOP or the deadline at the spawn: nothing was sent
                except OSError: return 'not-admitted'  # gate repo config changed or git not started: nothing was sent
            try: return self._read_back(run, inputs) == j['site_commit']
            except (OSError, subprocess.SubprocessError, ValueError): return False

    @staticmethod
    def _read_back(run, launch):
        """The one ref's SHA on the endpoint, read with `ls-remote` in the launch's own isolated context; ValueError unless the
        answer is exactly one line for that ref."""
        lines = run('ls-remote', launch['url'], launch['ref']).splitlines()
        if len(lines) != 1 or len(lines[0].split('\t')) != 2 or lines[0].split('\t')[1] != launch['ref']: raise ValueError('ls-remote')
        return lines[0].split('\t')[0]

    ATTENDED_REFUSED = ('baseline', 'retry', 'revert-last')  # entries into the publishing pipeline with no admission of their own

    def admit(self, ref, minutes=3):
        """Operator: arm one generation for `minutes` (1..15), ending no later than `release.sessionEnd`, for the change behind
        `ref`, a waiting chat draft code (also an undo of a change spent in this session) or a delivered listing card
        `<job>-<n>`. A bare change id is refused. DESIGN 698-R3: the earlier generation is retired first (CLOSED.<old> in its
        own namespace + revoked; nothing new when that cannot be shown); the very first admission makes the namespace by one
        exclusive mkdir (an existing one is never adopted); then ARMED.<new> is created exclusively and the record installed.
        STOP may be present. Arming discloses nothing (R6): no challenge and no card exist until `open`, and never counts as
        a yes."""
        if not self.attended(): return {'result': 'refused', 'reason': 'no-admit-file'}
        if type(minutes) is not int or not 1 <= minutes <= ADMIT_MAX_MINUTES: return {'result': 'refused', 'reason': 'minutes'}
        if journal.CID.fullmatch(str(ref or '')): return {'result': 'refused', 'reason': 'bare-id'}
        end = self._session_end()
        if end is None: return {'result': 'refused', 'reason': 'session-end'}
        found = self._waiting_ref(ref)
        if not found: return {'result': 'not-found'}
        change_id, draft_hash, chat, summary = found
        with self.books.lock() as held:
            if not held: return {'result': 'busy'}
            try: _books, entries = self.load()
            except journal.BooksError: return {'result': 'refused'}
            if any(j['state'] not in journal.CLOSED for j in entries): return {'result': 'open-release'}
            if any(j['change_id'] == change_id for j in entries): return {'result': 'refused', 'reason': 'already-released'}
            draft = self.show(change_id).get('draft')
            if not draft or draft.get('draft_hash') != draft_hash: return {'result': 'not-found'}
            launch = self.launch_inputs()
            if launch is None: return {'result': 'refused', 'reason': 'launch'}
            with self._admit_lock():
                try: exists = self._admit_present()
                except OSError: return {'result': 'refused', 'reason': 'admission'}  # cannot tell: never treat as absent
                previous = self._read_admission()
                if exists and previous is None: return {'result': 'refused', 'reason': 'admission'}  # unreadable: never replaced
                session = (previous or {}).get('session', [])
                if live_policy.is_undo(draft) and not all(cid in session for cid in live_policy.undone(draft)):
                    return {'result': 'refused', 'reason': 'undo-not-this-session'}
                now = self.clock()
                expires = now + timedelta(minutes=minutes)
                if expires > end: return {'result': 'refused', 'reason': 'session-end'}  # nothing armed; any earlier one stands
                if previous:  # re-arm: the earlier generation is retired first and never exposed by a failed attempt
                    if not self._close(previous): return {'result': 'refused', 'reason': 'fence'}
                    ident = tuple(previous['fence_dir'])
                else: ident = self._bootstrap()
                if not ident: return {'result': 'refused', 'reason': 'fence'}
                gen = secrets.token_hex(16)
                if not self._create_marker(ident, 'ARMED', gen): return {'result': 'refused', 'reason': 'fence'}
                fact = dict(generation=gen, change_id=change_id, draft_hash=draft_hash, code=str(ref), chat=chat,
                            summary=summary, challenge_sha=None, launch=launch, card=None, session=session, state='armed',
                            armed_at=now.isoformat(), expires=expires.isoformat(), opened_at=None, cutoff=None, nonce=None,
                            fence_dir=list(ident))  # the namespace folder this generation is bound to
                if self._phase(fact) != 'armed': return {'result': 'refused', 'reason': 'fence'}
                journal.atomic(self.cfg['admitFile'], fact)
                if why := self._window(fact, ('armed',), 'armed', stop=False)[2]:
                    self._close(fact)
                    return {'result': 'refused', 'reason': why}
            return {'result': 'ok', 'change_id': change_id, 'code': str(ref), 'expires': fact['expires'], 'generation': fact['generation']}

    def _session_end(self):
        try: return journal.instant(self.cfg['sessionEnd'])
        except (KeyError, TypeError, ValueError): return None

    @staticmethod
    def _late(now, until, expires, end):
        """Why `now` is not strictly inside D = min(step cutoff, expiry, session end) (with expiry <= session end), or None."""
        if not now < expires: return 'expired'
        if not now < until: return 'cutoff'
        if expires > end or not now < end: return 'session-end'
        return None

    def _close_opening(self, fact, reason):
        """Fail closed, still under the admission lock: the close row (CLOSED.<g>, then revoked; STOP never touched).
        `closed` is False when either cannot be shown: the session then holds for attended reconciliation and nothing claims
        the window was restored."""
        closed = self._close(fact)
        if not closed: self.alert('open-not-closed')
        return {'result': 'refused', 'reason': reason, 'closed': closed}

    def open_window(self, cutoff):
        """Operator (R6, DESIGN 697-R6 with 698-R3's grant): open the window for the armed generation and only then disclose
        its challenge. Refused with nothing changed while R6b (the held card) is not built, or unless the generation is armed
        and never opened and now is strictly before D = min(the step's `cutoff`, its expiry, the session end). All under the
        admission lock, every check in order W (`_window`): entry (ARMED only, STOP absent; else closed); the challenge hash and
        cutoff persisted as `opening` (authorizes nothing) and checked after both journal fsyncs; OPEN.<g> created by one
        exclusive create and synced, checked again (that host sample becomes `opened_at`); armed + opened_at persisted and
        checked; one card queued; the card id persisted and checked once more. Any late or failed step after entry closes the
        generation (CLOSED.<g> + revoked)."""
        if not self.attended(): return {'result': 'refused', 'reason': 'no-admit-file'}
        if not HELD_CARD_READY: return {'result': 'refused', 'reason': 'held-card'}  # R6b: no challenge is ever disclosed yet
        try: until = journal.instant(cutoff)
        except (TypeError, ValueError): return {'result': 'refused', 'reason': 'cutoff'}
        if self._session_end() is None: return {'result': 'refused', 'reason': 'session-end'}
        with self._admit_lock():
            fact = self._read_admission()
            if not fact or fact['state'] != 'armed' or fact.get('opened_at') is not None: return {'result': 'refused', 'reason': 'not-armed'}
            now, _cur, why = self._window(fact, ('armed',), 'armed', until=until)
            if why in ('expired', 'cutoff', 'session-end', 'clock'): return {'result': 'refused', 'reason': why}
            if why: return self._close_opening(fact, why)  # STOP stays; this generation is not resumed
            challenge = secrets.token_hex(16)
            fact = {**fact, 'state': 'opening', 'challenge_sha': sha(challenge.encode()), 'cutoff': until.isoformat()}

            def step(record, states, phase, after):
                try: journal.atomic(self.cfg['admitFile'], record)
                except (OSError, ValueError, journal.BooksError): return None, 'admission'
                sample, _f, why = self._window(record, states, phase, after=after, until=until)
                return sample, why
            sample, why = step(fact, ('opening',), 'armed', now)  # 1. prepared, still fenced: W after both journal fsyncs
            if why: return self._close_opening(fact, why)
            if not self._create_marker(fact['fence_dir'], 'OPEN', fact['generation']): return self._close_opening(fact, 'fence')
            opened, _f, why = self._window(fact, ('opening',), 'open', after=sample, until=until)  # 2. after OPEN + syncs
            if why: return self._close_opening(fact, why)
            fact = {**fact, 'state': 'armed', 'opened_at': opened.isoformat()}
            sample, why = step(fact, ('armed',), 'open', opened)  # 3. the open record is durable
            if why: return self._close_opening(fact, why)
            card = self._queue_held(fact, challenge, sample)  # R6b: one private row, committed under the lock; never the outbox
            if card is None: return self._close_opening(fact, 'card')
            # The row is durable but not yet proved in time. W is read against the open record as it stands on disk (no card
            # yet); a veto here closes the generation AND tombstones the row, since `_close` retires every generation that
            # carries `queue_done_at` (proved or not).
            queued = {**fact, 'card': card, 'queue_done_at': None}
            done, _f, why = self._window(fact, ('armed',), 'open', after=sample, until=until)  # 4. post-commit sample (R6B order)
            if why: return self._close_opening(queued, why)
            fact = {**queued, 'queue_done_at': done.isoformat()}
            sample, why = step(fact, ('armed',), 'open', done)  # 5. row id + post-commit sample durable, still in time
            if why: return self._close_opening(fact, why)  # closed: that row's challenge reserves nothing
        return {'result': 'ok', 'code': fact['code'], 'expires': fact['expires'], 'generation': fact['generation'],
                'opened': fact['opened_at']}

    def _queue_held(self, fact, challenge, created_at):
        """R6b opening producer: this generation's one challenge, committed as a private `held_challenges` row on a dedicated
        connection (held_challenge.enqueue: UNIQUE(generation), durable journal, commit before return), under the caller's
        admission lock. `created_at` is the last proved host sample before the insert; the caller takes the post-commit
        sample. The row id, or None when it cannot be committed. Nothing is sent: `pickup_held` is the only reader of the
        plaintext, and only after its own window checks. No outbox row is ever written for an attended challenge."""
        db = None
        try:
            db = self._conversation_db(write=True)
            if db is None: return None
            binding = held.Binding(*(fact[k] for k in held.Binding._fields))
            return held.enqueue(db, binding, challenge, created_at)
        except (OSError, KeyError, ValueError, TypeError, sqlite3.Error, editor.UnsafeState): return None
        finally:
            if db is not None: db.close()

    def pickup_held(self, generation, handoff):
        """One synchronous handoff to a future authenticated pickup transport, NOT delivery.

        No CLI, worker or network caller yet. handoff must be the actual transport effect,
        pre-prepared, not an enqueue or callback that does more preparation. A provider
        acknowledgement must be checked separately before reservation. A lost response
        is uncertain; a consumed claim cannot be replayed, even in another process.
        """
        if not HELD_CARD_READY or not self.attended(): return {'result': 'refused', 'reason': 'held-card'}
        with self._admit_lock():
            f = self._read_admission()
            if not f or f['generation'] != generation or f['state'] != 'armed' or not f.get('queue_done_at'):
                return {'result': 'refused', 'reason': 'not-open'}  # never close someone else's generation
            try:
                binding = held.Binding(*(f[k] for k in held.Binding._fields))
                done, until = journal.instant(f['queue_done_at']), journal.instant(f['cutoff'])
                db = self._conversation_db(write=True)
                if db is None: return self._close_opening(f, 'card')
                with contextlib.closing(db):
                    row = held.pickup_row(db, f['card'], binding)
                    if not row or row[0] not in ('held', 'claimed', 'delivered'): return self._close_opening(f, 'no-fresh-card')
                    state, created, token = row
                    if (binding.chat not in self._owner_chats() or not CHALLENGE.fullmatch(token)
                            or not hmac.compare_digest(sha(token.encode()), f['challenge_sha'])
                            or not journal.instant(f['opened_at']) <= journal.instant(created) <= done < until):
                        return self._close_opening(f, 'card-proof')
                    sample, _, why = self._window(f, ('armed',), 'open', after=done, until=until)
                    if why: return self._close_opening(f, why)
                    # Only a still-eligible consumed row is a harmless duplicate. Leave its receipt alone.
                    if state != 'held': return {'result': 'refused', 'reason': 'already-' + state}
                    if not held.claim(db, f['card'], binding): return self._close_opening(f, 'claim')
                    claimed = held.pickup_row(db, f['card'], binding)
                    if not claimed or tuple(claimed) != ('claimed', created, token): return self._close_opening(f, 'claim')
                    text = f"To put this one change on the website ({f['summary']}), reply exactly: yes {binding.code} {token}"
                    _, _, why = self._window(f, ('armed',), 'open', after=sample, until=until)
                    if why: return self._close_opening(f, why)
                    try: handoff(binding.chat, text)
                    except Exception:  # response may already be on the wire; never log provider text or refund the claim
                        return {'result': 'uncertain', 'closed': self._close(f)}
                    return {'result': 'handed-off'}  # never call record_delivery from here
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, journal.BooksError, editor.UnsafeState):
                return self._close_opening(f, 'card-proof')

    def unadmit(self):
        """Revoke: the close row for the current generation (CLOSED.<g> in its own namespace, then revoked; the record keeps
        only this session's spent changes); a push already launched cannot be recalled. STOP is not touched. No admission:
        nothing to close; an unreadable admission is never removed or replaced (attended reconciliation)."""
        if not self.attended(): return {'result': 'refused', 'reason': 'no-admit-file'}
        with self._admit_lock():
            self.grant = None
            try: present = self._admit_present()
            except OSError: return {'result': 'refused', 'reason': 'admission'}  # cannot tell: never `ok`
            if not present: return {'result': 'ok', 'admission': None}
            fact = self._read_admission()
            if not fact: return {'result': 'refused', 'reason': 'admission'}
            closed = self._close(fact)
        return {'result': 'ok'} if closed else {'result': 'refused', 'reason': 'fence', 'revoked': self._read_admission() is not None
                                                and self._read_admission()['state'] == 'revoked'}

    def capability(self):
        """Read-only attended check for the runbook (no build, no publish path, no network): policy, the emergency STOP and the
        current generation's physical phase separately ('armed', 'open', 'closed', 'unsafe', or 'unknown' with no admission),
        whether every launch input can be proved now, and the admission's state. Opens and writes nothing."""
        fact = self._read_admission() if self.attended() else None
        shown = {k: fact.get(k) for k in ('state', 'code', 'expires', 'generation')} if fact else None
        if shown and fact: shown['cardQueued'], shown['opened'] = fact.get('card') is not None, fact.get('opened_at')
        launch = self.launch_inputs() if self.attended() else None
        fence = None if not self.attended() else (self._phase(fact) or 'unsafe') if fact else 'unknown'
        if shown and fact and fact['state'] == 'revoked':
            shown['closureProved'] = fence == 'closed' and fact.get('proved_close') == fact['generation']
        return {'result': 'ok', 'attended': self.attended(), 'stopped': self.stop_present(), 'fence': fence,
                'pushAttempts': 1 if self.attended() else 4,
                'launch': None if not self.attended() else {'url': launch['url'], 'ref': launch['ref']} if launch else 'refused',
                'admission': shown, 'sessionEnd': self.cfg.get('sessionEnd')}

    def _waiting_ref(self, ref):
        """(change id, draft hash, chat, summary) behind an owner-chat code still waiting for its yes, or behind the current
        delivered card `<job>-<n>` of a listing job whose card is out; None when absent, ambiguous, stale or in another chat."""
        if not isinstance(ref, str) or not ref: return None
        try:
            db = self._conversation_db()
            if db is None: return None
            try:
                job, _, n = ref.rpartition('-')
                if job and n.isdigit() and db.execute("SELECT 1 FROM sqlite_master WHERE name = 'npp_versions'").fetchone():
                    rows = db.execute("SELECT v.change_id, v.draft_hash, j.chat, 'listing card ' || ? AS summary FROM npp_versions v"
                                      " JOIN npp_jobs j ON j.job_id = v.job_id"
                                      " WHERE v.job_id = ? AND v.n = ? AND j.current_version = v.n AND j.state = 'card_out'"
                                      " AND v.state = 'delivered' AND v.delivered_at IS NOT NULL", (ref, job, int(n))).fetchall()
                else:
                    rows = db.execute("SELECT change_id, draft_hash, chat, summary FROM drafts WHERE code = ? AND state = 'proposed'", (ref,)).fetchall()
            finally: db.close()
        except (OSError, ValueError, sqlite3.Error, editor.UnsafeState): return None  # an unreadable chat record admits nothing
        if len(rows) != 1 or not rows[0]['change_id'] or not rows[0]['draft_hash'] or rows[0]['chat'] not in self._owner_chats(): return None
        return rows[0]['change_id'], rows[0]['draft_hash'], rows[0]['chat'], str(rows[0]['summary'] or 'the waiting change')[:160]

    def refuse(self, reason): return {'result': 'refused', 'reason': reason + '. The website is unchanged.'}

    def day(self): return self.clock().astimezone(PACIFIC).date().isoformat()

    def cap_used(self, books):
        return sum(journal.instant(p['at']).astimezone(PACIFIC).date().isoformat() == self.day() for p in books['pushes'])

    def interval(self, books):
        if books['latest_attempt']:
            wait = self.cfg['minIntervalSeconds'] - (self.clock() - journal.instant(books['latest_attempt'])).total_seconds()
            if wait > 0: self.sleep(wait)

    def site_state(self, head):
        """The checkout is clean at `head` and the site's main is `head`. Attended, the remote is read only through the fixed
        endpoint in the sealed launch context (remote()); nothing is fetched through the checkout's mutable origin."""
        if self.attended():
            if self.git('status', '--porcelain') or self.git('rev-parse', 'HEAD') != head or self.remote() != head:
                raise ValueError('site-state')
            return
        self.git('fetch', 'origin')
        if self.git('remote', 'get-url', 'origin') != self.cfg['siteRemote'] or self.git('status', '--porcelain'):
            raise ValueError('site-state')
        if self.git('rev-parse', 'HEAD') != head or self.git('rev-parse', 'origin/main') != head:
            raise ValueError('site-state')

    def tree(self):
        result = {}
        for rel in self.git('ls-files', '-z').split('\0'):
            if not rel: continue
            path = self.site / rel
            if any(p.is_symlink() for p in (path, *path.parents)) or not path.is_file(): raise ValueError('site-state')
            result[rel] = path.read_bytes()
        return result

    def _pending_counter(self, root, published=None):
        """Keep the old compact layout until the operator releases the new one as a baseline.
        Only the choice of static inputs changes. The entire rebuilt site must still match the checkout."""
        source = root / sitegen.SITE_PREFIX
        changes = sitegen.counter_card_layout(source)
        if not changes:
            return False
        if published is None:
            published = self.tree()
        return all(published.get(rel) == (source / rel).read_bytes() for rel in changes)

    def build(self, commit, today, cid, label, checks=False, keep_layout=False, writes=None):
        folder = self.root / 'build' / cid / label
        if folder.exists(): shutil.rmtree(folder)
        folder.mkdir(parents=True, mode=0o700)
        raw = subprocess.run(['git', '-C', str(self.wt), 'archive', commit], capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive: archive.extractall(folder, filter='data')
        if writes: sitegen.write_files(writes, folder)  # a change that is not saved yet
        content = load_and_validate(folder / 'hass/content', folder / 'storefront-mockup')
        if checks:
            if sitegen.stale_paths(content, folder) or migration_check.run_checks(folder)[0]: raise ValueError('build-check')
            subprocess.run([sys.executable, '-B', '-m', 'unittest', 'hass.tests.test_publish', 'hass.tests.test_content',
                            'hass.tests.test_style_no_commerce'], cwd=folder, capture_output=True, timeout=300, check=True)
        # A routine content release must never carry an unapproved redesign along with it; a baseline does so only when asked to keep it.
        keep = (label != 'baseline' or keep_layout) and self._pending_counter(folder)
        return sitegen.publish_files(content, folder, today=date.fromisoformat(today), preserve_counter=keep)

    def confirmed_baseline(self, j):
        """The baseline build the operator confirmed, or ValueError. The confirm code says which layout it was, so the publish step and a
        retry need no extra record. Bytes with another code are never published, also when a later day or a changed input made them:
        the release stops as not published, and after `unblock` a new baseline shows them for a new yes."""
        args = (j['writer_after'], j['today'], j['change_id'], 'baseline')
        for how in ({'checks': True}, {'keep_layout': True}):  # one commit: its checks run once
            files = self.build(*args, **how)
            if manifest_code(files) == j['code']: return files
        raise ValueError('confirmed-build')

    def baseline(self, books, cid):
        if books['last_build_today'] is None: raise ValueError('baseline-date')
        files = self.build(self.git('rev-parse', 'HEAD', cwd=self.wt), books['last_build_today'], cid, 'base')
        if files != self.tree(): raise ValueError('baseline')
        return files

    def locked_baseline(self, books, cid):
        """baseline() for callers outside a release step (the stock queue): under the release interlock, so a job admitted
        before `demo-lock on` reads no site checkout afterwards (DEMO-LOCK-1)."""
        with self.books.lock() as held:
            if not held: raise ValueError('busy')
            return self.baseline(books, cid)

    def _asker(self, j):
        """The owner chat whose yes started this release, as recorded in the release entry when that yes was applied (two owners
        can hold drafts with the same change_id, so the newest draft row is never used). An entry with no recorded chat (written
        before this field, or Graham's one-command revert) goes to ownerChat."""
        return j.get('chat') or self.settings['ownerChat']

    def open_release(self):
        """HASS-OWNERS-2: the owner chat whose release has not settled (any journal entry not closed), or None. An unreadable book\n        says None here: apply() refuses on it anyway, in plain words."""
        try: _books, entries = self.load()
        except (journal.BooksError, OSError, ValueError): return None
        return next((self._asker(j) for j in entries if j['state'] not in journal.CLOSED), None)

    def _has_draft(self, cid):
        db = getattr(self.conv, 'db', None)
        return bool(db and db.execute('SELECT 1 FROM drafts WHERE change_id = ?', (cid,)).fetchone())

    @staticmethod
    def _landed_change(entries, cid):
        return any(j['change_id'] == cid and j['kind'] == 'change' and j['state'] in journal.LANDED for j in entries)

    def went_live(self, change_id):
        """HASS-SEC-2 (M1): True only when the change went on the website through this engine (a change entry that landed).
        A change saved in private mode before live, one whose release failed, and an unreadable book are all False."""
        try: _books, entries = self.load()
        except (journal.BooksError, OSError, ValueError): return False
        return self._landed_change(entries, change_id)

    def _original_owner(self, j):
        """HASS-SEC-2 (L6): for an undo, the owner chat whose change it takes back (as recorded when that change went live), else None."""
        if j['kind'] != 'undo' or not j.get('orig'): return None
        orig = next((e for e in self.books.journals() if e['change_id'] == j['orig'] and e['kind'] == 'change'), None)
        return (self._asker(orig),) if orig else None

    def _summary(self, cid):
        """The chat summary of a change (what the owner was shown), or None."""
        db = getattr(self.conv, 'db', None)
        row = db.execute('SELECT summary FROM drafts WHERE change_id = ? ORDER BY row_id DESC LIMIT 1', (cid,)).fetchone() if db else None
        return row[0] if row else None

    def _code(self, cid):
        if self.conv:
            row = self.conv.db.execute('SELECT code FROM drafts WHERE change_id = ? ORDER BY row_id DESC LIMIT 1', (cid,)).fetchone()
            if row: return row[0]
        return cid[-4:]

    routes_chat = True  # the conversation passes the approving owner's chat, kept in the release entry

    def apply(self, change_id, draft_hash, chat=None):
        guard = getattr(self, 'environment_guard', None)
        if guard and (problem := guard(change_id)): return problem
        if not journal.CID.fullmatch(str(change_id)): return self.refuse('the change could not be read')
        with self.books.lock() as held:
            if not held: return self.refuse('another change is going live')
            if self.stopped(): return self.refuse('live changes are stopped right now')
            try:
                self._reconcile(notify=False)
                books, entries = self.load()
            except journal.BooksError: return self.refuse(BOOK_REASON)
            if any(j['state'] not in journal.CLOSED for j in entries): return self.refuse('the last change is not settled yet; G is checking it')
            if any(j['change_id'] == change_id for j in entries): return self.refuse('this change already has a release record')
            shown = self.show(change_id)
            draft = shown.get('draft')
            if not draft or draft.get('draft_hash') != draft_hash: return self.refuse('the draft no longer matches')
            if not self.admitted(change_id, draft_hash, chat): return self.refuse(NOT_ADMITTED)
            undo = bool(draft['ops']) and all(c['op'] == 'history.revert' for c in draft['ops'])
            # HASS-SEC-2 (M1): an undo may only take back a change that went live through this engine; a change saved in private
            # mode before live never passed the live gate, and its undo would publish the content it replaced, unchecked.
            if undo and not all(self._landed_change(entries, cid) for cid in live_policy.undone(draft)): return self.refuse(UNDO_NOT_LIVE)
            used = self.cap_used(books)
            if used >= self.cfg['dailyCap'] and not undo: return self.refuse(f"today's limit of {self.cfg['dailyCap']} live changes is reached; send it again tomorrow")
            self.interval(books)
            if self.stopped(): return self.refuse('live changes are stopped right now')
            if guard and (problem := guard(change_id)): return problem
            if reasons := live_policy.check(draft): return self.refuse('; '.join(reasons))
            try: self.site_state(books['last_site_commit'])
            except (ValueError, subprocess.SubprocessError, OSError):
                self.alert('site-state')
                return self.refuse('someone else changed the website repo; G must check')
            try:
                current = self.baseline(books, change_id)
                if self._pending_counter(self.wt, current):
                    # A CSS edit (or its undo) would change the source used to identify the
                    # old layout, silently pulling in shop.js after the writer was saved.
                    product = not undo and any(r.get('collection') == 'products' and r.get('after')
                                               for r in draft.get('records', []))
                    touches_css = False
                    if design := editor._design_call(Path(self.state_dir), draft['ops']):
                        checked = editor._design_compute(design, self.wt, Path(self.state_dir))
                        if checked['result'] != 'ok': return checked
                        touches_css = sitegen.SITE_PREFIX + 'style.css' in checked['paths']
                    if product or touches_css:
                        return self.refuse('the new card layout needs its own release first')
            except (ValueError, subprocess.SubprocessError, OSError):
                self.alert('baseline')
                return self.refuse("the website and Hass's copy differ; G must check")
            try: reason = self.stop_reason(change_id, draft, current, books['last_build_today'])
            except (ValueError, subprocess.SubprocessError, OSError): reason = 'the website could not be built with that change'
            if reason: return self.refuse(reason)
            # Re-read at the last moment (expiry and G's yes included) and reserve it before the release record exists: used once.
            if not self.reserve_admission(change_id, draft_hash, chat): return self.refuse(NOT_ADMITTED)
            j = dict(change_id=change_id, code=self._code(change_id), kind='undo' if undo else 'change',
                     orig=draft['ops'][0]['args']['changeId'] if undo else None, draft_hash=draft_hash,
                     writer_before=self.git('rev-parse', 'HEAD', cwd=self.wt), site_before=books['last_site_commit'],
                     today=self.day(), seq=self.books.next_seq(), push_attempts=[],
                     state='intent', notified=[], at=self.clock().isoformat(), **({'chat': chat} if chat else {}))
            self.books.write(j)
            result = super().apply(change_id, draft_hash)
            if result['result'] not in ('applied', 'already-applied'):
                self.books.write(j, 'not-applied')
                return result
            self.books.write(j, 'applied', writer_after=result['commit'])
            try: self.pipeline(j)
            finally: self.grant = None  # the reservation ends with this transaction, spent or not
            return result

    def message(self, j):
        suffix = f" undo of {j['orig']}" if j['kind'] == 'undo' else ''
        return f"hass live: {j['change_id']} ({j['code']}){suffix}" if j['kind'] != 'baseline' else f"hass baseline: {j['writer_after']}"

    def shelf_files(self, records, commit, trees):
        """The files of the public shelf (hass/shelf.py) a chat change may touch: for a food its own pages, its picture's cuts, the
        list and the site map; for the shop (its hours) the list; for a maker the list and the pages of its foods."""
        kinds = {r['collection'] for r in records}
        rows = [row for r in records if r['collection'] == 'products' for row in (r.get('before'), r.get('after')) if row]
        allowed = {'wares.js'} if kinds & {'products', 'store', 'makers'} else set()
        if rows: allowed.add(sitegen.SITEMAP)
        for row in rows:
            pictures = {tree[row['image']] for tree in trees if row.get('image') in tree}
            allowed |= {f'assets/shelf/{sha(data)[:16]}-{width}.webp' for data in pictures for width in (shelf.ON_SHELF, shelf.ALONE)}
        if 'makers' in kinds:
            makers = {r['key'] for r in records if r['collection'] == 'makers'}
            products = json.loads(self.git('show', f'{commit}:hass/content/products.json', cwd=self.wt))['products']
            rows += [row for row in products if row.get('producerKey') in makers]
        return allowed | {shelf.address(row).lstrip('/') + 'index.html' for row in rows}

    def explained(self, record, before, files, commit):
        """ValueError when a chat change (or its undo) alters a public file that does not belong to it. Returns whether it is a newsletter."""
        design = record.get('kind') == 'design'  # HASS-SITE-LOOK-1b: a look change (or its undo) changes design files only
        collections = set() if design else {r['collection'] for r in record.get('records', [])}
        allowed = set(DESIGN_SITE) if design else {'community.json'}
        if collections & {'products', 'store'}: allowed |= {'index.html', 'catalog-products.js', 'hike/index.html'}
        if 'store' in collections: allowed |= {'about/index.html', 'getting-here/index.html', 'policies/index.html', 'faq/index.html', sitegen.SITEMAP}
        from hass.newsletter import changed as letter_changed
        letter = any(letter_changed(r) for r in record.get('records', []))
        if letter: allowed.add(sitegen.NEWSLETTER_PAGE)
        if 'makers' in collections: allowed |= {'index.html', 'producers.js', 'catalog-products.js'}
        if collections & {'events', 'routeIdeas', 'club'}: allowed |= {'index.html', 'hike/index.html'}
        if collections & {'products', 'store', 'makers'} and b'data-shack-display=' in files.get('food/index.html', b''):
            allowed |= {'food/index.html', 'display.json'}  # projections of the same public catalog and specials
        for touched in record.get('records', []):
            for value in (touched.get('before'), touched.get('after')):
                if isinstance(value, dict):
                    image = value.get('image') or (value.get('homeImage') or {}).get('image')
                    if image: allowed.add(image)
        changed = {p for p in before.keys() | files.keys() if before.get(p) != files.get(p)}
        if 'wares.js' in files and max(len(changed & files.keys()), len(changed - files.keys())) <= PROOF_FILES:
            allowed |= self.shelf_files(record.get('records', []), commit, (before, files))
        if letter and (len(record['records']) != 1 or design or changed != {sitegen.NEWSLETTER_PAGE}):
            raise ValueError('mixed newsletter change')
        if any(p not in allowed and (design or not (p.startswith('assets/products/photo-') and p not in before)) for p in changed):
            raise ValueError('unexplained-diff')
        return letter

    def stop_reason(self, change_id, draft, current, built):
        """Why pipeline would stop this change of a website with the shelf, or None. Asked before anything is saved, with the same rule on
        the same build: a change stopped after the save holds every later one."""
        if 'wares.js' not in current or editor._design_call(Path(self.state_dir), draft['ops']): return None
        sdir, cfg, wt = editor._load(self.state_dir, create=False)
        out = editor._compute(draft['ops'], wt, cfg.get('settings', {}), self.registry, None, sdir, photo_attempts=draft.get('photo_attempts', {}))
        if out['result'] != 'ok': return None  # the editor's own apply says why
        head, today = self.git('rev-parse', 'HEAD', cwd=self.wt), self.day()
        before = current if built == today else self.build(head, today, change_id, 'before')
        files = self.build(head, today, change_id, 'new', writes=out['writes'])
        if files == before: return 'the website does not show that, so nothing would change there'
        try: self.explained({'records': out['records']}, before, files, head)
        except ValueError:
            many = sum(before.get(f) != files.get(f) for f in before.keys() | files.keys()) > PROOF_FILES
            return 'that changes many pages at once, so it has to be published by hand' if many else 'that changes more of the website than it should; G must check'
        return None

    def pipeline(self, j):
        guard = getattr(self, 'environment_guard', None)
        if guard and j['kind'] != 'baseline' and guard(j['change_id'], recorded=True):
            self.alert('env-gone')
            return
        # A built record is the durable intent for mirroring and committing locally.
        try:
            files = (self.confirmed_baseline(j) if j['kind'] == 'baseline'
                     else self.build(j['writer_after'], j['today'], j['change_id'], 'new', checks=True))
            old = self.tree()
            before = self.build(j['writer_before'], j['today'], j['change_id'], 'before')
            if j['kind'] != 'baseline':
                record = self.show(j['change_id']).get('change', {})
                letter = self.explained(record, before, files, j['writer_after'])
            scan = baseline_privacy if j['kind'] == 'baseline' else privacy
            carry = {}
            if j['kind'] != 'baseline' and letter and before.get(sitegen.NEWSLETTER_PAGE) == old.get(sitegen.NEWSLETTER_PAGE):
                carry["letter_change"] = record["records"][0]
            if scan(files, old, self.message(j), self.private_values(), **carry): raise ValueError('privacy')
            manifest = {p: sha(b) for p, b in files.items() if old.get(p) != b}
            removed = sorted(old.keys() - files.keys())  # e.g. an undo's photo no page refers to any more
            if not manifest and not removed: raise ValueError('empty-build')
            sitegen.write_files(files, self.root / 'build' / j['change_id'] / 'out')
        except (ValueError, OSError, subprocess.SubprocessError):
            self.fail(j, 'checks')
            return
        self.books.write(j, 'built', manifest=manifest, removed=removed)
        try:
            for rel in removed: (self.site / rel).unlink()
            sitegen.write_files(files, self.site)
            self.git('add', '-A')
            self.git('commit', '-s', '-m', self.message(j), '-m', 'Reviewed typed content change')
            commit = self.git('rev-parse', 'HEAD')
        except (ValueError, OSError, subprocess.SubprocessError):
            self.fail(j, 'commit')
            return
        self.books.write(j, 'committed', site_commit=commit)
        self.push(j)

    def fail(self, j, step):
        # Only called before any push or after positive proof of no delivery.
        self.git('reset', '--hard', j['site_before'])
        reason = {'stopped': 'live changes are stopped right now', 'not-admitted': NOT_ADMITTED}.get(step, 'the release checks did not finish')
        self.books.write(j, 'not-published', step=step, reason=reason)
        self.alert('not-published')

    def remote(self):
        """The site's main SHA: attended, read with `ls-remote` from the fixed endpoint in an isolated launch context (never
        through `origin`); otherwise through the checkout's origin."""
        if self.attended():
            try:
                with self._launch_context(self.launch_inputs()) as (run, _repo): return self._read_back(run, {'url': LAUNCH_URL, 'ref': LAUNCH_REF})
            except ValueError as exc: raise OSError('ls-remote') from exc
        return self.git('ls-remote', 'origin', 'refs/heads/main').split()[0]

    def landed(self, j, remote):
        if remote == j.get('site_commit'): return True
        if self.attended(): return False  # only the exact SHA counts; nothing is fetched through a mutable origin
        self.git('fetch', 'origin')
        # Verify an exact subject, never trust a substring grep of an unrelated message.
        subjects = self.git('log', 'origin/main', '--format=%s').splitlines()
        return self.message(j) in subjects

    def push(self, j):
        delays = (0,) if self.attended() else (0, 10, 30, 60)  # attended: one network attempt, never a retry
        for delay in delays:
            if delay: self.sleep(delay)
            if self.stopped():
                self.fail(j, 'stopped')
                return
            if not self.push_allowed(j):  # early refusal; dispatch re-checks everything at launch
                self.fail(j, 'not-admitted')
                return
            self.books.write(j, 'pushing', push_attempts=[*j['push_attempts'], self.clock().isoformat()])
            try:
                step = self.dispatch(j)
                if isinstance(step, str):  # refused before any push started: positive proof of no send
                    self.fail(j, step)
                    return
            except subprocess.CalledProcessError as exc:
                text = (exc.stderr or b'').decode(errors='replace') if isinstance(exc.stderr, bytes) else exc.stderr or ''
                # Only these connect-stage errors prove no send. A timeout is ambiguous.
                if re.search(r'connect to host [^\n]+: Connection refused|Could not resolve hostname', text):
                    if delay != delays[-1]: continue
                    self.fail(j, 'connect')
                    return
                self.books.write(j, 'unknown')
                return
            except (OSError, subprocess.SubprocessError):
                self.books.write(j, 'unknown')
                return
            if isinstance(step, bool): landed = step  # attended: read back in the launch's own isolated context
            else:
                try: landed = self.remote() == j['site_commit']
                except (OSError, subprocess.SubprocessError, IndexError): landed = False
            self.books.write(j, 'pushed' if landed else 'unknown', pushed_at=self.clock().isoformat())
            return

    @staticmethod
    def served_path(rel):
        # Cloudflare Pages 308-redirects /x/index.html to /x/ and /y.html to /y; request what it serves directly.
        if rel == 'index.html': return ''
        if rel.endswith('/index.html'): return rel[:-len('index.html')]
        if rel.endswith('.html'): return rel[:-len('.html')]
        return rel

    def live_url(self, rel, j):
        return self.cfg['liveUrl'] + '/' + urllib.parse.quote(self.served_path(rel), safe='/') + '?hass=' + j['change_id']

    def live_matches(self, j, *, visitor=False, limit=PROOF_FILES):
        """Check manifest bytes; a removal needs explicit absence at both visitor and probe URLs. More than `limit` files of one kind
        are never proved: that bounds the background check. The attended `resolve` passes None and reads every file, up to the first wrong one."""
        paths, removed = sorted(j['manifest']), sorted(j.get('removed', ()))
        matched = True
        for rel in paths[:limit]:
            if limit is None and not matched: return False
            try:
                probe = self.live_url(rel, j)
                for url in ((probe.partition('?')[0], probe) if visitor else (probe,)):
                    if sha(self.fetch(url, self.cfg['liveUrl'])) != j['manifest'][rel]: matched = False
            except (OSError, ValueError): matched = False
        for rel in removed[:limit]:
            probe = self.live_url(rel, j)
            for url in (probe.partition('?')[0], probe):
                try:
                    self.fetch(url, self.cfg['liveUrl'])
                    return False  # Any 200, including a fallback page, is not proof of absence.
                except urllib.error.HTTPError as exc:
                    with exc:
                        if exc.code not in (404, 410): return False
                except (OSError, ValueError): return False
        return matched and (limit is None or max(len(paths), len(removed)) <= limit)

    @staticmethod
    def standing(j, entries):
        """What proves every changed file of j today: (j with the newest released bytes of each, those a later release removed, whether
        any release landed later, whether each release that replaced or removed one is live). No file ever leaves the proof."""
        manifest, gone, settled = dict(j['manifest']), set(), True
        later = [e for e in entries if e['seq'] > j['seq'] and e['state'] in journal.LANDED]  # entries come in release order
        for e in later:
            for rel in j['manifest']:
                if rel in e['manifest']:
                    manifest[rel] = e['manifest'][rel]
                    gone.discard(rel)
                elif rel in e.get('removed', ()):
                    manifest.pop(rel, None)
                    gone.add(rel)
                else: continue
                settled = settled and e['state'] == 'live'
        return {**j, 'manifest': manifest}, sorted(gone), bool(later), settled

    def proved(self, j, entries, visitor, limit=PROOF_FILES):
        """live_matches for j as it should be served today; once a release landed later, always at both addresses."""
        now, gone, followed, settled = self.standing(j, entries)
        return settled and self.live_matches({**now, 'removed': [*j.get('removed', ()), *gone]}, visitor=visitor or followed, limit=limit)

    def kept_copies(self, j, entries):
        """The removed files the visitor address still serves, when an unconfirmed release waits only for its host to drop such kept
        copies; None when anything else is open or a check cannot be made, so None holds the next release. Cloudflare Pages serves
        a removed file at its exact old address for up to a week, per data centre, and no cache purge clears it. Proof: every
        changed file is right at both addresses, each removed file is gone at the probe address, and the visitor address answers
        gone or exactly bytes this site once published there (a page nobody opened since its last edit is kept as it was before).
        A baseline stays open until live_matches sees both addresses gone; a chat change closes on this proof (_reconcile)."""
        removed = j.get('removed') or []
        if j['state'] != 'unconfirmed' or not removed or max(len(removed), len(j['manifest'])) > PROOF_FILES: return None
        now, gone, _followed, _settled = self.standing(j, entries)  # a later release that is still open is judged here by itself
        if not self.live_matches({**now, 'removed': gone}, visitor=True): return None
        served = []
        for rel in removed:
            probe = self.live_url(rel, j)
            for url in (probe, probe.partition('?')[0]):
                try: data = self.fetch(url, self.cfg['liveUrl'])
                except urllib.error.HTTPError as exc:
                    with exc:
                        if exc.code not in (404, 410): return None
                    continue
                except (OSError, ValueError): return None
                if url == probe: return None
                try: past = subprocess.run(['git', '-C', str(self.site), '--no-replace-objects', 'log', '--format=', '--raw', '--no-abbrev', '--no-renames',
                                            j['site_before'], '--', rel], capture_output=True, check=True, text=True, timeout=60).stdout
                except (OSError, subprocess.SubprocessError): return None
                blob = hashlib.sha1(b'blob %d\0' % len(data) + data, usedforsecurity=False).hexdigest()  # Git's own name for these bytes
                if blob not in {line.split()[3] for line in past.splitlines() if line.startswith(':')}: return None
                served.append(rel)
        return served

    def _reverted_matches(self, j):
        """Build the reverse proof from pinned Git objects, not mutable checkout bytes or forward digests."""
        before, after = j['site_before'], j['site_commit']
        if self.git('--no-replace-objects', 'rev-list', '--parents', '-n', '1', after).split() != [after, before]:
            return False
        raw = self.git('--no-replace-objects', 'diff-tree', '-r', '--no-commit-id', '--raw', '--no-renames',
                       '--no-abbrev', '-z', before, after)
        fields = raw.rstrip('\0').split('\0') if raw else []
        changes = dict(zip(fields[1::2], fields[::2], strict=True))
        removed = set(j.get('removed', ()))
        if not changes or changes.keys() != j['manifest'].keys() | removed:
            return False  # An empty or partial journal cannot prove the rollback.
        if len({self.served_path(rel) for rel in changes}) != len(changes):
            return False
        old_blobs, absent = {}, []
        regular = ('100644', '100755')
        for rel, detail in changes.items():
            old_mode, new_mode, old_blob, _new_blob, status = detail.removeprefix(':').split()
            if rel in removed:
                if status != 'D' or old_mode not in regular: return False
                old_blobs[rel] = old_blob
            elif status == 'A' and old_mode == '000000' and new_mode in regular:
                absent.append(rel)
            elif status == 'M' and old_mode in regular and new_mode in regular:
                old_blobs[rel] = old_blob
            else:
                return False
        # Git's usual helper returns text; hash the raw blob so binary files and trailing newlines survive.
        old = {rel: sha(subprocess.run(['git', '-C', str(self.site), '--no-replace-objects', 'cat-file', 'blob', oid],
                                      capture_output=True, check=True, timeout=60).stdout)
               for rel, oid in old_blobs.items()}
        probe_id = j['change_id'] + '-revert-' + uuid4().hex
        return self.live_matches({'change_id': probe_id, 'manifest': old, 'removed': absent}, visitor=True, limit=None)

    def _reconcile(self, notify=True):
        _books, entries = self.load()
        for j in entries:
            state, facts, fields = j['state'], {}, {}
            guard = getattr(self, 'environment_guard', None)
            if guard and j['kind'] != 'baseline' and guard(j['change_id'], recorded=True):
                self.alert('env-gone')
                continue
            if state == 'intent':
                recovery = super().recover()
                if recovery.get('result') != 'ok' or any(x['state'] == 'unresolved' for x in recovery.get('recovered', [])):
                    raise journal.BooksError('release-books')
                shown = self.show(j['change_id']).get('change', {})
                facts['applied'] = shown.get('state') == 'applied'
                if facts['applied']: fields['writer_after'] = shown['commit']
            elif state in ('pushing', 'unknown'):
                if j.get('next_check') and self.clock() < journal.instant(j['next_check']):
                    if notify: self.notify(j)
                    continue
                try:
                    remote = self.remote()
                    facts['landed'] = self.landed(j, remote)
                    if not facts['landed'] and remote == j['site_before']:
                        if j.get('observed_before'):
                            facts['before_twice'] = (self.clock() - journal.instant(j['observed_before'])).total_seconds() >= 120
                        else: fields['observed_before'] = self.clock().isoformat()
                    else: fields['observed_before'] = None
                except (OSError, subprocess.SubprocessError, IndexError): fields['observed_before'] = None
                fields['next_check'] = (self.clock() + timedelta(seconds=120 if fields.get('observed_before') else 600)).isoformat()
                if facts.get('landed'): fields['pushed_at'] = self.clock().isoformat()
            elif state in ('pushed', 'unconfirmed'):
                if state == 'unconfirmed' and j.get('checked_at') and (self.clock() - journal.instant(j['checked_at'])).total_seconds() < 600:
                    if notify: self.notify(j)
                    continue
                age = (self.clock() - journal.instant(j.get('pushed_at', j['at']))).total_seconds()
                facts['matches'] = self.proved(j, entries, visitor=False) if age <= 72 * 3600 else False
                # A chat change that only waits for the host to drop its kept copies is on the website: held open, it would refuse the
                # owner's every next change, its own undo included, for up to a week. The owner is told of the old address (notify).
                # As in proved, a release that replaced one of its files must be live first; kept_copies leaves that to its caller.
                if (not facts['matches'] and age <= 72 * 3600 and j['kind'] != 'baseline' and self.standing(j, entries)[3]
                        and self.kept_copies({**j, 'state': 'unconfirmed'}, entries)):
                    facts['matches'], fields['reason'] = True, KEPT
                facts['expired'] = age >= self.cfg['verifyMinutes'] * 60
                fields['checked_at'] = self.clock().isoformat()
                fields['unchecked'] = sorted(j['manifest'])[PROOF_FILES:]
            new, action = journal.decide(state, facts)
            if action == 'reset': self.git('reset', '--hard', j['site_before'])
            if new == 'not-published' and state != new: fields.update(step=action or 'interrupted', reason='the release was interrupted')
            if new != state or fields: self.books.write(j, new, **fields)
            if new in ('unknown', 'unconfirmed', 'not-published'): self.alert(new)
            if notify: self.notify(j)
        self._close_undone_chat_drafts()

    def notify(self, j):
        state = j['state']
        if not self.conv or state in j['notified']: return
        attachments, extra, flags = [], None, {}
        chat = self._asker(j)
        original = self._original_owner(j) if state == 'live' else None  # HASS-SEC-2 (L6): (owner chat, code) of the change undone
        if state == 'live' and j['kind'] == 'undo' and not self._has_draft(j['change_id']):
            text = owner_answers.LIVE_TAKEN_BACK  # Graham's one-command revert: there is no chat draft to point at
            if original: chat = original[0]  # ... told to the owner whose change it took back
        elif state == 'live':
            shot = self.conv.screenshot(j['change_id'])
            attachments = [shot] if shot else []
            # NPP-G S13: a listing's own live confirmation, with the address live_matches has just read
            posted = getattr(self.conv, 'npp_posted', lambda cid, site: None)(j['change_id'], self.cfg['liveUrl'])
            # The item link carries the product id on purpose (reply.posted checks its form); without ids_ok the voice
            # check turns the whole confirmation into voice.SAFE_LINE, so the owner never sees where his listing is.
            if posted: text, attachments, flags = posted, [], {'ids_ok': True}
            else:
                text = owner_answers.LIVE_SHOWN.format()
                text += ' ' + (owner_answers.LIVE_PICTURE if shot else owner_answers.LIVE_NO_PICTURE)
            if original and original[0] != chat:  # another owner's undo went live: the owner whose change it was is told too
                who = getattr(self.conv, '_who', lambda _chat: 'the owner')(chat)
                extra = (original[0], owner_answers.undone_by_other(who, self._summary(j['orig'])))
        elif state == 'not-published': text = owner_answers.LIVE_NOT_PUBLISHED.format(code=j['code'], reason=owner_answers.live_reason(j.get('reason')))
        elif state == 'unknown': text = owner_answers.LIVE_UNKNOWN.format(code=j['code'])
        elif state == 'unconfirmed': text = owner_answers.LIVE_UNCONFIRMED.format(code=j['code'])
        else: return
        if state == 'live' and j.get('reason') == KEPT: text += ' ' + owner_answers.LIVE_OLD_LINK
        if chat not in self.settings.get('ownerChats', (self.settings['ownerChat'],)): attachments = []  # G's chat is text only; every owner chat gets the picture
        self.conv.outbox.add(chat, text, attachments, **flags)
        if extra: self.conv.outbox.add(*extra, [])
        self.books.write(j, notified=[*j['notified'], state])

    def reconcile(self):
        with self.books.lock() as held:
            if not held: return
            try: self._reconcile()
            except journal.BooksError: return

    def revert_last(self):
        """Graham's one-command revert: the newest change that reached the website and has not been undone is put back by the
        same release path as an owner's undo (writer commit, build, checks, one push, live check). Not a rollback of the site
        repo: a new commit. Refuses while any release is open, while STOP is present and when the books are unreadable."""
        try: _books, entries = self.load()
        except journal.BooksError: return {'result': 'refused'}
        undone = {j['orig'] for j in entries if j['kind'] == 'undo' and j['state'] in journal.LANDED}
        target = next((j for j in reversed(entries) if j['kind'] == 'change' and j['state'] in journal.LANDED
                       and j['change_id'] not in undone), None)
        if target is None: return {'result': 'nothing-to-revert'}
        prepare = getattr(self, 'undo_preparer', None) or self.prepare
        made = prepare([{'op': 'history.revert', 'args': {'changeId': target['change_id']}}])
        if made.get('result') != 'ok': return {'result': 'refused'}
        draft = made['draft']
        out = self.apply(draft['change_id'], draft['draft_hash'])
        if out['result'] not in ('applied', 'already-applied'): return {'result': out['result'], 'reason': out.get('reason')}
        # The chat draft stays as it was until the undo is proved live (see _close_undone_chat_drafts, run by every reconcile).
        state = self.entry_state(draft['change_id'])
        fact = {'change_id': draft['change_id'], 'undid': target['change_id'], 'state': state}
        if state not in journal.LANDED: return {'result': state or 'unknown', 'reason': 'the change is still on the website', **fact}
        return {'result': 'ok', **fact}

    def entry_state(self, cid):
        return next((j['state'] for j in self.books.journals() if j['change_id'] == cid), None)

    def _close_undone_chat_drafts(self):
        """Graham's one-command revert has no chat draft of its own. Only when that undo is proved live is the chat draft it took
        back marked undone; a failed, unknown or unconfirmed undo leaves it as it was, and a restart picks it up here again."""
        try: _books, entries = self.load()
        except journal.BooksError: return
        for j in entries:
            if j['kind'] == 'undo' and j['state'] == 'live' and j.get('orig') and not self._has_draft(j['change_id']):
                self._close_chat_draft(j['orig'])

    def _close_chat_draft(self, cid):
        """Keep Mike's `history`/`status` honest: the chat draft that was undone by the operator is marked undone."""
        path = Path(editor.open_state(self.state_dir)) / 'conversation.sqlite3'
        if not path.is_file(): return
        import sqlite3
        db = sqlite3.connect(path, timeout=10)
        try:
            db.execute("UPDATE drafts SET state = 'reverted', reason = 'undone by Graham' WHERE change_id = ? AND state IN ('applied', 'verified')", (cid,))
            db.commit()
        finally: db.close()

    def operate(self, command, cid=None, confirm=None, resolution=None, from_remote=False, keep_layout=False):
        if 'admitFile' in self.cfg and command in self.ATTENDED_REFUSED: return {'result': 'refused', 'reason': 'attended-session'}
        if command == 'revert-last': return self.revert_last()
        with self.books.lock() as held:
            if not held: return {'result': 'busy'}
            entries = self.books.journals()
            if command == 'adopt':
                if any(j['state'] not in journal.CLOSED for j in entries): return {'result': 'open-release'}
                head = self.remote()
                self.site_state(head)
                if from_remote: found = None
                else:
                    timestamp = self.git('show', '-s', '--format=%cI', 'HEAD')
                    first = journal.instant(timestamp).astimezone(PACIFIC).date() - timedelta(days=1)
                    today = date.fromisoformat(self.day())
                    found, files = False, {}
                    for i in range(min(14, (today - first).days + 1)):
                        d = (first + timedelta(days=i)).isoformat()
                        files = self.build(self.git('rev-parse', 'HEAD', cwd=self.wt), d, 'adopt', 'base')
                        if files == self.tree(): found = d; break
                    if found is False: return {'result': 'differs', 'paths': len(files.keys() | self.tree().keys())}
                journal.atomic(self.root / 'publish.json', dict(anchor_site_commit=head, anchor_build_today=found,
                    anchor_seq=max([j['seq'] for j in entries] + [0]), anchor_at=self.clock().isoformat()))
                return {'result': 'adopted'}
            # A manual settlement must judge the named release itself. An
            # overdue background observation is not the operator's fresh receipt.
            if not (command == 'resolve' and resolution in ('live', 'reverted')):
                self._reconcile()
            books, entries = self.load()
            waiting = [j for j in entries if j['state'] not in journal.CLOSED]
            kept = {j['change_id']: self.kept_copies(j, entries) for j in waiting} if command in ('status', 'baseline') else {}
            if command == 'status': return {'result': 'ok', **books, 'caps_used': self.cap_used(books), 'open': [{'change_id': j['change_id'], 'state': j['state']} for j in waiting],
                                            'kept_copies': {cid: served for cid, served in kept.items() if served is not None}}
            if command == 'baseline':
                if self.stopped() or None in kept.values(): return {'result': 'held'}
                if self.cap_used(books) >= self.cfg['dailyCap']: return {'result': 'cap'}
                if confirm:
                    self.interval(books)
                    if self.stopped(): return {'result': 'held'}
                self.site_state(books['last_site_commit'])
                head = self.git('rev-parse', 'HEAD', cwd=self.wt)
                files = self.build(head, self.day(), 'baseline', 'baseline', checks=True, **({'keep_layout': True} if keep_layout else {}))
                if any(rel in files for j in waiting for rel in j['removed']): return {'result': 'held'}  # its absence could never be proved
                manifest = manifest_code(files)
                old = self.tree()
                risks = baseline_privacy(files, old, 'hass baseline: ' + head, self.private_values())
                if confirm != manifest or risks:
                    # The exact pages this baseline would publish (writer HEAD, today's date), for G to open and look at.
                    shown = self.root / 'build' / 'baseline-preview'
                    if shown.exists(): shutil.rmtree(shown)
                    shown.mkdir(parents=True, mode=0o700)
                    sitegen.write_files(files, shown)
                    changed, removed = sum(old.get(rel) != data for rel, data in files.items()), len(old.keys() - files.keys())
                    return {'result': 'preview', 'paths': len(files), 'privacy': risks, 'manifest': manifest, 'preview_dir': str(shown), 'writer_head': head,
                            'changed': changed, 'removed': removed, 'needs_resolve': max(changed, removed) > PROOF_FILES,  # True: it stays open until `resolve`
                            'kept_copies': kept,  # releases that stay open, each with the removed files its host still serves
                            'new_layout': not keep_layout and self._pending_counter(self.wt)}  # True: a card layout nobody released yet rides along
                cid = 'chg-' + sha((head + manifest + self.clock().isoformat()).encode())[:12]
                j = dict(change_id=cid, code=manifest, kind='baseline', orig=None, draft_hash=manifest, writer_before=head,
                    writer_after=head, site_before=books['last_site_commit'], today=self.day(), seq=self.books.next_seq(),
                    push_attempts=[], state='applied', notified=[], at=self.clock().isoformat())
                self.books.write(j)
                self.pipeline(j)
                return {'result': 'ok', 'change_id': cid, 'state': j['state']}
            if command == 'unblock' and cid is None:
                pending = [e for e in entries if e['state'] == 'not-published']
                if len(pending) == 1: cid = pending[0]['change_id']
            j = next((e for e in entries if e['change_id'] == cid), None)
            if not j: return {'result': 'not-found'}
            guard = getattr(self, 'environment_guard', None)
            if guard and j['kind'] != 'baseline' and guard(j['change_id'], recorded=True):
                self.alert('env-gone')
                return {'result': 'env-gone'}
            if command == 'retry':
                if j['state'] != 'not-published' or self.stopped(): return {'result': 'held'}
                if self.landed(j, self.remote()): return {'result': 'already-landed'}
                self.interval(books)
                if self.stopped(): return {'result': 'held'}
                self.site_state(j['site_before'])
                self.books.write(j, 'applied', today=self.day())
                self.pipeline(j)
            elif command == 'resolve':
                if j['state'] not in ('unknown', 'unconfirmed') or resolution not in ('live', 'reverted'): return {'result': 'wrong-state'}
                if resolution == 'reverted':
                    self.site_state(j['site_before'])
                    try:
                        confirmed = self._reverted_matches(j)
                    except (OSError, ValueError, subprocess.SubprocessError): confirmed = False
                    if not confirmed: return {'result': 'unconfirmed', 'change_id': cid}
                    self.site_state(j['site_before'])  # Git may have drifted while serving the proof.
                else:
                    try:
                        head = j['site_commit']
                        if any(e['site_before'] == head and e['state'] in journal.LANDED for e in entries): head = books['last_site_commit']
                        confirmed = self.remote() == head and self.proved(j, entries, visitor=True, limit=None) and self.remote() == head
                    except (OSError, ValueError, IndexError, subprocess.SubprocessError): confirmed = False
                    if not confirmed: return {'result': 'unconfirmed', 'change_id': cid}
                self.books.write(j, 'live' if resolution == 'live' else 'reverted')
            elif command == 'unblock':
                if j['state'] != 'not-published': return {'result': 'wrong-state'}
                self.site_state(books['last_site_commit'])
                self.baseline(books, cid)
                self.books.write(j, 'closed')
            return {'result': 'ok', 'change_id': cid, 'state': j['state']}


def main(argv=None):
    from hass import host
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('command', choices=['status', 'adopt', 'baseline', 'retry', 'resolve', 'unblock', 'revert-last', 'admit', 'unadmit',
                                        'capability', 'open'])
    ap.add_argument('change_id', nargs='?')
    ap.add_argument('--host', required=True)
    ap.add_argument('--confirm')
    ap.add_argument('--as', dest='resolution', choices=['live', 'reverted'])
    ap.add_argument('--from-remote', action='store_true')
    ap.add_argument('--keep-layout', action='store_true', help='baseline: leave the pending card layout out')
    ap.add_argument('--minutes', type=int, default=3)
    ap.add_argument('--cutoff')  # `open`: the step's latest-start instant with its offset, e.g. 2026-11-30T07:55:00-08:00
    args = ap.parse_args(argv)
    try:
        cfg = host.load_host(args.host)
        from hass.sandbox import policy
        mode = policy(cfg)
        if mode['hold'] or 'site' not in mode['live']:
            raise ValueError('sandbox')
        live = LiveEditor(cfg['state'], cfg['release'], Path(args.host).resolve().parent)
        # Recovery and retry validate each journal's recorded target before any target I/O.
        from hass.sandbox_editor import SiteEditor
        site = SiteEditor(cfg['state'], host.site_gate(cfg), lambda: live)
        live.environment_guard = site.check_environment
        live.undo_preparer = site.prepare  # the operator's undo carries the recorded target binding
        if args.command == 'admit': out = live.admit(args.change_id, args.minutes)
        elif args.command == 'unadmit': out = live.unadmit()
        elif args.command == 'open': out = live.open_window(args.cutoff)
        elif args.command == 'capability': out = live.capability()
        else: out = live.operate(args.command, args.change_id, args.confirm, args.resolution, args.from_remote, args.keep_layout)
        # CLI never emits paths, sender, owner text or push history.
        out = {k: v for k, v in out.items() if k not in ('pushes', 'latest_attempt')}
        code = 0 if out['result'] in ('ok', 'adopted', 'preview') else 1
    except (ValueError, OSError, subprocess.SubprocessError, host.HostConfigError): out, code = {'result': 'refused'}, 1
    print(json.dumps(out, sort_keys=True))
    return code


if __name__ == '__main__': sys.exit(main())
