#!/usr/bin/env python3
"""Isolated owner demo, slice D1: containment (no adapter yet).

    python3 -B scripts/hass/isolated_demo.py preflight [--rev REV]

Builds three read-only inputs: a curated, versioned runtime image (the interpreter, its standard library minus tests
and GUI, git, and exactly the shared libraries `ldd` lists for them; mounted as /usr), a code image of REV (`git
archive`, only hass/ and scripts/hass/; /code) and the PINNED VERIFIER (this launcher's own file, never taken from REV;
/verifier). REV must carry a byte-identical copy of the verifier, else it refuses before launch.
The launch plan is checked as data, then a bubblewrap guest starts with every namespace unshared, no capability, no
inherited environment and a new session, and runs /verifier's `guest` step FIRST. It must find: only its own `lo`, no
unix socket, exactly the allowed mounts (type, source root and device of each bind, read-only where required, only
bubblewrap's six /dev nodes), no capability, only the allowed environment, each image's digest, and a fresh state
dir. One JSON line: verdict `contained` (exit 0) or `refused` with a reason (exit 2). An unsafe or
unreadable condition refuses before any adapter could start; the guest is given no host path, socket, service or key.
"""
from __future__ import annotations

import argparse, hashlib, io, json, os, re, secrets, shutil, stat, subprocess, sys, tarfile, tempfile  # noqa: E401
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parent.parent.parent  # the checkout (outside); "/" in the guest, where it is never used
IMAGE_PATHS = ("hass", "scripts/hass")
GUEST_CODE, GUEST_HOME, GUEST_VERIFIER = "/code", "/home/guest", "/verifier"
RUNTIME_VERSION = "hass-isolated-runtime-1"
STDLIB_SKIP = {"test", "idlelib", "tkinter", "turtledemo", "ensurepip", "lib2to3", "site-packages", "dist-packages",
               "__pycache__"}
DYNLOAD_SKIP = re.compile(r"^(_test|_ctypes_test|_?xx|_curses|readline|_dbm|_gdbm|ossaudiodev)")
SYMLINKS = (("usr/bin", "/bin"), ("usr/sbin", "/sbin"), ("usr/lib", "/lib"), ("usr/lib64", "/lib64"))
TOP_LEVEL = {"usr", "bin", "sbin", "lib", "lib64", "code", "verifier", "proc", "dev", "tmp", "home"}
BINDS = ("/usr", GUEST_CODE, GUEST_VERIFIER)  # read-only binds: source root and device checked in the guest
DEV_NODES = {"null": (1, 3), "zero": (1, 5), "full": (1, 7), "random": (1, 8), "urandom": (1, 9), "tty": (5, 0)}
DEV_LINKS = {"core": "/proc/kcore", "fd": "/proc/self/fd", "ptmx": "pts/ptmx", "stdin": "/proc/self/fd/0",
             "stdout": "/proc/self/fd/1", "stderr": "/proc/self/fd/2"}
MOUNTS = {"/": ("tmpfs", None), "/proc": ("proc", "/"), "/dev": ("tmpfs", "/"), "/dev/pts": ("devpts", "/"),
          "/tmp": ("tmpfs", "/"), GUEST_HOME: ("tmpfs", "/"), **{f"/dev/{d}": ("devtmpfs", f"/{d}") for d in DEV_NODES}}
