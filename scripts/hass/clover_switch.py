#!/usr/bin/env python3
"""Attended Clover write switch for ONE session: `practice | live | off | status` on host.json's `clover` block (#679).

  practice  writeMode dry-run + dailyWriteCap N (default 4). Practice "yes" replies are recorded in rehearsal.sqlite3; nothing reaches the till.
  live      writeMode live + writes + liveApproved + writeTokenFile P + dailyWriteCap N + liveUntil = --until "YYYY-MM-DD HH:MM"
            (local time = the session's end, stored with its UTC offset; in the future and at most 6 hours away, checked last,
            under the host writer lock, right before the write). The session end is enforced by the write client itself: every
            till write is checked against liveUntil under the client's send lock, after pacing, immediately before it is sent
            (hass/clover/client.py CloverWriteClient). From then on nothing is sent, whether or not `off` ran or the worker restarted.
            There is no timer and no service control here. The write token file is checked by stat only (credential.inspect);
            it is never opened, and it must differ from the read token file.
  off       puts the pre-session `clover` block back (attended; restart the worker afterwards). When nothing else in host.json changed,
            the file is byte-identical to before. When another key changed during the session (for example the site owner's own edit),
            only the clover block is restored, the other keys stay as they are, and `byteIdentical` is false.
  status    which mode is set, whether the pre-session copy is kept and, for a live block, whether its session has ended.

The first practice/live keeps the exact pre-session bytes beside host.json (<host>.clover-before, 0600, created once, never overwritten).
Every switch is computed from that copy, so practice -> live -> practice never carries keys over. The copy is removed only after a restore
is verified, and kept whenever a switch's outcome is uncertain. Each change holds the host writer lock, is written atomically and must load
through hass/host.load_host, or the old file stays.
Prints ONE JSON line: mode, key names, short sha256 values. Never a path, token, merchant id or price.
Exit 0 ok, 2 refused.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))   # direct invocation from a checkout, without installing Hass

from hass import editor, host  # noqa: E402
from hass.clover import credential  # noqa: E402
from hass.clover.config import until_epoch  # noqa: E402

DEFAULT_CAP = 4
MAX_SESSION = 6 * 3600     # a live block may stay open at most this long
SUFFIX = ".clover-before"
NEXT = "systemctl --user restart hass-worker"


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
    fd = os.open(_before_path(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def _read_before(path):
    try:
        data = _before_path(path).read_bytes()
        raw = json.loads(data.decode("utf-8"))
    except (OSError, ValueError):
        return None, None
    return (data, raw) if isinstance(raw, dict) and isinstance(raw.get("clover"), dict) else (None, None)


def _mode_word(block):
    mode = (block or {}).get("writeMode")
    return {"dry-run": "practice", "live": "live", None: "read-only"}.get(mode, "unknown")


def _until(at, now):
    """--until "YYYY-MM-DD HH:MM" (local) -> ISO with offset; refused unless it is in the future and <= MAX_SESSION away."""
    if not isinstance(at, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d", at):
        raise Refused("until")
    try:
        iso = datetime.strptime(at, "%Y-%m-%d %H:%M").astimezone().isoformat(timespec="seconds")
    except ValueError:
        raise Refused("until") from None
    epoch = until_epoch(iso)
    if epoch is None or not now() < epoch <= now() + MAX_SESSION:
        raise Refused("until-not-ahead")    # past (the session already ended) or too far away
    return iso


def _restore(path):
    """Put the pre-session clover block back and VERIFY it; only then is the kept copy removed. The writer lock must be held."""
    current = _load(path)
    before_bytes, before = _read_before(path)
    if before is None:
        raise Refused("no-before-copy")
    others_same = {k: v for k, v in current.items() if k != "clover"} == {k: v for k, v in before.items() if k != "clover"}
    if others_same:
        _write_exact(path, before_bytes)
    else:
        host._replace_host(path, {**current, "clover": before["clover"]})
    after = path.read_bytes()
    if (others_same and after != before_bytes) or _load(path).get("clover") != before["clover"]:
        raise Refused("restore-differs")        # the kept copy stays for the next try
    _before_path(path).unlink()
    return {"mode": _mode_word(before["clover"]), "byteIdentical": after == before_bytes,
            "otherKeysChanged": sorted(k for k in set(current) | set(before) if k != "clover" and current.get(k) != before.get(k)),
            "beforeSha": _sha(before_bytes), "afterSha": _sha(after)}


def switch(path, mode, cap=DEFAULT_CAP, write_token_file=None, until=None, now=time.time):
    path = Path(path)
    with editor._writer_lock(path.resolve().parent) as held:
        if not held:
            raise Refused("busy")
        current_bytes = path.read_bytes() if path.is_file() else b""
        current = _load(path)
        before_bytes, before = _read_before(path)
        if mode == "status":
            out = {"result": "ok", "mode": _mode_word(current.get("clover")), "beforeKept": before is not None}
            ends = until_epoch((current.get("clover") or {}).get("liveUntil"))
            if ends is not None:
                out["sessionEnded"] = now() >= ends     # the write client sends nothing from then on
            return out
        if mode == "off":
            return {"result": "ok", **_restore(path), "next": NEXT}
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
            return _switch_on(path, mode, cap, write_token_file, current, before, before_bytes, until, now)
        except BaseException:
            # A refused first switch leaves nothing behind - but only when host.json is PROVEN unchanged. An uncertain outcome
            # (for example a failed readback after the rename) keeps the copy, so `off` can still restore.
            if kept_now:
                try:
                    unchanged = path.read_bytes() == before_bytes
                except OSError:
                    unchanged = False
                if unchanged:
                    _before_path(path).unlink()
            raise


def _switch_on(path, mode, cap, write_token_file, current, before, before_bytes, until, now):
    """practice/live, always computed from the pre-session clover block (never from the current one)."""
    base = dict(before["clover"])
    if mode == "practice":
        block = {**base, "writeMode": "dry-run", "dailyWriteCap": cap}
    else:
        _until(until, now)                      # a bad --until is refused before anything else is looked at
        if not isinstance(write_token_file, str) or not write_token_file.startswith("/"):
            raise Refused("write-token-file")
        if os.path.realpath(write_token_file) == os.path.realpath(base.get("tokenFile", "")):
            raise Refused("write-token-is-read-token")
        problem = credential.inspect(write_token_file)
        if problem:
            raise Refused(f"write-token-{problem}")
        block = {**base, "writeMode": "live", "writes": True, "liveApproved": True, "writeTokenFile": write_token_file,
                 "dailyWriteCap": cap, "liveUntil": _until(until, now)}    # re-read last, right before the write
    try:
        host._replace_host(path, {**current, "clover": block})
    except host.HostConfigError:
        raise Refused("would-not-load") from None
    return {"result": "ok", "mode": mode, "dailyWriteCap": cap, "changedKeys": sorted(k for k in block if block.get(k) != base.get(k)),
            "beforeSha": _sha(before_bytes), "afterSha": _sha(path.read_bytes()), "next": NEXT}


def main(argv=None, now=time.time):
    ap = argparse.ArgumentParser(prog="scripts/hass/clover_switch.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("practice", "live", "off", "status"))
    ap.add_argument("--host", required=True)
    ap.add_argument("--cap", type=int, default=DEFAULT_CAP)
    ap.add_argument("--write-token-file")
    ap.add_argument("--until")
    args = ap.parse_args(argv)
    os.umask(0o077)
    try:
        out, code = switch(args.host, args.mode, args.cap, args.write_token_file, args.until, now), 0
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
