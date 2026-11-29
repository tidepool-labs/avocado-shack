#!/usr/bin/env python3
"""Attended Clover write switch for ONE session: `practice | arm | live | off | fence | status` on host.json's `clover` block (#679).

  practice  writeMode dry-run + dailyWriteCap N (default 4). Practice "yes" replies are recorded in rehearsal.sqlite3; nothing reaches the till.
  arm       arms the fail-closed fence: a transient user timer `hass-clover-fence` that runs `fence` at --at "YYYY-MM-DD HH:MM" (local
            time = the session's end), then checks the timer is active. An already armed fence is never replaced.
  live      writeMode live + writes + liveApproved + writeTokenFile P + dailyWriteCap N + liveUntil = --until "YYYY-MM-DD HH:MM"
            (local time = the session's end, stored with its UTC offset). The ENGINE refuses every draft and approval at or after
            liveUntil (hass/clover/apply.py), so a worker that loads this block late - after a fence that could not finish, a restart,
            a resumed enable - still cannot write. REFUSED unless hass-clover-fence.timer is active (no fence = no live), and unless
            --until is in the future and at most 6 hours away, checked under the host writer lock right before the write.
            The write token file is checked by stat only (hass/clover/credential.inspect); it is never opened.
            It must differ from the read token file.
  off       puts the pre-session `clover` block back (attended; restart the worker afterwards). When nothing else in host.json changed,
            the file is byte-identical to before. When another key changed during the session (for example the site owner's own edit),
            only the clover block is restored, the other keys stay as they are, and `byteIdentical` is false.
  fence     the fail-closed end (the timer, or the operator on any failure): FIRST stops hass-worker and checks it is stopped - so a
            worker that loaded a live block can no longer write, whatever happens to the host lock - THEN restores the pre-session
            block (waiting up to --wait seconds for the host writer lock), verifies it, and only then restarts the worker.
            "Stopped" needs POSITIVE evidence: `is-active` answers exactly inactive/failed (exit 3) AND MainPID is 0. A manager that
            cannot be read, an interrupted query or any other answer is NOT a stop.
            writeGate = `closed` (restarted after a verified restore) or `closed-worker-stopped` (worker proven stopped and left
            stopped); anything else is `unknown` (no cleanup may start on it). Every outcome other than `closed` exits 1.
  status    which mode is set, and whether the pre-session copy is kept.

The first practice/live keeps the exact pre-session bytes beside host.json (<host>.clover-before, 0600, created once, never overwritten).
Every switch is computed from that copy, so practice -> live -> practice never carries keys over. The copy is removed only after a restore
is verified, and kept whenever a switch's outcome is uncertain. Each change holds the host writer lock, is written atomically and must load
through hass/host.load_host, or the old file stays.
Prints ONE JSON line: mode, key names, short sha256 values. Never a path, token, merchant id or price.
Exit 0 ok, 1 fence/arm not fully done (see writeGate / reason), 2 refused.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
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
WORKER = "hass-worker"
FENCE = "hass-clover-fence"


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


def _ask(run, argv):
    """(exit code, stripped stdout) of a systemctl query; (None, "") when the query itself fails (no manager, interrupted)."""
    try:
        done = run(argv, check=False, capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return None, ""
    return done.returncode, (done.stdout or "").strip()


def _active(run, unit):
    """True only when systemd answers exactly `active` for the unit."""
    return _ask(run, ["systemctl", "--user", "is-active", unit]) == (0, "active")


def _stopped(run, unit):
    """True only on POSITIVE evidence the unit runs nothing: is-active says inactive/failed (exit 3) AND its MainPID is 0.
    An unreadable manager, an interrupted query or any other state (activating, deactivating, reloading, unknown) is not a stop."""
    if _ask(run, ["systemctl", "--user", "is-active", unit]) not in ((3, "inactive"), (3, "failed")):
        return False
    return _ask(run, ["systemctl", "--user", "show", "-p", "MainPID", "--value", unit]) == (0, "0")


def _until(at, now):
    """--until "YYYY-MM-DD HH:MM" (local) -> (ISO with offset, epoch); refused unless it is in the future and <= MAX_SESSION away."""
    if not isinstance(at, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d", at):
        raise Refused("until")
    try:
        iso = datetime.strptime(at, "%Y-%m-%d %H:%M").astimezone().isoformat(timespec="seconds")
    except ValueError:
        raise Refused("until") from None
    epoch = until_epoch(iso)
    if epoch is None or not now() < epoch <= now() + MAX_SESSION:
        raise Refused("until-not-ahead")    # past (the session already ended) or too far away
    return iso, epoch


def _restore(path):
    """Put the pre-session clover block back and VERIFY it; only then is the kept copy removed. The writer lock must be held."""
    current = _load(path)
    before_bytes, before = _read_before(path)
    if before is None:
        if _mode_word(current.get("clover")) == "read-only":
            return {"mode": "read-only", "already": True}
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


def switch(path, mode, cap=DEFAULT_CAP, write_token_file=None, run=subprocess.run, until=None, now=time.time):
    path = Path(path)
    with editor._writer_lock(path.resolve().parent) as held:
        if not held:
            raise Refused("busy")
        current_bytes = path.read_bytes() if path.is_file() else b""
        current = _load(path)
        before_bytes, before = _read_before(path)
        if mode == "status":
            out = {"result": "ok", "mode": _mode_word(current.get("clover")), "beforeKept": before is not None}
            until = until_epoch((current.get("clover") or {}).get("liveUntil"))
            if until is not None:
                out["sessionEnded"] = now() >= until     # the engine refuses every live write from then on
            return out, 0
        if mode == "off":
            if before is None:
                raise Refused("no-before-copy")
            return {"result": "ok", **_restore(path), "next": "systemctl --user restart hass-worker"}, 0
        if type(cap) is not int or not 1 <= cap <= 200:
            raise Refused("cap")
        if mode == "live" and not _active(run, FENCE + ".timer"):
            raise Refused("no-fence")            # arm the fail-closed fence before the till can be written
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
            # (for example a failed readback after the rename) keeps the copy, so `off` / `fence` can still restore.
            if kept_now:
                try:
                    unchanged = path.read_bytes() == before_bytes
                except OSError:
                    unchanged = False
                if unchanged:
                    _before_path(path).unlink()
            raise


def _switch_on(path, mode, cap, write_token_file, current, before, before_bytes, until=None, now=time.time):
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
        block = {**base, "writeMode": "live", "writes": True, "liveApproved": True, "writeTokenFile": write_token_file, "dailyWriteCap": cap}
        # The deadline is read LAST, under the host writer lock, right before the write: an enable that resumes after the
        # session end (for example while a fence waited for this lock) is refused here, and a block written a moment before the
        # end is refused by the engine from the end on (config liveUntil).
        block["liveUntil"] = _until(until, now)[0]
    try:
        host._replace_host(path, {**current, "clover": block})
    except host.HostConfigError:
        raise Refused("would-not-load") from None
    return {"result": "ok", "mode": mode, "dailyWriteCap": cap, "changedKeys": sorted(k for k in block if block.get(k) != base.get(k)),
            "beforeSha": _sha(before_bytes), "afterSha": _sha(path.read_bytes()), "next": "systemctl --user restart hass-worker"}, 0


def fence(path, wait=120, run=subprocess.run, sleep=time.sleep, monotonic=time.monotonic):
    """Stop the worker first (independent of the host lock), then restore + verify, then restart. Never returns quietly."""
    path = Path(path)
    out: dict = {"result": "fence"}
    _ask(run, ["systemctl", "--user", "stop", WORKER])     # its answer proves nothing; only _stopped below counts
    stopped = _stopped(run, WORKER)                       # positive evidence only; an unreadable manager is not a stop
    out["workerStopped"] = stopped
    restored, deadline = None, monotonic() + max(0, wait)
    while True:
        try:
            with editor._writer_lock(path.resolve().parent) as held:
                if held:
                    restored = _restore(path)
        except Refused as exc:
            out["restore"] = exc.word
            break
        except (OSError, host.HostConfigError, editor.UnsafeState) as exc:
            out["restore"] = type(exc).__name__
            break
        if restored is not None or monotonic() >= deadline:
            break
        sleep(1)
    if restored is None:
        out.setdefault("restore", "busy")
        # Settings may still say live, so the worker stays down. Proven stopped = Hass cannot write to the till.
        out["writeGate"] = "closed-worker-stopped" if stopped else "unknown"
        return out, 1
    out.update(restore="ok", settings=restored)
    running = _ask(run, ["systemctl", "--user", "restart", WORKER])[0] == 0 and _active(run, WORKER)
    out["workerRestarted"] = running
    if running:
        out["writeGate"] = "closed"                      # restarted after a verified read-only restore
        return out, 0
    out["writeGate"] = "closed-worker-stopped" if _stopped(run, WORKER) else "unknown"
    return out, 1


def arm(path, at, run=subprocess.run):
    """Arm the fence timer for `at` (local "YYYY-MM-DD HH:MM") and prove it is active. An armed fence is never replaced."""
    if not isinstance(at, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d", at):
        raise Refused("at")
    if _active(run, FENCE + ".timer"):
        raise Refused("already-armed")
    argv = ["systemd-run", "--user", "--unit", FENCE, f"--on-calendar={at}:00", "--timer-property=AccuracySec=1s",
            sys.executable, "-B", str(Path(__file__).resolve()), "fence", "--host", str(Path(path).resolve())]
    if run(argv, check=False, capture_output=True).returncode != 0:
        return {"result": "arm", "armed": False, "reason": "systemd-run"}, 1
    if not _active(run, FENCE + ".timer"):
        return {"result": "arm", "armed": False, "reason": "not-active"}, 1
    return {"result": "ok", "armed": True, "at": at, "next": f"systemctl --user list-timers {FENCE}.timer"}, 0


def main(argv=None, run=subprocess.run, sleep=time.sleep, monotonic=time.monotonic, now=time.time):
    ap = argparse.ArgumentParser(prog="scripts/hass/clover_switch.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("practice", "arm", "live", "off", "fence", "status"))
    ap.add_argument("--host", required=True)
    ap.add_argument("--cap", type=int, default=DEFAULT_CAP)
    ap.add_argument("--write-token-file")
    ap.add_argument("--at")
    ap.add_argument("--until")
    ap.add_argument("--wait", type=int, default=120)
    args = ap.parse_args(argv)
    os.umask(0o077)
    try:
        if args.mode == "fence":
            out, code = fence(args.host, args.wait, run, sleep, monotonic)
        elif args.mode == "arm":
            out, code = arm(args.host, args.at, run)
        else:
            out, code = switch(args.host, args.mode, args.cap, args.write_token_file, run, args.until, now)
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