ENV = {"PATH": "/usr/bin", "HOME": GUEST_HOME, "PWD": GUEST_HOME, "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
ENV_SESSION, ENV_IMAGE, ENV_RUNTIME, ENV_VERIFIER, ENV_BINDS = (
    "HASS_DEMO_SESSION", "HASS_DEMO_IMAGE", "HASS_DEMO_RUNTIME", "HASS_DEMO_VERIFIER", "HASS_DEMO_BINDS")
ENV_DIGESTS = {"/usr": ENV_RUNTIME, GUEST_CODE: ENV_IMAGE, GUEST_VERIFIER: ENV_VERIFIER}
FLAGS = ("--unshare-all", "--die-with-parent", "--new-session", "--clearenv", "--cap-drop", "ALL")


class Refused(Exception):
    """The launch or the guest is unsafe or cannot be verified (exit 2)."""


# -- outside: runtime, code and verifier images, launch plan ------------------------------------------------------------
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


def seal(dest: Path) -> str:
    """Make DEST read-only (directories and files) and return its digest."""
    for p in sorted(dest.rglob("*"), reverse=True) + [dest]:
        os.chmod(p, (0o555 if p.is_dir() else (0o555 if os.stat(p).st_mode & 0o111 else 0o444)))
    return image_digest(dest)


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
    return seal(dest)


def runtime_files() -> dict[str, Path]:
    """The curated runtime as {path under /usr: host file}: python3, its stdlib (no tests/GUI/site packages, no link out of
    it), git, and the ELF loader plus every shared library `ldd` lists for them. Anything unresolvable refuses."""
    py, git = Path(os.path.realpath("/usr/bin/python3")), Path(os.path.realpath("/usr/bin/git"))
    std, files = Path("/usr/lib") / py.name, {"bin/python3": py, "bin/git": git}
    for p in sorted(std.rglob("*")):
        rel = p.relative_to(std)
        if STDLIB_SKIP & set(rel.parts) or rel.parts[0].startswith("config-") or not p.is_file(): continue
        if p.is_symlink() and not p.resolve().is_relative_to(std): continue  # e.g. sitecustomize.py -> /etc
        if rel.parts[0] == "lib-dynload" and DYNLOAD_SKIP.match(p.name): continue
        files[f"lib/{py.name}/{rel.as_posix()}"] = p
    for exe in [py, git] + [f for k, f in files.items() if k.endswith(".so")]:
        try: done = subprocess.run(["ldd", str(exe)], capture_output=True, text=True)
        except OSError: raise Refused("cannot run ldd") from None
        if done.returncode and "statically linked" not in done.stdout + done.stderr:
            raise Refused(f"cannot list the libraries of {exe.name}")
        for lib in re.findall(r"(?:=>\s*|^\s*)(/\S+)\s+\(0x", done.stdout, re.M):
            files[re.sub(r"^/(usr/)?", "", lib)] = Path(os.path.realpath(lib))
    return files


def build_runtime(dest: Path) -> str:
    for rel, src in runtime_files().items():
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest / rel); os.chmod(dest / rel, 0o555 if os.stat(src).st_mode & 0o111 else 0o444)
    (dest / "share" / "hass-isolated").mkdir(parents=True)
    (dest / "share" / "hass-isolated" / "VERSION").write_text(RUNTIME_VERSION + "\n")
    return seal(dest)


def build_verifier(image: Path, dest: Path) -> str:
    """The verifier is this launcher's own file, never REV's; REV must carry an identical copy."""
    shutil.copyfile(HERE, dest / HERE.name)
    shipped = image / "scripts" / "hass" / HERE.name
    if not shipped.is_file() or shipped.read_bytes() != HERE.read_bytes():
        raise Refused("the selected revision carries another verifier than the pinned one")
    return seal(dest)


def mount_id(path: Path, table: str | None = None) -> str:
    """`major:minor root` of a bind source as the guest's mountinfo shows it: the device and the path inside the
    filesystem of the host mount that holds it (longest mount point prefix)."""
    path = path.resolve()
    rows = [line.split() for line in (table or Path("/proc/self/mountinfo").read_text()).splitlines()]
    dev, root, point = max(((r[2], r[3], Path(r[4])) for r in rows if path.is_relative_to(r[4])),
                           key=lambda r: len(r[2].parts))
    return f"{dev} {(Path(root) / path.relative_to(point)).as_posix()}"


def plan(images: dict[str, Path], session: str, digests: dict[str, str]) -> list[tuple]:
    steps = [("ro-bind", str(images[t]), t) for t in BINDS] + [("symlink", t, d) for t, d in SYMLINKS]
    steps += [("proc", "/proc"), ("dev", "/dev"), ("tmpfs", "/tmp"), ("tmpfs", GUEST_HOME), ("chdir", GUEST_HOME)]
    steps += [("setenv", k, v) for k, v in ENV.items()] + [("setenv", ENV_SESSION, session)]
    steps += [("setenv", ENV_DIGESTS[t], digests[t]) for t in BINDS]
    return steps + [("setenv", ENV_BINDS, json.dumps({t: mount_id(images[t]) for t in BINDS}, sort_keys=True))]


