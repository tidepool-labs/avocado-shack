"""Build the private r5 comparison from the ordinary, pictured shelf writer."""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys


SOURCE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('shack_r5', SOURCE.parents[1] / 'hass/shack_r5.py')
shack_r5 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(shack_r5)


def manifest(content, published, files, shelf, sitegen):
    return shack_r5.manifest(content, published, files, shelf, sitegen, SOURCE)


static_cards = shack_r5.static_cards


def rebase_html(page, prefix):
    # Do not change canonical or external links, inline notices, fragments, or
    # ordinary text. URLs generated for the origin root move under the mount.
    page = re.sub(r'((?:href|src|action|data-manifest)=")(/(?!/)|(?=assets/))',
                  lambda m: m[1] + prefix + "/", page)
    return re.sub(r'((?:image)?srcset=")([^"]+)"',
                  lambda m: m[1] + re.sub(r'(^|,\s*)(/(?!/)|(?=assets/))',
                                          lambda n: n[1] + prefix + "/", m[2]) + '"', page)


def rebase(name, payload, prefix):
    if not prefix:
        return payload
    if name.endswith(".html"):
        return rebase_html(payload.decode(), prefix).encode()
    rules = {
        "style.css": [("url(/", f"url({prefix}/")],
        "script.js": [("replace('/hike'", f"replace('{prefix}/hike/'")],
        "site.js": [(r"/^\/food\/", "/^" + prefix.replace("/", r"\/") + r"\/food\/"),
                    ("'/food/'", f"'{prefix}/food/'"), ('src="/\'+esc(w.picture)', f'src="{prefix}/\'+esc(w.picture)'),
                    ("replace('/?item='", f"replace('{prefix}/?item='")],
        "wares.js": [('"at":"/food/', f'"at":"{prefix}/food/'), ('"at": "/food/', f'"at": "{prefix}/food/')],
        "shop.js": [('href="/?','href="' + prefix + '/?'), ('href="/#market"', 'href="' + prefix + '/#market"')],
        "community.js": [('src="/assets/', 'src="' + prefix + '/assets/'),
                         ('href="/hike#', 'href="' + prefix + '/hike#'),
                         ("fetch('/community.json'", f"fetch('{prefix}/community.json'"),
                         ("fetch('/hiking-preview.json'", f"fetch('{prefix}/hiking-preview.json'")],
    }
    if name in rules:
        text = payload.decode()
        for old, new in rules[name]:
            text = text.replace(old, new)
        return text.encode()
    return payload


def build(writer, output, prefix, reuse=None):
    sys.path.insert(0, str(writer))
    from hass import shelf, sitegen
    from hass.content_model import load_and_validate

    content = load_and_validate(writer / "hass/content", writer / "storefront-mockup")
    published = sitegen.publish_files(content, writer)
    files = dict(published)
    data = manifest(content, published, files, shelf, sitegen)
    files.update({path: text.encode() for path, text in shack_r5.new_pages(published, content, data, sitegen, shelf, SOURCE).items()})
    for name in ("shack.css", "display.js"):
        files[name] = (SOURCE / name).read_bytes()
    files["robots.txt"] = b"User-agent: *\nDisallow: /\n"
    shack_r5.prepare_scripts(files)

    for path, payload in files.items():
        files[path] = rebase(path, payload, prefix)
    for card in data["products"].values():
        for field in ("href", "image", "small"):
            card[field] = prefix + card[field]
    files["display.json"] = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    versions = {asset: hashlib.sha256(files[asset]).hexdigest()[:16].encode()
                for asset in ("style.css", "site.js", "script.js", "wares.js", "shack.css", "display.js")}
    for path in [name for name in files if name.endswith(".html")]:
        payload = files[path]
        for asset, version in versions.items():
            payload = re.sub(rb"(/" + re.escape(asset.encode()) + rb')(?:\?[^"]*)?"',
                             rb"\1?v=" + version + b'"', payload)
        files[path] = payload

    output.mkdir()
    reused = 0
    for path, payload in files.items():
        target = output / path
        target.parent.mkdir(parents=True, exist_ok=True)
        previous = reuse / path if reuse else None
        if previous and previous.is_file() and not previous.is_symlink() and previous.read_bytes() == payload:
            os.link(previous, target)
            reused += 1
        else:
            target.write_bytes(payload)
    print(f"{len(files)} files, {reused} reused, {len(data['products'])} reviewed display foods")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("writer", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--prefix", default="")
    parser.add_argument("--reuse", type=Path)
    args = parser.parse_args()
    if args.prefix and not re.fullmatch(r"/hass/[a-z0-9-]+", args.prefix):
        parser.error("prefix must name a comparison under /hass/")
    build(args.writer.resolve(), args.output, args.prefix, args.reuse)
