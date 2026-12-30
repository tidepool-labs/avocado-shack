"""Build and exercise the two signed writer commits in a private clone."""

import argparse
from datetime import date, datetime, time
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace
from zoneinfo import ZoneInfo


DESIGN = Path(__file__).resolve().parent
CODE = DESIGN.parents[1]
sys.path.insert(0, str(CODE))
from hass import publish_live, shack_r5, sitegen  # noqa: E402


SCRATCH = Path('/home/user/agent-work/scratch/age-11139')
TOOLS = ('hass/sitegen.py', 'hass/shelf.py', 'hass/shack_r5.py', 'hass/tests/test_publish.py')
CONTROLS = ('hass/templates/home/market.html', 'storefront-mockup/site.js', 'storefront-mockup/style.css')
ROLLBACK_FOOD = (b'<!doctype html><html lang="en"><head><meta charset="utf-8">'
                 b'<meta name="robots" content="noindex"><title>The Food | Avocado Shack</title>'
                 b'<meta http-equiv="refresh" content="0; url=/#market"></head>'
                 b'<body><a href="/#market">See the food</a></body></html>\n')
APPROVED_MANIFEST = '5b484d0eafa4a526571857d7a4051a1e5dcc153a4ae3741836972b07b5938eec'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(root, *argv):
    return subprocess.check_output(['git', '-C', str(root), *argv], text=True).strip()


def digest(data):
    return sha256(data).hexdigest()


def save(root, rel, data):
    path = root / rel
    require(path.resolve().is_relative_to(root) and not sitegen._linked(root, rel), f'Linked source: {rel}')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def signed(root, message, paths):
    git(root, 'add', '--', *sorted(paths))
    git(root, 'commit', '-s', '-m', message)
    require(not git(root, 'status', '--porcelain'), 'Writer clone has uncommitted files')
    return git(root, 'rev-parse', 'HEAD')


def delta(before, after):
    return dict(files=len(after), changed=sum(before.get(rel) != data for rel, data in after.items()),
                new=sorted(after.keys() - before.keys()), removed=sorted(before.keys() - after.keys()),
                manifest=publish_live.manifest_code(after))


