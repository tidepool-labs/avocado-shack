#!/usr/bin/env python3
"""Isolated owner demo, slice D1: containment (no adapter yet).

    python3 -B scripts/hass/isolated_demo.py preflight [--rev REV]

Exports a read-only code image of REV (default HEAD; only hass/ and scripts/hass/) with `git archive`, checks the
launch plan, starts a bubblewrap guest with every namespace unshared, no capability, no inherited environment and a new
session, and runs this file's `guest` step inside it FIRST. The guest sees only read-only /usr and /code, its own
/proc, /dev, /tmp and /home/guest. It must find: only its own `lo`, no unix socket, no mount outside that set,
/usr and /code read-only, no capability, only the allowed environment, the code image digest it was launched for and a
fresh state dir for this session. One JSON line is printed: verdict `contained` (exit 0) or `refused` with a reason
(exit 2). An unsafe or unreadable condition refuses before any adapter could start. Nothing outside the guest is read
after launch; the guest is not given a host path, socket, service, store, inbox or key.
"""
from __future__ import annotations

import argparse, hashlib, io, json, os, re, secrets, shutil, stat, subprocess, sys, tarfile, tempfile  # noqa: E401
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
IMAGE_PATHS = ("hass", "scripts/hass")
GUEST_CODE, GUEST_HOME = "/code", "/home/guest"
SYSTEM_RO = ("/usr",)
SYMLINKS = (("usr/bin", "/bin"), ("usr/sbin", "/sbin"), ("usr/lib", "/lib"), ("usr/lib64", "/lib64"))
TOP_LEVEL = {"usr", "bin", "sbin", "lib", "lib64", "code", "proc", "dev", "tmp", "home"}
MOUNTS = {"/", "/usr", GUEST_CODE, "/proc", "/dev", "/tmp", GUEST_HOME}
READ_ONLY = {"/usr", GUEST_CODE}
ENV = {"PATH": "/usr/bin", "HOME": GUEST_HOME, "PWD": GUEST_HOME, "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
ENV_SESSION, ENV_IMAGE = "HASS_DEMO_SESSION", "HASS_DEMO_IMAGE"
FLAGS = ("--unshare-all", "--die-with-parent", "--new-session", "--clearenv", "--cap-drop", "ALL")


class Refused(Exception):
    """The launch or the guest is unsafe or cannot be verified (exit 2)."""


# -- outside: code image and launch plan ----------------------------------------------------------------------------
def image_digest(root: Path) -> str:
    """sha256 over every entry's path, kind, executable bit and bytes, in path order; a symlink or special file refuses."""
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        st = os.lstat(p)
        rel = p.relative_to(root).as_posix()
        if stat.S_ISDIR(st.st_mode): h.update(f"d {rel}\n".encode())
        elif stat.S_ISREG(st.st_mode):
            h.update(f"f {rel} {int(bool(st.st_mode & 0o111))} ".encode()); h.update(hashlib.sha256(p.read_bytes()).digest())
        else: raise Refused(f"image entry is not a plain file or directory: {rel}")
    return h.hexdigest()


def export_image(rev: str, dest: Path) -> str:
    """`git archive REV hass scripts/hass` into DEST (plain files and dirs only), made read-only; returns its digest."""
    try: blob = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", rev, *IMAGE_PATHS],
                               check=True, capture_output=True).stdout
    except (OSError, subprocess.CalledProcessError): raise Refused("cannot export the code image") from None
    with tarfile.open(fileobj=io.BytesIO(blob)) as tar:
        for m in tar.getmembers():
            if not (m.isdir() or m.isfile()) or m.name.startswith("/") or ".." in Path(m.name).parts:
                raise Refused(f"code image entry refused: {m.name}")
        tar.extractall(dest, filter="data")
    for p in sorted(dest.rglob("*"), reverse=True) + [dest]:
        os.chmod(p, (0o555 if p.is_dir() else (0o555 if os.stat(p).st_mode & 0o111 else 0o444)))
    return image_digest(dest)


def plan(image: Path, session: str, digest: str) -> list[tuple]:
    steps = [("ro-bind", s, s) for s in SYSTEM_RO] + [("symlink", t, d) for t, d in SYMLINKS]
    steps += [("ro-bind", str(image), GUEST_CODE), ("proc", "/proc"), ("dev", "/dev"), ("tmpfs", "/tmp"),
              ("tmpfs", GUEST_HOME), ("chdir", GUEST_HOME)]
    steps += [("setenv", k, v) for k, v in ENV.items()] + [("setenv", ENV_SESSION, session), ("setenv", ENV_IMAGE, digest)]
    return steps


def check_plan(steps: list[tuple], image: Path) -> None:
    """Refuses any step outside the allowed shape: only /usr and the exported image bound (read-only), fixed symlinks,
    tmpfs only at /tmp and the guest home, only the allowed environment, no extra bwrap option."""
    allowed_env = set(ENV) | {ENV_SESSION, ENV_IMAGE}
    for s in steps:
        kind = s[0]
        if kind == "ro-bind" and ((s[1], s[2]) in {(x, x) for x in SYSTEM_RO} or (s[1], s[2]) == (str(image), GUEST_CODE)):
            continue
        if kind == "symlink" and (s[1], s[2]) in set(SYMLINKS): continue
        if kind in ("proc", "dev") and s[1] == "/" + kind: continue
        if kind == "tmpfs" and s[1] in ("/tmp", GUEST_HOME): continue
        if kind == "chdir" and s[1] == GUEST_HOME: continue
        if kind == "setenv" and s[1] in allowed_env and (s[1] not in ENV or s[2] == ENV[s[1]]): continue
        raise Refused(f"launch plan step refused: {kind} {' '.join(map(str, s[1:]))}")
    if sum(1 for s in steps if s[:3] == ("ro-bind", str(image), GUEST_CODE)) != 1: raise Refused("code image not bound once")


