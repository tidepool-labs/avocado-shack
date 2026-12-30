"""AGE-8150 adapter for the existing attended release and undo drivers."""

import json
from pathlib import Path
import shutil
import sys


DESIGN = Path(__file__).resolve().parent
CODE = DESIGN.parents[1]
OPS = Path('/home/user/agent-work/scratch/age-8150')
FINAL = OPS.parent / 'age-11139/release-final'


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def delta(before, after):
    require(set(before) <= set(after), 'Public paths would disappear')
    return {p: dict(path=p, before=before.get(p), after=digest)
            for p, digest in after.items() if before.get(p) != digest}


def main(name, step):
    require(name == 'r5', 'This adapter is for the r5 release')
    sys.path.insert(0, str(OPS))
    import look_release as look

    rel, va = look.rel, look.va
    va.APPROVAL = 'SHOP-RELEASE-1230'
    undo = step.startswith('undo-')
    rel.label = 'undo-r5' if undo else 'r5'
    rel.folder = OPS / 'releases28' / rel.label
    rel.check_delta = look.l17.check_delta
    rel.reviewed = lambda: rel.read(rel.folder / 'writer.json')['items']
    proof = rel.read(FINAL / 'receipt.json')
    require(rel.head(CODE) == proof['source'], 'The final rehearsal names different release code')
    require(proof['compared_to_public_base'] and not proof['result']['removed'] and not proof['rollback']['removed'],
            'Need a final rehearsal against the closed public base with zero removals both ways')
    require(shutil.disk_usage('/').free > 307_000_000_000, 'Disk floor')
    va.limit()

    def installed():
        for relpath in ('hass/sitegen.py', 'hass/shelf.py', 'hass/shack_r5.py', 'hass/publish_live.py'):
            live = rel.local / 'runtime' / relpath
            require(live.is_file() and live.read_bytes() == (CODE / relpath).read_bytes(),
                    f'The reviewed renderer must be installed first: {relpath}')

    def ready(minutes):
        slot = rel.window(minutes)
        status = rel.publish_cli('status')
        pair = rel.head(rel.writer), rel.head(rel.site)
        require(not status['open'] and status['last_site_commit'] == pair[1], 'Prior release still open')
        require(pair == (slot['writer'], slot['site']), 'Writer or site moved since the slot')
        return slot

    def record(before, after, writer_before, writer_after, site_before, branch=None, rollback=None):
        items = delta(before, after)
        result = proof['rollback' if undo else 'result']
        manifest = rel.sha(json.dumps(after, sort_keys=True).encode())[:12]
        require(len(items) == result['changed'] and manifest == result['manifest'], 'Rehearsal input drifted')
        va.save(rel.folder / 'writer.json', dict(at=rel.now().isoformat(), writer_before=writer_before,
                                                 writer_after=writer_after, site_before=site_before,
                                                 items=items, before=before, approval=va.APPROVAL,
                                                 branch=branch, rollback=rollback))

    def build():
        installed()
        slot = ready(3)
        require(rel.now().date().isoformat() == proof['day'] and slot['writer'] == proof['base'],
                'Run a new private rehearsal for this day and closed writer')
        before = rel.tree(rel.site)
        require(rel.sha(json.dumps(before, sort_keys=True).encode())[:12] == proof['before'], 'Public baseline changed')
        branch = 'age-11139/r5-attended'
        rel.git(rel.writer, 'fetch', '--no-tags', str(FINAL / 'writer'), proof['forward'], proof['undo'])
        require(rel.git(rel.writer, 'rev-parse', proof['forward'] + '^') == proof['base'] and
                rel.git(rel.writer, 'rev-parse', proof['undo'] + '^') == proof['forward'], 'Unexpected writer lineage')
        rel.git(rel.writer, 'branch', branch, proof['forward'])
        record(before, rel.tree(FINAL / 'forward'), proof['base'], proof['forward'], slot['site'], branch=branch)

    def rollback():
        installed()
        slot = ready(5)
        original = OPS / 'releases28/r5'
        live = rel.read(original / 'live.json')
        require(slot['rollback'] == live['change_id'] and slot['writer'] == proof['forward'],
                'Only undo the latest r5 release in its own slot')
        require(slot['site'] == live['website'] and slot['comment'] != rel.read(original / 'quiet.json')['comment'],
                'Undo needs the unchanged r5 site and a new slot')
        require(rel.now().date().isoformat() == proof['day'], 'Rerun the private undo for the current day')
        before = rel.tree(rel.site)
        require(before == rel.tree(FINAL / 'forward'), 'Live bytes differ from the rehearsed r5 release')
        record(before, rel.tree(FINAL / 'undo'), slot['writer'], proof['undo'], slot['site'], rollback=live['change_id'])

        def apply_undo():
            rel.window(3)
            require(rel.head(rel.writer) == slot['writer'] and rel.head(rel.site) == slot['site'], 'Undo base moved')
            rel.git(rel.writer, 'cherry-pick', '--ff', proof['undo'])
            require(rel.head(rel.writer) == proof['undo'], 'Undo writer head differs')

        rel.with_writer(apply_undo)

    steps = dict(preview=look.preview, publish=rel.publish, resolve=look.resolve, readback=look.readback)
    steps.update(dict(revert=rollback) if undo else dict(build=build, stage=rel.stage, unstage=rel.unstage))
    steps[step.removeprefix('undo-')]()


if __name__ == '__main__':
    main(*sys.argv[1:])
