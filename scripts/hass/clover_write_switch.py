"""Connect or disconnect the Clover write key in the private host.json (AGE-7674; docs/hass/CLOVER.md, "Write go-live").

  clover_write_switch.py on  --host host.json --write-token-file FILE [--cap 5] [--apply]
  clover_write_switch.py off --host host.json [--apply]

`on` sets exactly writeTokenFile, writes, liveApproved, writeMode "live" and dailyWriteCap in the `clover` block, and only after the owner's
go-live yes. `off` takes exactly those back out, whatever else changed in the file since: every release rewrites host.json, so putting an old
copy back would undo the release too. Without --apply it only says what would change. No key file is opened (lstat only), nothing is sent to
Clover, and the output is field names and fixed words, never a value or a path. The worker reads host.json when it starts, so restart it after.

--apply runs from the installed runtime only, and holds both locks under which host.json is rewritten: the one of `host.py mode` and
`demo-lock`, and the one of a runtime release (hass/runtime_release.py). When either is taken it answers "busy" and changes nothing.

`on` needs FENCE in place (no till session can be open), no demo lock (`host.py demo-lock` refuses the other order), a private write key file that is not the read key, and no single-key trial. Even then
nothing can change on the till: that takes an attended session and the owner's yes for each change or list (hass/clover/admission.py).
"""
import argparse
import contextlib
import fcntl
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from hass import editor, host, release_journal  # noqa: E402
from hass.clover import admission, credential  # noqa: E402
from hass.clover.config import ConfigProblem, from_settings  # noqa: E402
from hass.clover.journal import Journal  # noqa: E402

FIELDS = ("writeTokenFile", "writes", "liveApproved", "writeMode", "dailyWriteCap")
MAX_CAP = 25   # one full list (docs/hass/CLOVER-AUTO.md)


class Refused(Exception):
    """`args[0]` is a fixed word or field names."""


def _write_key_problem(block, path):
    if (word := credential.inspect(path)) is not None:
        return word
    try:
        return "same-as-read-key" if os.path.samefile(path, block.get("tokenFile", "")) else None
    except OSError:
        return "read-key"


def switched(raw, action, write_token_file="", cap=5):
    """The new host.json document; `raw` is not changed."""
    block = raw.get("clover")
    if not isinstance(block, dict):
        raise Refused("no-clover-block")
    if "singleKeyTestitem" in block:
        raise Refused("single-key-trial")
    block = {k: v for k, v in block.items() if k not in FIELDS}
    if action == "off":
        return {**raw, "clover": {**block, "liveApproved": False}}
    if not 1 <= cap <= MAX_CAP:
        raise Refused("cap")
    if word := _write_key_problem(block, write_token_file):
        raise Refused(f"write-key-{word}")
    block.update(writeTokenFile=write_token_file, writes=True, liveApproved=True, writeMode="live", dailyWriteCap=cap)
    try:
        fenced = admission.marker(Journal(raw["state"], from_settings(block)), "FENCE") == "present"
    except (ConfigProblem, KeyError, TypeError, ValueError, OSError):
        raise Refused("settings") from None
    if not fenced:
        raise Refused("fence")
    return {**raw, "clover": block}


def _create(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


@contextlib.contextmanager
def _release_lock():
    """The lock hass/runtime_release.py holds for a whole release: in the Git folder of the runtime, which is this checkout."""
    git = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--absolute-git-dir"], capture_output=True, text=True)
    if git.returncode:
        raise Refused("not-the-runtime")
    with open(Path(git.stdout.strip()) / "runtime-release.lock", "a+b", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW, 0o600)) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def run(args):
    path = Path(args.host)
    if not args.apply:
        return _switch(args, path)
    host._private_json(path)   # an unsafe host is refused before a lock is made beside it
    if host.runtime_problem(host.load_host(path), ROOT):
        raise Refused("not-the-runtime")
    with editor._writer_lock(path.resolve().parent) as mine, _release_lock() as release:
        if not (mine and release):
            raise Refused("busy")
        return _switch(args, path)


def _switch(args, path):
    before = path.read_bytes()   # before parsing: an edit by hand in between shows as a difference below
    raw = host._private_json(path)
    if args.action == "on" and ("demoLock" in raw or release_journal.demo_marked(path.resolve().parent)):
        raise Refused("demo-lock")
    new = switched(raw, args.action, getattr(args, "write_token_file", ""), getattr(args, "cap", 5))
    changed = [f for f in FIELDS if new["clover"].get(f) != raw["clover"].get(f)]
    if not args.apply or not changed:
        return {"result": "preview" if changed else "no-change", "changes": changed}
    part = path.with_name(f".{path.name}.clover-writes.{os.getpid()}")
    try:
        _create(part, (json.dumps(new, indent=2) + "\n").encode())
        host.load_host(part)   # the worker's own check, before the file it reads is touched
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        _create(path.with_name(f"{path.name}.bak-clover-writes-{stamp}"), before)
        if path.read_bytes() != before:
            raise Refused("changed-meanwhile")
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)
    return {"result": args.action, "changes": changed, "next": "restart hass-worker"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("on", "off"):
        p = sub.add_parser(action)
        p.add_argument("--host", required=True)
        p.add_argument("--apply", action="store_true")
        if action == "on":
            p.add_argument("--write-token-file", required=True)
            p.add_argument("--cap", type=int, default=5)
    try:
        out, code = run(parser.parse_args(argv)), 0
    except host.HostConfigError as exc:
        out, code = {"result": "refused", "problem": sorted(exc.fields)}, 2
    except Refused as exc:
        out, code = {"result": "refused", "problem": exc.args[0]}, 2
    except OSError:
        out, code = {"result": "refused", "problem": "file"}, 2
    print(json.dumps(out, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
