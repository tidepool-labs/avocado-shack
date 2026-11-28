#!/usr/bin/env python3
"""Attended Clover write switch for ONE session: `practice | live | off | status` on host.json's `clover` block (Clover builder, #679).

  practice  writeMode dry-run + dailyWriteCap N (default 4). Practice "yes" replies are recorded in rehearsal.sqlite3; nothing reaches the till.
  live      writeMode live + writes + liveApproved + writeTokenFile P + dailyWriteCap N. The write token file is checked by stat only
            (hass/clover/credential.inspect); it is never opened. It must differ from the read token file.
  off       puts the pre-session `clover` block back. When nothing else in host.json changed, the file is byte-identical to before.
            When another key changed during the session (for example the site owner's own edit), only the clover block is restored,
            the other keys stay as they are, and `byteIdentical` is false.
  status    which mode is set, and whether the pre-session copy is kept.

The first practice/live keeps the exact pre-session bytes beside host.json (<host>.clover-before, 0600, created once, never overwritten).
Every switch is computed from that copy, so practice -> live -> practice never carries keys over. `off` removes the copy only after the
restore has loaded. Each change holds the host writer lock, is written atomically and must load through hass/host.load_host, or the old
file stays. `off --restart` also runs `systemctl --user restart hass-worker` (for a fail-closed timer).
Prints ONE JSON line: mode, key names, short sha256 values. Never a path, token, merchant id or price.
Exit 0 ok, 1 restart failed after a good `off`, 2 refused (nothing changed).
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))   # direct invocation from a checkout, without installing Hass

from hass import editor, host  # noqa: E402
from hass.clover import credential  # noqa: E402

DEFAULT_CAP = 4
SUFFIX = ".clover-before"


class Refused(Exception):
    def __init__(self, word):
        super().__init__(word)
        self.word = word


def _sha(data):
    return hashlib.sha256(data).hexdigest()[:12]


def _before_path(path):
    return path.with_name(path.name + SUFFIX)


def _load(path):
    """The raw host.json dict, after it loads as a valid host (closed keys, 0600, this user)."""
    try:
        host.load_host(path)
        return host._private_json(path)
    except host.HostConfigError:
        raise Refused("host") from None


def _write_exact(path, data):
    """Atomically put exactly these bytes at `path` (0600); they must load as host.json first."""
    tmp = path.with_name(path.name + ".clover.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        host.load_host(tmp)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _keep_before(path, data):
    before = _before_path(path)
    fd = os.open(before, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def _read_before(path):
    before = _before_path(path)
    try:
        data = before.read_bytes()
        raw = json.loads(data.decode("utf-8"))
    except (OSError, ValueError):
        return None, None
    return (data, raw) if isinstance(raw, dict) and isinstance(raw.get("clover"), dict) else (None, None)


def _mode_word(block):
    mode = (block or {}).get("writeMode")
    return {"dry-run": "practice", "live": "live", None: "read-only"}.get(mode, "unknown")


def switch(path, mode, cap=DEFAULT_CAP, write_token_file=None, restart=False, run=subprocess.run):
    path = Path(path)
    with editor._writer_lock(path.resolve().parent) as held:
        if not held:
            raise Refused("busy")
        current_bytes = path.read_bytes() if path.is_file() else b""
        current = _load(path)
        before_bytes, before = _read_before(path)
        if mode == "status":
            return {"result": "ok", "mode": _mode_word(current.get("clover")), "beforeKept": before is not None}, 0
        if mode == "off":
            if before is None:
                raise Refused("no-before-copy")
            others_same = {k: v for k, v in current.items() if k != "clover"} == {k: v for k, v in before.items() if k != "clover"}
            if others_same:
                _write_exact(path, before_bytes)
            else:
                host._replace_host(path, {**current, "clover": before["clover"]})
            after = path.read_bytes()
            _before_path(path).unlink()
            out = {"result": "ok", "mode": _mode_word(before["clover"]), "byteIdentical": after == before_bytes,
                   "otherKeysChanged": sorted(k for k in set(current) | set(before) if k != "clover" and current.get(k) != before.get(k)),
                   "beforeSha": _sha(before_bytes), "afterSha": _sha(after)}
            if restart:
                done = run(["systemctl", "--user", "restart", "hass-worker"], check=False, capture_output=True)
                out["restart"] = "ok" if done.returncode == 0 else "failed"
                return out, 0 if done.returncode == 0 else 1
            out["next"] = "systemctl --user restart hass-worker"
            return out, 0
        if type(cap) is not int or not 1 <= cap <= 200:
            raise Refused("cap")
        if before is None:
            block = current.get("clover")
            if not isinstance(block, dict):
                raise Refused("not-configured")
            if block.get("writeMode") is not None:
                raise Refused("not-read-only")    # a session must start from the read-only block, so `off` returns to read-only
            before_bytes, before = current_bytes, current
            _keep_before(path, before_bytes)
            kept_now = True
        else:
            kept_now = False
        try:
            return _switch_on(path, mode, cap, write_token_file, current, before, before_bytes)
        except BaseException:
            if kept_now:            # a refused first switch leaves nothing behind
                _before_path(path).unlink()
            raise


def _switch_on(path, mode, cap, write_token_file, current, before, before_bytes):
    """practice/live, always computed from the pre-session clover block (never from the current one)."""
    base = dict(before["clover"])
    if mode == "practice":
        block = {**base, "writeMode": "dry-run", "dailyWriteCap": cap}
    else:
        if not isinstance(write_token_file, str) or not write_token_file.startswith("/"):
            raise Refused("write-token-file")
        if os.path.realpath(write_token_file) == os.path.realpath(base.get("tokenFile", "")):
            raise Refused("write-token-is-read-token")
        problem = credential.inspect(write_token_file)
        if problem:
            raise Refused(f"write-token-{problem}")
        block = {**base, "writeMode": "live", "writes": True, "liveApproved": True, "writeTokenFile": write_token_file, "dailyWriteCap": cap}
    try:
        host._replace_host(path, {**current, "clover": block})
    except host.HostConfigError:
        raise Refused("would-not-load") from None
    return {"result": "ok", "mode": mode, "dailyWriteCap": cap, "changedKeys": sorted(k for k in block if block.get(k) != base.get(k)),
            "beforeSha": _sha(before_bytes), "afterSha": _sha(path.read_bytes()), "next": "systemctl --user restart hass-worker"}, 0


def main(argv=None, run=subprocess.run):
    ap = argparse.ArgumentParser(prog="scripts/hass/clover_switch.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("practice", "live", "off", "status"))
    ap.add_argument("--host", required=True)
    ap.add_argument("--cap", type=int, default=DEFAULT_CAP)
    ap.add_argument("--write-token-file")
    ap.add_argument("--restart", action="store_true")
    args = ap.parse_args(argv)
    os.umask(0o077)
    try:
        out, code = switch(args.host, args.mode, args.cap, args.write_token_file, args.restart, run)
    except Refused as exc:
        out, code = {"result": "refused", "reason": exc.word}, 2
    except host.HostConfigError:
        out, code = {"result": "refused", "reason": "would-not-load"}, 2
    except (OSError, editor.UnsafeState) as exc:
        out, code = {"result": "refused", "reason": type(exc).__name__}, 2
    print(json.dumps(out, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
