#!/usr/bin/env python3
"""Hass attended run-sheet rehearsal: run before asking for review of an attended run sheet.

Usage:  python3 scripts/hass/runbook_rehearse.py <runbook.md> [--json]
        -> PASS/FAIL table, exit 0 PASS / 1 FAIL / 2 cannot bind pins (no `T = main <40-hex>`)

The plan text is the only input; the named target T is read FROM the plan and every helper pin must bind to it. When it
cannot bind, the run stops with exit 2 BEFORE any probe or child process. Each static rule RBn names the review return it
reproduces. Executable probes X1-X7 (fixture runs at T on a disposable copy) are declared in PROBES; until a probe is
built it is reported NOT-RUN and counts as declared-but-not-run in the last line:
    REHEARSAL <harness sha256-12> <plan sha256-12> <pass>/<fail> <probes run>/<probes declared>
A review request is complete only with fail 0 and every declared probe run.
"""
import hashlib, io, json, re, sys
from datetime import timedelta

HEX = r'[0-9a-f]{7,40}'
TIME = re.compile(r'^\s*\|\s*([01]?\d|2[0-3]):([0-5]\d)\s*\|')          # B-table row with a clock cutoff
STEPNO = re.compile(r'^\s*\|\s*(\d+[a-z]?|-)\s*\|')                     # TODAY-TRIAL style step rows
A_ROW = re.compile(r'^\s*\|\s*R\d')                                     # section A rehearsal rows (evidence, not steps)
STOP_RM = re.compile(r'\brm\b[^`|]*?\s(?:\$S|S|"\$S"|\$\{S\}|STOP)(?:\s|$|`)')
MINUTES = re.compile(r'--minutes\s+(\d+)')
SPAN = re.compile(r'`([^`]+)`')


def hhmm(h, m):
    return timedelta(hours=int(h), minutes=int(m))