def run(args):
    free = shutil.disk_usage('/').free
    require(free >= 308_000_000_000, 'Need 1 GB of headroom above the 307 GB disk floor')
    local = datetime.now(ZoneInfo('America/Los_Angeles')).time()
    require(time(2, 15) <= local < time(23, 30), 'Outside the private build window')
    dest = args.output.absolute()
    require(dest.parent == SCRATCH and dest.resolve() == dest and not dest.exists(), 'Use a new issue scratch folder')
    require(re.fullmatch(r'[0-9a-f]{40}', args.base) is not None, 'Use the full writer commit SHA')
    require(git(args.repository, 'rev-parse', f'{args.base}^{{commit}}') == args.base, 'Writer commit missing')
    dest.mkdir(mode=0o700)
    root = dest / 'writer'
    git(dest, 'clone', '--quiet', '--shared', '--no-checkout', str(args.repository.resolve()), str(root))
    git(root, 'checkout', '-b', 'age-11139/r5-forward', args.base)
    require(git(root, 'show', '-s', '--format=%an', args.base) == 'HassBot', 'Expected a Hass writer commit')
    git(root, 'config', 'user.name', 'HassBot')
    git(root, 'config', 'user.email', git(root, 'show', '-s', '--format=%ae', args.base))
    editor = SimpleNamespace(root=dest / 'archives', wt=root)
    editor._pending_counter = lambda folder: publish_live.LiveEditor._pending_counter(editor, folder, published={})

    def build(commit, label, checks=False):
        return publish_live.LiveEditor.build(editor, commit, args.day.isoformat(), label, 'baseline', checks=checks,
                                             keep_layout=True)

    old = build(args.base, 'before')
    if args.public_base:
        site = args.public_base.resolve()
        require(site.is_relative_to(SCRATCH) and site.is_dir(), 'Public base must be an issue-local private copy')
        require(all(not p.is_symlink() for p in site.rglob('*')), 'Linked file in public base')
        known = {p.relative_to(site).as_posix(): p.read_bytes() for p in site.rglob('*') if p.is_file()}
        require(known == old, 'This writer does not rebuild the supplied public base byte for byte')
    switch = (root / 'storefront-mockup/site.js').read_text()
    off = re.search(r'const off=new Set\(\[([^\]]*)\]\);', switch)
    require(off is not None and shack_r5.HOLD <= set(re.findall(r'photo-product-\d{3}', off[1])), 'fix1 is missing')
    pins = json.loads((DESIGN / 'photos.json').read_bytes())
    for line in (DESIGN / 'photo-review.tsv').read_text().splitlines():
        if not line or line.startswith('#'):
            continue
        number, stem, _ = line.split()
        rel = f'assets/shelf/{stem}-960.webp'
        if number in {'128', '158'}:
            require(rel in old and digest(old[rel]) == pins[number], f'Recut1 public cut does not match: {number}')

    git(root, 'apply', '--check', str(DESIGN / 'writer-controls.patch'))
    git(root, 'apply', str(DESIGN / 'writer-controls.patch'))
    paths = set(CONTROLS + TOOLS)
    for rel in TOOLS:
        save(root, rel, (CODE / rel).read_bytes())
    for rel in ('page.html', 'home.html', 'photos.json', 'photo-review.tsv'):
        target = 'hass/templates/' + shack_r5.SOURCE + '/' + rel
        save(root, target, (DESIGN / rel).read_bytes())
        paths.add(target)
    target = 'hass/templates/home/unavailable.html'
    save(root, target, (DESIGN / 'unavailable.html').read_bytes())
    paths.add(target)
    market = 'hass/templates/' + sitegen.MARKET
    choices = json.loads((root / market).read_bytes())
    choices['picturedOnly'] = True
    save(root, market, (json.dumps(choices, indent=2, ensure_ascii=False) + '\n').encode())
    paths.add(market)
    image_hashes = json.loads((DESIGN / 'shop-photos.json').read_bytes())
    for rel in shack_r5.ASSETS:
        source = DESIGN / rel if '/' not in rel else args.approved_preview / rel
        require(not source.is_symlink() and source.is_file(), f'Missing approved asset: {rel}')
        payload = source.read_bytes()
        if rel in image_hashes:
            require(digest(payload) == image_hashes[rel], f'Changed approved shop picture: {rel}')
        target = 'storefront-mockup/' + rel
        save(root, target, payload)
        paths.add(target)
    preview_manifest = (args.approved_preview / 'display.json').read_bytes()
    require(digest(preview_manifest) == APPROVED_MANIFEST, 'The approved preview manifest changed')
    approved = json.loads(preview_manifest)['products']
    pictures, crops = {}, {}
    for line in (DESIGN / 'photo-review.tsv').read_text().splitlines():
        if not line or line.startswith('#'):
            continue
        number, stem, _ = line.split()
        if number in {'128', '158'}:
            crops[number] = shack_r5.crop(old[f'assets/shelf/{stem}-960.webp'], number, pictures)
            require(bool(crops[number]), f'Recut1 photo is not suitable for display: {number}')
            continue
        card = approved['photo-product-' + number]
        crops[number] = {key: card[key] for key in ('image', 'small', 'height', 'width', 'smallWidth')}
        for key in ('image', 'small'):
            rel = card[key].removeprefix('/hass/shack-r5/')
            require(shack_r5.DISPLAY_IMAGE.fullmatch(rel) is not None, f'Invalid approved display path: {rel}')
            payload = (args.approved_preview / rel).read_bytes()
            require(rel.endswith(f'-{digest(payload)[:12]}.webp'), f'Changed approved display picture: {rel}')
            pictures[rel] = payload
            crops[number][key] = '/' + rel
    for rel, payload in pictures.items():
        target = 'storefront-mockup/' + rel
        save(root, target, payload)
        paths.add(target)
    assets = {rel: digest(payload) for rel, payload in pictures.items()}
    for name, values in (('display-assets.json', assets), ('display-crops.json', crops)):
        target = 'hass/templates/' + shack_r5.SOURCE + '/' + name
        save(root, target, (json.dumps(values, indent=2, sort_keys=True) + '\n').encode())
        paths.add(target)
    subprocess.run([sys.executable, '-B', str(CODE / 'hass/sitegen.py'), '--write', '--repo', str(root)], check=True)
    modified = set(git(root, 'diff', '--name-only').splitlines())
    generated = {'storefront-mockup/index.html', 'storefront-mockup/hike/index.html', 'storefront-mockup/catalog-products.js',
                 'storefront-mockup/producers.js', 'storefront-mockup/producers.json', 'storefront-mockup/community.json'}
    require(modified <= paths | generated, 'Unexpected writer change')
    forward = signed(root, 'AGE-11139 Adopt reviewed Shack home and food display', paths | modified)
    after = build(forward, 'forward', checks=True)
    result = delta(old, after)
    require(not result['removed'], f'Forward removes public paths: {result["removed"]}')
    require(all(after[path] == old[path] for path in old if path.startswith('assets/')),
            'The writer changed a pre-existing public asset')
    newsletter = 'newsletter/index.html'
    versions = rb'\?v=[a-f0-9]{16}"'
    require(re.sub(versions, b'"', after[newsletter]) == re.sub(versions, b'"', old[newsletter]),
            'The writer changed the approved newsletter beyond script versions')
    require(not publish_live.baseline_privacy(after, old, 'hass baseline: ' + forward), 'Forward privacy screen failed')
    display = json.loads(after['display.json'])
    require(set(display['products']) == {'photo-product-' + number for number in pins},
            'The candidate dropped a reviewed food from the rotation')
    require(shack_r5.HOLD.isdisjoint(display['products']), 'Held foods may not appear in the display')
    require(not any(shack_r5.HOLD.intersection(ids) for week in display['weeks'] for ids in week.values()),
            'Held foods may not be reserves')
    require(not any(b'<form' in data for rel, data in after.items() if rel.endswith('.html')), 'Unexpected public form')
    sitegen.write_files(after, dest / 'forward')

    git(root, 'checkout', '-b', 'age-11139/r5-undo')
    git(root, 'revert', '--no-commit', forward)
    # Rebuild the same public bytes even after the opt-in is taken away.
    # The new landing address returns to the previous shelf and its feed expires.
    keep = {}
    for rel in result['new']:
        require(rel in shack_r5.RETAINED or shack_r5.DISPLAY_IMAGE.fullmatch(rel), f'Unexpected new public path: {rel}')
        payload = after[rel]
        if rel == 'food/index.html':
            payload = ROLLBACK_FOOD
        elif rel == 'display.json':
            weeks = [{key: [] for key in group} for group in shack_r5.group_data()]
            payload = json.dumps(dict(products={}, specials=[], weeks=weeks), separators=(',', ':')).encode() + b'\n'
        save(root, 'storefront-mockup/' + rel, payload)
        keep[rel] = digest(payload)
    keep_file = 'hass/templates/' + shack_r5.SOURCE + '/keep.json'
    save(root, keep_file, (json.dumps(keep, indent=2) + '\n').encode())
    undo_head = signed(root, 'AGE-11139 Restore the previous shop with its new addresses kept',
                       {keep_file, *('storefront-mockup/' + rel for rel in keep)})
    back = build(undo_head, 'undo', checks=True)
    rollback = delta(after, back)
    require(not rollback['removed'] and not rollback['new'], f'Undo changed the public path set: {rollback}')
    require(all(back[rel] == old[rel] for rel in old), 'Undo did not restore every old public byte')
    require(not publish_live.baseline_privacy(back, after, 'hass baseline: ' + undo_head), 'Undo privacy screen failed')
    sitegen.write_files(back, dest / 'undo')
    receipt = dict(base=args.base, source=git(CODE, 'rev-parse', 'HEAD'), forward=forward, undo=undo_head,
                   day=args.day.isoformat(), before=delta({}, old)['manifest'], result=result, rollback=rollback,
                   restored=len(old), featured=len(display['products']), compared_to_public_base=bool(args.public_base))
    (dest / 'receipt.json').write_text(json.dumps(receipt, indent=2) + '\n')
    print(f"{result['files']} files, {result['changed']} changed, {len(result['new'])} new, removed 0 | "
          f"undo {rollback['changed']} changed, removed 0, restores {len(old)} old files byte for byte | "
          f"writer {forward} | undo {undo_head}")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repository', type=Path)
    parser.add_argument('base')
    parser.add_argument('output', type=Path)
    parser.add_argument('--day', type=date.fromisoformat, required=True)
    parser.add_argument('--approved-preview', type=Path, default=SCRATCH / 'r5-owner-stage')
    parser.add_argument('--public-base', type=Path)
    run(parser.parse_args())