def check_plan(steps: list[tuple], images: dict[str, Path]) -> None:
    """Refuses any step outside the allowed shape: only the three images bound (read-only, once each), fixed symlinks,
    tmpfs only at /tmp and the guest home, only the allowed environment, no extra bwrap option."""
    allowed_env = set(ENV) | {ENV_SESSION, ENV_BINDS, *ENV_DIGESTS.values()}
    binds = {(str(images[t]), t) for t in BINDS}
    for s in steps:
        kind = s[0]
        if kind == "ro-bind" and (s[1], s[2]) in binds: continue
        if kind == "symlink" and (s[1], s[2]) in set(SYMLINKS): continue
        if kind in ("proc", "dev") and s[1] == "/" + kind: continue
        if kind == "tmpfs" and s[1] in ("/tmp", GUEST_HOME): continue
        if kind == "chdir" and s[1] == GUEST_HOME: continue
        if kind == "setenv" and s[1] in allowed_env and (s[1] not in ENV or s[2] == ENV[s[1]]): continue
        raise Refused(f"launch plan step refused: {kind} {' '.join(map(str, s[1:]))}")
    if any(sum(1 for s in steps if s[:1] == ("ro-bind",) and (s[1], s[2]) == b) != 1 for b in binds):
        raise Refused("an image is not bound exactly once")


def to_argv(steps: list[tuple], extra: tuple = (), script: str = f"{GUEST_VERIFIER}/{HERE.name}") -> list[str]:
    if not (bwrap := shutil.which("bwrap")): raise Refused("bubblewrap is not installed")
    argv = [bwrap, *FLAGS, *extra]
    for s in steps: argv += ["--" + s[0], *map(str, s[1:])]
    return argv + ["--", "/usr/bin/python3", "-B", "-I", "-S", script, "guest"]


def launch(argv: list[str], timeout: float = 120) -> dict:
    try: done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env={})
    except (OSError, subprocess.TimeoutExpired) as e: raise Refused(f"guest did not run: {type(e).__name__}") from None
    lines = done.stdout.strip().splitlines()
    try: verdict = json.loads(lines[-1]) if len(lines) == 1 else None
    except ValueError: verdict = None
    if not isinstance(verdict, dict) or verdict.get("verdict") not in ("contained", "refused"):
        raise Refused(f"guest gave no verdict (exit {done.returncode})")
    if (verdict["verdict"] == "contained") != (done.returncode == 0): raise Refused("guest verdict and exit disagree")
    return verdict


def build_images(base: Path, rev: str) -> tuple[dict[str, Path], dict[str, str]]:
    images = {t: base / n for t, n in zip(BINDS, ("runtime", "image", "verifier"))}
    for p in images.values(): p.mkdir()
    digests = {GUEST_CODE: export_image(rev, images[GUEST_CODE]), "/usr": build_runtime(images["/usr"])}
    digests[GUEST_VERIFIER] = build_verifier(images[GUEST_CODE], images[GUEST_VERIFIER])
    return images, digests


def unseal_remove(base: Path) -> None:
    for p in [base, *base.rglob("*")]:
        if p.is_dir() and not p.is_symlink(): os.chmod(p, 0o700)
    shutil.rmtree(base, ignore_errors=True)


def preflight(rev: str) -> dict:
    base = Path(tempfile.mkdtemp(prefix="hass-isolated-"))
    try:
        images, digests = build_images(base, rev)
        session = secrets.token_hex(16)
        steps = plan(images, session, digests)
        check_plan(steps, images)
        v = launch(to_argv(steps))
        if v["verdict"] == "contained" and (v.get("session"), v.get("digests")) != (session, digests):
            raise Refused("guest reported another session or image")
        return {**v, "rev": rev, "runtime": RUNTIME_VERSION}
    finally:
        unseal_remove(base)


# -- inside the guest -------------------------------------------------------------------------------------------------
def net_interfaces(text: str) -> set[str]:
    return {line.split(":", 1)[0].strip() for line in text.splitlines()[2:] if ":" in line}


def mounts(text: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) < 10 or "-" not in f[6:] or f[4] in out: raise Refused("mount table unreadable")
        sep = f.index("-", 6)
        out[f[4]] = {"dev": f[2], "root": f[3], "opts": set(f[5].split(",")), "type": f[sep + 1]}
    return out