def fmt(td):
    s = int(td.total_seconds()); return '%02d:%02d' % (s // 3600 % 24, s // 60 % 60)


class Plan:
    def __init__(self, text):
        self.text = text
        self.lines = text.splitlines()
        self.T = self._named('T')
        self.OLD = self._named('OLD')
        self.rows = self._rows()
        self.start = self.rows[0]['t'] if self.rows and self.rows[0]['t'] is not None else None
        self.end = self._session_end()

    def _named(self, name):
        # The binding declaration is a FULL 40-hex `T = main <sha>` / `OLD = `<sha>``; the last such declaration wins (rev
        # rebind headers come later in the file). Short 8-hex mentions ("T = cf91d2f6 named" in GATE prose, "Old rev-3 T:")
        # are history/prose, never a binding - a plan that only has short pins cannot bind (exit 2), as in F15.
        found = None
        for m in re.finditer(r'(?<![A-Za-z])' + name + r'\s*=\s*(?:main\s+)?`?([0-9a-f]{40})\b', self.text):
            found = m.group(1)
        return found

    def install_step(self):
        """Text of the install step(s): rows/paragraphs that invoke the installer or define the install outcomes."""
        parts = []
        for n, line in enumerate(self.lines, 1):
            if re.search(r'runtime_release|--apply\b.*--target|RELEASED-VERIFIED|Install (T|only from)', line):
                parts.append((n, line))
        return parts

    def _rows(self):
        rows = []
        for n, line in enumerate(self.lines, 1):
            if A_ROW.match(line):
                continue
            m = TIME.match(line)
            if m:
                rows.append({'n': n, 't': hhmm(*m.groups()), 'text': line})
                continue
            if STEPNO.match(line) and '`' in line:
                rows.append({'n': n, 't': None, 'text': line})
        return rows

    def _session_end(self):
        m = re.search(r"on-calendar='[^']*?(\d\d):(\d\d):\d\d", self.text)
        if m:
            return hhmm(m.group(1), m.group(2))
        m = re.search(r'START\+(\d+):(\d\d)', self.text)
        if m and self.start is not None:
            return self.start + hhmm(m.group(1), m.group(2))
        timed = [r['t'] for r in self.rows if r['t'] is not None]
        return max(timed) if timed else None


# ---------------------------------------------------------------- rules: (id, READY lines reproduced, fn) -> list of findings
def rb1_pins(p):
    """RB1 PIN-CONSISTENCY (:200 item 1; F15 class): every OPERATIVE helper pin (tools-<hex> in the RR/OB/P helper
    definitions, stage-<hex>/target-<hex> inside step rows) must bind to the named T or OLD. Section A evidence rows and
    history prose may cite old pins; those are not operative."""
    if not p.T:
        return ['no binding `T = main <40-hex>` declaration in the plan (fail closed: nothing can bind)']
    out = []
    step_lines = {r['n'] for r in p.rows}
    for n, line in enumerate(p.lines, 1):
        if A_ROW.match(line) or re.search(r'\b(old rev|Old rev|previous|was|history|rev-\d T|does NOT have|does not have)\b', line):
            continue
        for m in re.finditer(r'\b(tools|stage|target)-(' + HEX + r')\b', line):
            kind, h = m.groups()
            if kind != 'tools' and n not in step_lines:
                continue
            if not (p.T.startswith(h) or (p.OLD and p.OLD.startswith(h))):
                f = 'line %d: operative helper pin %s is neither T=%s nor OLD=%s' % (n, m.group(0), p.T[:8], (p.OLD or '?')[:8])
                if f not in out:
                    out.append(f)
    return out


def rb2_unbound_reverse(p):
    """RB2 UNBOUND-REVERSE (:101 item 2, :105 item 2): a step row may not invoke revert-last / name-based hide."""
    out = []
    for r in p.rows:
        for m in re.finditer(r'`[^`]*revert-last[^`]*`', r['text']):
            ctx = r['text'][max(0, m.start() - 80): m.end() + 80]
            if not re.search(r'refus|removed|never|not used|do NOT|without', ctx):
                out.append('line %d: step invokes `revert-last` (selects the newest landed change, not the receipt)' % r['n'])
    return out


def rb3_opening_clears_stop(p):
    """RB3 OPENING-CLEARS-STOP (:138 item 1, :228 item 2, :230 item 1; HASS-DESIGN §2.3): no `rm S` anywhere in a step."""
    out = []
    for r in p.rows:
        for span in SPAN.findall(r['text']):
            if STOP_RM.search(span):
                out.append('line %d: `%s` removes the emergency STOP; the writer window must be `open --cutoff` (fence), STOP only ever created' % (r['n'], span.strip()[:60]))
    if not out and not re.search(r'open\s+--cutoff', p.text) and any(MINUTES.search(r['text']) for r in p.rows):
        out.append('plan admits a window but names no `open --cutoff` operation')
    return out


def rb4_window_within_session(p, verify_minutes=15, margin=timedelta(minutes=0)):
    """RB4 WINDOW-WITHIN-SESSION (:200 item 3, :105 item 2, :101 item 1): cutoff + admission + verification <= session end.
    Clock plans: per step row. Symbolic plans (START+H:MM): latest admit + minutes + verify vs the fence offset.
    A plan whose only opening is `open --cutoff` with a fixed `sessionEnd` delegates the arithmetic to the writer
    (HASS-DESIGN §2.3: refuse to open past sessionEnd) -> PASS-BY-CODE, checked by probe X7, not here."""
    if re.search(r'open\s+--cutoff', p.text) and 'sessionEnd' in p.text and not any(
            STOP_RM.search(s) for r in p.rows for s in SPAN.findall(r['text'])):
        return []
    out = []
    mins = [int(m) for m in MINUTES.findall(p.text)]
    if p.end is None:
        fence = re.search(r"on-calendar='[^']*START\+(\d+):(\d\d)", p.text)
        latest = re.search(r'[Nn]o admi(?:t|ssion) after START\+(\d+):(\d\d)', p.text)
        if not fence:
            return ['no session end found (on-calendar / START+H:MM / last cutoff)']
        fe = hhmm(*fence.groups())
        if not latest:
            return ['fence at START+%s but no latest admit cutoff ("no admit after START+H:MM") -> a window can run past the fence' % fmt(fe)]
        la = hhmm(*latest.groups())
        n = max(mins) if mins else 0
        if la + timedelta(minutes=n) > fe:
            out.append('latest admit START+%s + %d min expires after the fence START+%s' % (fmt(la), n, fmt(fe)))
        elif la + timedelta(minutes=n + verify_minutes) > fe:
            out.append('latest admit START+%s + %d min + verifyMinutes %d = START+%s, past the fence START+%s (served readback/undo cannot complete in-session)' % (
                fmt(la), n, verify_minutes, fmt(la + timedelta(minutes=n + verify_minutes)), fmt(fe)))
        return out
    for r in p.rows:
        if r['t'] is None:
            continue
        for m in MINUTES.finditer(r['text']):
            exp = r['t'] + timedelta(minutes=int(m.group(1)))
            if exp + margin > p.end:
                out.append('line %d: admit at cutoff %s + %s min expires %s, past session end %s' % (r['n'], fmt(r['t']), m.group(1), fmt(exp), fmt(p.end)))
            elif re.search(r'readback|served|verif|undo|Posted', r['text'], re.I) and exp + timedelta(minutes=verify_minutes) > p.end:
                out.append('line %d: window at %s (+%s min) + verifyMinutes %d ends %s, past session end %s' % (
                    r['n'], fmt(r['t']), m.group(1), verify_minutes, fmt(exp + timedelta(minutes=verify_minutes)), fmt(p.end)))
        if MINUTES.search(r['text']) is None and re.search(r'\|\s*\d+\.\s*Undo', r['text']):
            if r['t'] + timedelta(minutes=verify_minutes) > p.end:
                out.append('line %d: undo at %s + verifyMinutes %d = %s, past session end %s' % (r['n'], fmt(r['t']), verify_minutes, fmt(r['t'] + timedelta(minutes=verify_minutes)), fmt(p.end)))
    return out


def rb6_challenge_under_stop(p):
    """RB6 CHALLENGE-UNDER-STOP (:200 item 2, :226 item 2, :228 item 2): a coded challenge disclosed before the STOP is
    removed can be answered early and processed once STOP is gone. Only a held card delivered BY the opening is safe."""
    opening = [r for r in p.rows if any(STOP_RM.search(s) for s in SPAN.findall(r['text']))]
    if not opening:
        return []
    first_open = min(r['n'] for r in opening)
    for r in p.rows:
        if r['n'] < first_open and re.search(r'card code|rendered listing card|challenge', r['text'], re.I):
            return ['line %d: challenge/card code disclosed to G while STOP is present; opening at line %d is `rm S` -> queued early reply is processed after removal' % (r['n'], first_open)]
    return []


def rb7_settle_without_served_proof(p):
    """RB7 SETTLE-WITHOUT-SERVED-PROOF (:127 item 2, :226 item 3, :228 item 3): `resolve --as live|reverted` needs the
    bound served-path read (`--paths`) and that read must cover the ordinary public URL, not only the cache-busting probe."""
    out = []
    if re.search(r'resolve[^`|\n]*--as\s+(live|reverted)', p.text) and '--paths' not in p.text:
        out.append('`resolve --as live|reverted` is used but no `--paths` served-path proof exists in the plan')
    if '--paths' in p.text and not re.search(r'ordinary|public URL|both URL', p.text):
        out.append('`--paths` proof does not state the ordinary public URL must agree with the probe URL (cache split)')
    return out


def rb8_unpaired_restore(p):
    """RB8 UNPAIRED-RESTORE (:226 item 1, :228 item 1): never copy a PRE-install host/config back after install; a restore
    row must re-verify the saved pair and name its failure branch before any copy."""
    out = []
    for n, line in enumerate(p.lines, 1):
        for span in SPAN.findall(line):
            if re.search(r'\bcp\b[^`]*\bR/(?:host|config)\.before\b[^`]*\s(?:\$?H|<H>|\$?C|<C>|[^\s`]*\.restore)', span):
                out.append('line %d: `%s` copies a PRE-install file back over the installed pair (worker refuses the old pin)' % (n, span.strip()[:70]))
    for r in p.rows:
        t = r['text']
        if re.search(r'\|\s*\d+\.?\s*\|?\s*(Close|8\.)', t) or re.search(r'RESTORE|restore', t):
            if re.search(r'`[^`]*\b(?:cp|mv)\b[^`]*(?:\.restore|R/host|R/config)[^`]*`', t):
                head = t.split('`cp', 1)[0] if '`cp' in t else t.split('`mv', 1)[0]
                if not re.search(r'sha256|hash|re-?verif|cmp\b|BR\b', head) or not re.search(r'abort|refus|STOP RULE|fail', head, re.I):
                    out.append('line %d: restore copies files without a preceding verification + failure branch (failed backup must ABORT, not restore)' % r['n'])
    return out


def rb9_process_witness(p):
    """RB9 PROCESS-WITNESS (:105 item 1): the install outcome must rest on the post-install readback (launch witness /
    pins paired / backup usable), not an ActiveEnterTimestamp or service state alone."""
    parts = p.install_step()
    if not parts:
        return ['no install step / RELEASED-VERIFIED outcome defined']
    seg = '\n'.join(l for _, l in parts)
    witness = re.search(r'OB post|install_rollback_proof|hass_m3_off_readback|witness|pidfd|rollback readiness|post-read|post-install readback|independent post-read', seg)
    backup = re.search(r'install_backup_receipt|backup (receipt|witness|verifier|usable)|verify the backup|verified backup|\bBR\b', p.text)
    out = []
    if 'ActiveEnterTimestamp' in seg:
        out.append('install outcome (line %d) relies on ActiveEnterTimestamp: a unit timestamp does not prove the CURRENT processes launched after the pin (use the post-install readback: pidfd/witness)' % parts[0][0])
    elif not witness:
        out.append('install outcome (line %d) is proved by service state alone, not by a post-install launch witness' % parts[0][0])
    if not backup:
        out.append('no backup-artefact verification (install_backup_receipt / backup receipt) anywhere before session changes' % ())
    return out


RULES = [
    ('RB1 PIN-CONSISTENCY', ':200#1', rb1_pins),
    ('RB2 UNBOUND-REVERSE', ':101#2 :105#2', rb2_unbound_reverse),
    ('RB3 OPENING-CLEARS-STOP', ':138#1 :228#2 :230#1', rb3_opening_clears_stop),
    ('RB4 WINDOW-WITHIN-SESSION', ':200#3 :105#2 :101#1', rb4_window_within_session),
    ('RB6 CHALLENGE-UNDER-STOP', ':200#2 :226#2 :228#2', rb6_challenge_under_stop),
    ('RB7 SETTLE-WITHOUT-SERVED-PROOF', ':127#2 :226#3 :228#3', rb7_settle_without_served_proof),
    ('RB8 UNPAIRED-RESTORE', ':226#1 :228#1', rb8_unpaired_restore),
    ('RB9 PROCESS-WITNESS', ':105#1', rb9_process_witness),
]

# Executable probes (builder item; each is the checker fixture that found the class, re-bound to the plan's T on a COPY)
PROBES = [
    ('X1 ADMISSION-BINDING', ':127#1 :148#1', 'checker admission fixture -> at T: two approved drafts, one admitted -> exactly the admitted one pushes; expired/revoked -> 0 pushes'),
    ('X2 QUEUED-EARLY-REPLY', ':200#2', 'new fixture at T: coded reply arrives while STOP present, STOP removed -> writer must refuse (approval not of the open window); real NPP + undo paths'),
    ('X3 STOP-WINS-OPENING', ':230#1 :228#2', 'checker rev-3 run-sheet fixture -> STOP asserted after the last pre-window read: the opening must leave stopped=true'),
    ('X4 FAILED-BACKUP-BRANCH', ':228#1', 'checker rev-2 run-sheet fixture -> altered saved backup: restore procedure copies nothing, installed pair unchanged'),
    ('X5 INSTALL-INVERSE-OFF', 'HASS-DESIGN §7.4 row 5', 'install rehearsal (fake systemd) on a copy --target T --old OLD -> REHEARSAL exit=0, OFF predicate (rules.off_state) true'),
    ('X6 ANCESTRY', ':138#1 :148#1', 'git -C <copy> merge-base --is-ancestor <every merge sha the GATE requires> T; a PR named as required but not an ancestor -> RED'),
    ('X7 CLI-MODE-CONFLICT', ':105#2', 'run the plan`s `resolve`/`admit <card code>` commands from T on a fixture host in the plan`s mode (hold/live): refused -> RED (plan relies on a refused command)'),
]


def sha12(data):
    return hashlib.sha256(data).hexdigest()[:12]


# The ONLY supported operative target declarations (one per line, outside code spans, fences and quotes):
#     T = main <40-hex>          T = main `<40-hex>`
# A bare `T = <40-hex>`, an 8-hex pin, or a declaration inside a code span / fenced block / `>` quote, or on a line
# that calls itself an example or history, is prose and never binds. The last operative declaration wins.
OPERATIVE_T = re.compile(r'(?<![A-Za-z`])T\s*=\s*main\s+`?([0-9a-f]{40})`?(?![0-9a-zA-Z])')
NOT_OPERATIVE_LINE = re.compile(r'\b(example|historical|history|old rev|previous|superseded|retired)\b', re.I)


def operative_target(text):
    found, fenced = None, False
    for line in text.splitlines():
        if line.lstrip().startswith(('```', '~~~')):
            fenced = not fenced
            continue
        if fenced or line.lstrip().startswith('>') or NOT_OPERATIVE_LINE.search(line):
            continue
        for m in OPERATIVE_T.finditer(line):
            if line[:m.start()].count('`') % 2 == 0:     # not inside an inline code span
                found = m.group(1)
    return found


def run_probes(p):
    """Executable probes at T. Called only once T is bound. No probe is built yet: every declared probe is NOT-RUN."""
    return [{'rule': pid, 'reproduces': src, 'status': 'NOT-RUN', 'findings': [how]} for pid, src, how in PROBES]


def run(path):
    # Read the sheet ONCE: the rules parse and the REHEARSAL digest names exactly these bytes, so an edit made while
    # the run is in progress can never be reported under the digest of text that was not checked.
    with open(path, 'rb') as fh:
        data = fh.read()
    text = io.TextIOWrapper(io.BytesIO(data), encoding='utf-8').read()
    p = Plan(text)
    p.T = operative_target(text)   # only an operative `T = main <40-hex>` binds; Plan's own scan is wider
    table = []
    for rid, src, fn in RULES:
        f = fn(p)
        table.append({'rule': rid, 'reproduces': src, 'status': 'FAIL' if f else 'PASS', 'findings': f})
    if p.T:
        table.extend(run_probes(p))
    else:   # cannot bind: no probe and no child process may start
        table.extend({'rule': pid, 'reproduces': src, 'status': 'NOT-RUN', 'findings': ['not run: no T bound']}
                     for pid, src, _ in PROBES)
    binding = {'T': p.T, 'OLD': p.OLD, 'start': fmt(p.start) if p.start is not None else None,
               'session_end': fmt(p.end) if p.end is not None else None, 'step_rows': len(p.rows),
               'plan_sha12': sha12(data)}
    return p, binding, table


def rehearsal_line(plan, table):
    """`plan` is the sha256-12 of the exact bytes the rules checked (binding['plan_sha12']), never a re-read."""
    with open(__file__, 'rb') as fh:
        harness = sha12(fh.read())
    fails = sum(1 for r in table if r['status'] == 'FAIL')
    passes = sum(1 for r in table if r['status'] == 'PASS')
    ran = sum(1 for r in table if r['rule'][:1] == 'X' and r['status'] in ('PASS', 'FAIL'))
    return 'REHEARSAL %s %s %d/%d %d/%d' % (harness, plan, passes, fails, ran, len(PROBES))


def main(argv):
    if len(argv) < 2:
        print(__doc__); return 2
    path = argv[1]
    p, binding, table = run(path)
    if '--json' in argv:
        print(json.dumps({'binding': binding, 'table': table}, indent=1))
    else:
        print('BINDING', json.dumps(binding))
        for row in table:
            print('%-8s %-34s %-22s' % (row['status'], row['rule'], row['reproduces']))
            for f in row['findings'][:6]:
                print('         - ' + f)
    print(rehearsal_line(binding['plan_sha12'], table))
    if p.T is None:
        return 2
    return 1 if any(r['status'] == 'FAIL' for r in table) else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