def to_argv(steps: list[tuple], extra: tuple = ()) -> list[str]:
    if not (bwrap := shutil.which("bwrap")): raise Refused("bubblewrap is not installed")
    argv = [bwrap, *FLAGS, *extra]
    for s in steps: argv += ["--" + s[0], *map(str, s[1:])]
    return argv + ["--", "/usr/bin/python3", "-B", "-I", f"{GUEST_CODE}/scripts/hass/isolated_demo.py", "guest"]


def launch(argv: list[str], timeout: float = 60) -> dict:
    try: done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env={})
    except (OSError, subprocess.TimeoutExpired) as e: raise Refused(f"guest did not run: {type(e).__name__}") from None
    lines = done.stdout.strip().splitlines()
    try: verdict = json.loads(lines[-1]) if len(lines) == 1 else None
    except ValueError: verdict = None
    if not isinstance(verdict, dict) or verdict.get("verdict") not in ("contained", "refused"):
        raise Refused(f"guest gave no verdict (exit {done.returncode})")
    if (verdict["verdict"] == "contained") != (done.returncode == 0): raise Refused("guest verdict and exit disagree")
    return verdict


def preflight(rev: str) -> dict:
    base = Path(tempfile.mkdtemp(prefix="hass-isolated-"))
    try:
        image = base / "image"; image.mkdir()
        digest, session = export_image(rev, image), secrets.token_hex(16)
        steps = plan(image, session, digest)
        check_plan(steps, image)
        v = launch(to_argv(steps))
        if v["verdict"] == "contained" and (v.get("session"), v.get("image")) != (session, digest):
            raise Refused("guest reported another session or image")
        return {**v, "rev": rev}
    finally:
        for p in [base, *base.rglob("*")]:
            if p.is_dir() and not p.is_symlink(): os.chmod(p, 0o700)
        shutil.rmtree(base, ignore_errors=True)


# -- inside the guest -------------------------------------------------------------------------------------------------
def net_interfaces(text: str) -> set[str]:
    return {line.split(":", 1)[0].strip() for line in text.splitlines()[2:] if ":" in line}


def mounts(text: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) < 6: raise Refused("mount table unreadable")
        out[f[4]] = set(f[5].split(","))
    return out


def guest_checks(env: dict, read) -> dict:
    """Every check reads only guest paths through `read(path) -> str`; any failure raises Refused."""
    checks = {}
    if net_interfaces(read("/proc/net/dev")) != {"lo"}: raise Refused("a network device other than the guest's own lo")
    checks["net"] = "lo only"
    if len(read("/proc/net/unix").splitlines()) > 1: raise Refused("a unix socket is reachable")
    checks["unix"] = "none"
    m = mounts(read("/proc/self/mountinfo"))
    extra = {p for p in m if p not in MOUNTS and not p.startswith("/dev/")}
    if extra or not MOUNTS <= set(m): raise Refused("mount set differs from the allowed set")
    if any("ro" not in m[p] for p in READ_ONLY): raise Refused("system or code mount is writable")
    checks["mounts"] = "allowed set, /usr and /code read-only"
    cap = re.search(r"^CapEff:\s*([0-9a-f]+)$", read("/proc/self/status"), re.M)
    if not cap or int(cap.group(1), 16): raise Refused("guest holds a capability")
    checks["caps"] = "none"
    if set(env) != set(ENV) | {ENV_SESSION, ENV_IMAGE} or any(env[k] != v for k, v in ENV.items()):
        diff = sorted(set(env) ^ (set(ENV) | {ENV_SESSION, ENV_IMAGE})) or sorted(k for k in ENV if env[k] != ENV[k])
        raise Refused(f"environment differs from the allowed set: {', '.join(diff)}")
    if not re.fullmatch(r"[0-9a-f]{32}", env[ENV_SESSION]): raise Refused("session id malformed")
    checks["env"] = "allowed set"
    return checks


def guest() -> int:
    try:
        checks = guest_checks(dict(os.environ), lambda p: Path(p).read_text())
        if set(os.listdir("/")) - TOP_LEVEL or os.listdir("/home") != ["guest"]: raise Refused("unexpected top-level entry")
        checks["paths"] = "no host path"
        if image_digest(Path(GUEST_CODE)) != os.environ[ENV_IMAGE]: raise Refused("code image digest differs")
        state = Path(GUEST_HOME) / "state"
        state.mkdir(mode=0o700)  # FileExistsError -> refused: state must be new for this session
        (state / "session").write_text(os.environ[ENV_SESSION])
        checks["state"] = "fresh"
    except (Refused, OSError, KeyError, ValueError) as e:
        print(json.dumps({"verdict": "refused", "reason": str(e) if isinstance(e, Refused) else type(e).__name__}))
        return 2
    print(json.dumps({"verdict": "contained", "session": os.environ[ENV_SESSION], "image": os.environ[ENV_IMAGE],
                      "checks": checks}))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("guest", help="(inside the guest only) run the containment checks")
    pf = sub.add_parser("preflight", help="export the code image, launch the guest, print its verdict")
    pf.add_argument("--rev", default="HEAD")
    a = ap.parse_args(argv)
    if a.cmd == "guest": return guest()
    try: v = preflight(a.rev)
    except Refused as e: v = {"verdict": "refused", "reason": str(e), "rev": a.rev}
    print(json.dumps(v, sort_keys=True))
    return 0 if v["verdict"] == "contained" else 2


if __name__ == "__main__":
    sys.exit(main())