def guest_checks(env: dict, read) -> dict:
    """Every check reads only guest paths through `read(path) -> str`; any failure raises Refused."""
    checks = {}
    if net_interfaces(read("/proc/net/dev")) != {"lo"}: raise Refused("a network device other than the guest's own lo")
    checks["net"] = "lo only"
    if len(read("/proc/net/unix").splitlines()) > 1: raise Refused("a unix socket is reachable")
    checks["unix"] = "none"
    allowed = set(ENV) | {ENV_SESSION, ENV_BINDS, *ENV_DIGESTS.values()}
    if set(env) != allowed or any(env[k] != v for k, v in ENV.items()):
        diff = sorted(set(env) ^ allowed) or sorted(k for k in ENV if env[k] != ENV[k])
        raise Refused(f"environment differs from the allowed set: {', '.join(diff)}")
    if not re.fullmatch(r"[0-9a-f]{32}", env[ENV_SESSION]): raise Refused("session id malformed")
    checks["env"] = "allowed set"
    m, binds = mounts(read("/proc/self/mountinfo")), json.loads(env[ENV_BINDS])
    if set(m) != set(MOUNTS) | set(BINDS) or set(binds) != set(BINDS): raise Refused("mount set differs from the allowed set")
    for point, (kind, root) in MOUNTS.items():
        if m[point]["type"] != kind or root not in (None, m[point]["root"]):
            raise Refused(f"mount {point} has another type or source")
    for point in BINDS:
        if f"{m[point]['dev']} {m[point]['root']}" != binds[point]: raise Refused(f"mount {point} has another source")
        if "ro" not in m[point]["opts"]: raise Refused(f"mount {point} is writable")
    checks["mounts"] = "allowed set; /usr, /code, /verifier read-only from their images"
    cap = re.search(r"^CapEff:\s*([0-9a-f]+)$", read("/proc/self/status"), re.M)
    if not cap or int(cap.group(1), 16): raise Refused("guest holds a capability")
    checks["caps"] = "none"
    return checks


def device_check(dev: Path = Path("/dev")) -> None:
    """Exactly bubblewrap's six device nodes, its fixed links, pts/ptmx and an empty shm; anything else refuses."""
    if set(os.listdir(dev)) != set(DEV_NODES) | set(DEV_LINKS) | {"pts", "shm"} or os.listdir(dev / "shm"):
        raise Refused("device set differs from the allowed set")
    for name, (major, minor) in {**DEV_NODES, "pts/ptmx": (5, 2)}.items():
        st = os.lstat(dev / name)
        if not stat.S_ISCHR(st.st_mode) or (os.major(st.st_rdev), os.minor(st.st_rdev)) != (major, minor):
            raise Refused(f"device {name} is not the expected node")
    if os.listdir(dev / "pts") != ["ptmx"] or any(os.readlink(dev / n) != t for n, t in DEV_LINKS.items()):
        raise Refused("device links differ from the allowed set")


def guest() -> int:
    try:
        env = dict(os.environ)
        checks = guest_checks(env, lambda p: Path(p).read_text())
        device_check()
        checks["devices"] = "the six bubblewrap nodes only"
        if set(os.listdir("/")) - TOP_LEVEL or os.listdir("/home") != ["guest"]: raise Refused("unexpected top-level entry")
        checks["paths"] = "no host path"
        if Path(__file__).resolve() != Path(GUEST_VERIFIER) / HERE.name: raise Refused("verifier not run from /verifier")
        digests = {t: image_digest(Path(t)) for t in BINDS}
        for t, d in digests.items():
            if d != env[ENV_DIGESTS[t]]: raise Refused(f"{t} image digest differs")
        if (Path("/usr/share/hass-isolated/VERSION").read_text().strip() != RUNTIME_VERSION):
            raise Refused("runtime image version differs")
        checks["images"] = "runtime, code and verifier digests match"
        state = Path(GUEST_HOME) / "state"
        state.mkdir(mode=0o700)  # FileExistsError -> refused: state must be new for this session
        (state / "session").write_text(env[ENV_SESSION])
        checks["state"] = "fresh"
    except (Refused, OSError, KeyError, ValueError) as e:
        print(json.dumps({"verdict": "refused", "reason": str(e) if isinstance(e, Refused) else type(e).__name__}))
        return 2
    print(json.dumps({"verdict": "contained", "session": env[ENV_SESSION], "digests": digests, "checks": checks}))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("guest", help="(inside the guest only) run the containment checks")
    pf = sub.add_parser("preflight", help="build the images, launch the guest, print its verdict")
    pf.add_argument("--rev", default="HEAD")
    a = ap.parse_args(argv)
    if a.cmd == "guest": return guest()
    try: v = preflight(a.rev)
    except Refused as e: v = {"verdict": "refused", "reason": str(e), "rev": a.rev}
    print(json.dumps(v, sort_keys=True))
    return 0 if v["verdict"] == "contained" else 2


if __name__ == "__main__":
    sys.exit(main())
