#!/usr/bin/env python3
"""Isolated owner demo, slice D1: containment (no adapter yet).

    python3 -B scripts/hass/isolated_demo.py preflight [--rev REV]

Read-only inputs: the curated runtime image (isolated_runtime.py + its pinned manifest; /usr), a code image of exactly
the files the pinned manifest (isolated_demo_manifest.txt) lists, at REV resolved first to a commit already in the
local store with every git transport and replacement object refused, each file read object by object and checked
against its id from the commit down (/code; the resolved id is reported), and the PINNED VERIFIER (this launcher's
own files and manifest, never REV's; /verifier; REV must carry
byte-identical copies or it refuses before launch). The plan is checked as data, then a bubblewrap guest (all
namespaces unshared, no capability, no inherited environment, new session) runs /verifier's `guest` step FIRST: only
its own `lo`, no unix socket, only the allowed environment, exactly the allowed mounts (type and source of each, the
source root and device of each bind, read-only binds), only bubblewrap's six /dev nodes, no capability, each image's
digest, a fresh state dir. Then, in that state dir, it builds the pinned fictitious baseline (one neighbour product) as a
NEW local Git store + linked writer worktree with no remote, alternates or hook, and verifies it (verify_start). Last
(slice D2a), the runtime image's own render stack (node + Playwright + headless Chromium, Pillow, tesseract) renders a
page the guest serves on its own loopback and reads it back (render_check).
One JSON line: `contained` (exit 0) or `refused` with a reason (exit 2), before any adapter.
"""
from __future__ import annotations

import argparse, hashlib, http.server, importlib.util, json, os, re, secrets, shutil, stat, subprocess, sys  # noqa: E401
import tempfile, threading  # noqa: E401
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parent.parent.parent  # the checkout (outside); "/" in the guest, where it is never used
GUEST_CODE, GUEST_HOME, GUEST_VERIFIER = "/code", "/home/guest", "/verifier"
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
BASELINE_DIR, WRITER_BRANCH = "isolated_demo_baseline", "hass/content"
GIT_ENV = {"PATH": "/usr/bin", "HOME": GUEST_HOME, "LANG": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
           "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"}
GIT_CONFIG = {"core.hookspath": "/dev/null", "gc.auto": "0", "maintenance.auto": "false",
              "user.name": "Practice Owner", "user.email": "practice@example.invalid"}
GIT_KEYS = set(GIT_CONFIG) | {"core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates"}
GITDIR_ENTRIES = {"COMMIT_EDITMSG", "HEAD", "config", "index", "logs", "objects", "refs", "worktrees"}
WORKTREE_ENTRIES = {"HEAD", "ORIG_HEAD", "commondir", "gitdir", "index", "logs"}
PROBE_WORDS = "PRACTICE SHACK"
PROBE_HTML = ('<!doctype html><title>render check</title><body style="margin:0;background:#fff"><h1 style="margin:0;'
              f"padding:40px;font:bold 64px 'Liberation Sans'\">{PROBE_WORDS}</h1>")


def _sibling(name: str):
    """A module next to this file (the guest's /verifier holds both pinned files; -I keeps the script dir off sys.path)."""
    spec = importlib.util.spec_from_file_location(name, HERE.parent / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


rt = _sibling("isolated_runtime")
Refused, image_digest, seal = rt.Refused, rt.image_digest, rt.seal  # Refused: unsafe or unverifiable (exit 2)
MANIFEST = "isolated_demo_manifest.txt"
RENDER_ENV = {"PATH": "/usr/bin", "LANG": "C.UTF-8", "PLAYWRIGHT_BROWSERS_PATH": f"/usr/{rt.RENDER}/browsers",
              "FONTCONFIG_FILE": f"/usr/{rt.FONTCONFIG_FILE}"}  # the render tools only; the guest's own env is unchanged
VERIFIER_FILES = (HERE.name, "isolated_runtime.py", "isolated_runtime_manifest.txt", MANIFEST)
NEVER_EXPORTED = re.compile(r"(hass/(content|tests|clover)/|hass/(host|receiver|publish_live|stock_site|runtime_release)"
                            r"\.py$|scripts/hass/live_|.*\.sh$)")  # shop data, fixtures, live clients/admin: a belt
HOST_GIT_ENV = {"PATH": "/usr/bin", "LANG": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "none",
                "GIT_NO_REPLACE_OBJECTS": "1"}


# -- outside: runtime, code and verifier images, launch plan ------------------------------------------------------------
def host_git(root: Path, *args: str, codes: tuple = (0,), data: bytes | None = None) -> bytes:
    """Host-side git with every transport refused (-c protocol.allow=never, no lazy fetch, no prompt, no user config)
    and replacement objects off (--no-replace-objects + GIT_NO_REPLACE_OBJECTS)."""
    try: done = subprocess.run(["/usr/bin/git", "--no-replace-objects", "-c", "protocol.allow=never", "-C", str(root),
                                *args], capture_output=True, env=HOST_GIT_ENV, input=data or b"")
    except OSError: raise Refused("cannot run git") from None
    if done.returncode not in codes: raise Refused(f"git {args[0]} refused the request")
    return done.stdout


def refuse_substitutes(root: Path) -> None:
    """A store that can show other content for an id (replacement refs, grafts) or does not use SHA-1 ids refuses."""
    if host_git(root, "for-each-ref", "--format=%(refname)", "refs/replace/"):
        raise Refused("the local store has replacement objects")
    common = Path(host_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip())
    if (common / "info" / "grafts").exists() or (common / "info" / "grafts").is_symlink():
        raise Refused("the local store has grafts")
    if host_git(root, "rev-parse", "--show-object-format").strip() != b"sha1":
        raise Refused("the local store does not use SHA-1 object ids")


def read_object(root: Path, oid: str, kind: str) -> bytes:
    """The body of object OID, accepted only if it is a KIND and its bytes hash to OID itself (ids are content hashes,
    so no store setting can hand back other bytes for this id undetected)."""
    out = host_git(root, "cat-file", "--batch", data=oid.encode() + b"\n")
    head, _, rest = out.partition(b"\n")
    f = head.decode(errors="replace").split(" ")
    if len(f) != 3 or f[0] != oid or f[1] != kind or not f[2].isdigit():
        raise Refused(f"object {oid[:12]} is not a {kind} in the local store")
    body = rest[:int(f[2])]
    if rest[len(body):] != b"\n" or hashlib.sha1(f"{kind} {len(body)}\0".encode() + body).hexdigest() != oid:
        raise Refused(f"object {oid[:12]} does not match its id")
    return body


def tree_entries(body: bytes) -> dict[str, tuple[str, str]]:
    """{name: (mode, id)} of a verified tree body; a malformed body refuses."""
    out, i = {}, 0
    try:
        while i < len(body):
            sp = body.index(b" ", i); nul = body.index(b"\0", sp)
            if nul + 21 > len(body): raise ValueError
            out[body[sp + 1:nul].decode()] = (body[i:sp].decode(), body[nul + 1:nul + 21].hex()); i = nul + 21
    except (ValueError, UnicodeDecodeError): raise Refused("unreadable tree object") from None
    return out


def resolve_rev(rev: str, root: Path = ROOT) -> str:
    """REV as the full id of a commit object already in the local store, before any export. Option-like, ranged or
    path-qualified input, a partial clone (objects could be fetched lazily) or anything not local refuses."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", rev) or ".." in rev or rev.endswith((".", "/", ".lock")):
        raise Refused("revision refused: not a plain local name or commit id")
    if host_git(root, "config", "--get-regexp", r"^(remote\..*\.promisor|extensions\.partialclone)$", codes=(0, 1)):
        raise Refused("revision refused: the local store is a partial clone")
    sha = host_git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}", codes=(0, 1))
    sha = sha.decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or host_git(root, "cat-file", "-t", sha).strip() != b"commit":
        raise Refused("revision refused: no such local commit")
    return sha


def manifest_paths() -> list[str]:
    """The pinned manifest: the only repository files the code image may hold (no globs, no denied path)."""
    paths = [ln.strip() for ln in (HERE.parent / MANIFEST).read_text().splitlines() if ln.strip()[:1] not in ("", "#")]
    for p in paths:
        if p != Path(p).as_posix() or p.startswith(("/", "-")) or ".." in Path(p).parts or "*" in p or \
                NEVER_EXPORTED.match(p):
            raise Refused(f"manifest entry refused: {p}")
    if len(set(paths)) != len(paths): raise Refused("manifest lists a path twice")
    return sorted(paths)


def export_image(rev: str, dest: Path, root: Path = ROOT) -> str:
    """Exactly the manifest's files at the resolved local commit, written into DEST from objects each verified against
    its own id along the chain commit -> tree -> ... -> blob (regular files only), made read-only; returns its digest."""
    paths, commit = manifest_paths(), resolve_rev(rev, root)
    refuse_substitutes(root)
    m = re.match(rb"tree ([0-9a-f]{40})\n", read_object(root, commit, "commit"))
    if not m: raise Refused("unreadable commit object")
    top, trees = m.group(1).decode(), {}
    def tree(oid: str) -> dict[str, tuple[str, str]]:
        if oid not in trees: trees[oid] = tree_entries(read_object(root, oid, "tree"))
        return trees[oid]
    for p in paths:
        oid, *dirs, leaf = top, *p.split("/")
        for part in dirs:
            mode, oid = tree(oid).get(part, ("", ""))
            if mode != "40000": raise Refused(f"manifest file is not at the commit: {p}")
        mode, oid = tree(oid).get(leaf, ("", ""))
        if mode not in ("100644", "100755"): raise Refused(f"manifest file is not a regular file at the commit: {p}")
        (dest / p).parent.mkdir(parents=True, exist_ok=True)
        (dest / p).write_bytes(read_object(root, oid, "blob")); os.chmod(dest / p, 0o755 if mode == "100755" else 0o644)
    return seal(dest)


def build_verifier(image: Path, dest: Path) -> str:
    """The verifier is this launcher's own files and fictitious baseline, never REV's; REV must carry identical copies."""
    for name in VERIFIER_FILES:
        shutil.copyfile(HERE.parent / name, dest / name)
        shipped = image / "scripts" / "hass" / name
        if not shipped.is_file() or shipped.read_bytes() != (dest / name).read_bytes():
            raise Refused("the selected revision carries another verifier than the pinned one")
    shutil.copytree(HERE.parent / BASELINE_DIR, dest / BASELINE_DIR)
    if not (image / "scripts/hass" / BASELINE_DIR).is_dir() or \
            image_digest(image / "scripts/hass" / BASELINE_DIR) != image_digest(dest / BASELINE_DIR):
        raise Refused("the selected revision carries another verifier than the pinned one (baseline)")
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
    digests = {GUEST_CODE: export_image(rev, images[GUEST_CODE]), "/usr": rt.build_runtime(images["/usr"])}
    digests[GUEST_VERIFIER] = build_verifier(images[GUEST_CODE], images[GUEST_VERIFIER])
    return images, digests


def unseal_remove(base: Path) -> None:
    for p in [base, *base.rglob("*")]:
        if p.is_dir() and not p.is_symlink(): os.chmod(p, 0o700)
    shutil.rmtree(base, ignore_errors=True)


def preflight(rev: str) -> dict:
    base = Path(tempfile.mkdtemp(prefix="hass-isolated-"))
    try:
        commit = resolve_rev(rev)
        images, digests = build_images(base, commit)
        session = secrets.token_hex(16)
        steps = plan(images, session, digests)
        check_plan(steps, images)
        v = launch(to_argv(steps))
        if v["verdict"] == "contained" and (v.get("session"), v.get("digests")) != (session, digests):
            raise Refused("guest reported another session or image")
        return {**v, "rev": rev, "commit": commit, "runtime": rt.RUNTIME_VERSION}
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


def git(cwd: Path, *args: str) -> str:
    try: return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                               env=GIT_ENV, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.CalledProcessError): raise Refused(f"git {args[0]} failed") from None


def baseline_files(src: Path) -> dict[str, bytes]:
    return {p.relative_to(src).as_posix(): p.read_bytes() for p in sorted(src.rglob("*")) if p.is_file()}


def build_start(state: Path, src: Path) -> tuple[Path, Path]:
    """A NEW local Git store (no template, so no hooks) holding only the fictitious baseline, plus the linked writer
    worktree on its own branch, as the private writer requires."""
    site, writer = state / "site", state / "writer"
    git(state, "init", "-q", "--template=", "-b", "main", str(site))
    for key, value in GIT_CONFIG.items(): git(site, "config", key, value)
    for rel, data in baseline_files(src).items():
        (site / rel).parent.mkdir(parents=True, exist_ok=True); (site / rel).write_bytes(data)
    git(site, "add", "-A"); git(site, "commit", "-q", "-m", "practice baseline")
    git(site, "worktree", "add", "-q", "-b", WRITER_BRANCH, str(writer))
    return site, writer


def bind_writer(gitdir: Path, writer: Path) -> None:
    """The writer's own git pointer, git's resolved git dir and common dir, and the store's registration of its checkout
    path must all name this store and this writer path; a same-named writer of another store (or a copy) refuses."""
    reg, link = gitdir / "worktrees" / writer.name, writer / ".git"
    try:
        ok = link.is_file() and not link.is_symlink() and link.read_text().strip() == f"gitdir: {reg}" and \
            Path(git(writer, "rev-parse", "--absolute-git-dir").strip()).resolve() == reg.resolve() and \
            Path(git(writer, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()).resolve() == \
            gitdir.resolve() and Path((reg / "gitdir").read_text().strip()).resolve() == link.resolve()
    except (OSError, Refused): ok = False
    if not ok: raise Refused("writer is not the new store's own worktree")  # its config IS the store's, checked next


def verify_start(site: Path, writer: Path, src: Path) -> None:
    """Fail closed unless the store holds exactly the baseline: one commit on main and the writer branch, the files'
    bytes, a clean tree (incl. untracked/ignored), only the allowed config, no remote, alternates or hook, and the writer
    is this store's own linked worktree at this path (real git dir, common dir and registered checkout path)."""
    gitdir = site / ".git"
    bind_writer(gitdir, writer)
    keys = git(site, "config", "--local", "--list", "--name-only").split()
    if set(keys) - GIT_KEYS or any(git(site, "config", "--local", k).strip() != v for k, v in GIT_CONFIG.items()):
        raise Refused("store config differs from the allowed set")
    if extra := set(os.listdir(gitdir)) - GITDIR_ENTRIES:  # hooks/, remotes/, branches/, info/, ...: never created here
        raise Refused(f"store has an unexpected git entry: {', '.join(sorted(extra))}")
    if git(site, "remote").strip(): raise Refused("store has a remote")
    if any((gitdir / "objects" / "info").iterdir()): raise Refused("store has alternates")
    if sorted(p.name for p in (gitdir / "worktrees").iterdir()) != [writer.name]: raise Refused("store has another worktree")
    wt = gitdir / "worktrees" / writer.name
    empty_refs = (wt / "refs").is_dir() and not (wt / "refs").is_symlink() and \
        not [p for p in (wt / "refs").rglob("*") if not p.is_dir() or p.is_symlink()]  # newer git: empty per-worktree refs
    if extra := set(os.listdir(wt)) - WORKTREE_ENTRIES - ({"refs"} if empty_refs else set()):
        raise Refused(f"writer worktree has an unexpected git entry: {', '.join(sorted(extra))}")
    refs = dict(line.split() for line in git(site, "for-each-ref", "--format=%(refname) %(objectname)").splitlines())
    if set(refs) != {"refs/heads/main", f"refs/heads/{WRITER_BRANCH}"} or len(set(refs.values())) != 1 or \
            git(site, "rev-list", "--all", "--count").strip() != "1":
        raise Refused("store history is not the single baseline commit")
    if git(writer, "symbolic-ref", "--short", "HEAD").strip() != WRITER_BRANCH: raise Refused("writer is on another branch")
    want = baseline_files(src)
    for tree in (site, writer):
        if git(tree, "status", "--porcelain", "--ignored", "--untracked-files=all").strip() or \
                set(git(tree, "ls-files", "-z").split("\0")) - {""} != set(want) or \
                any((tree / rel).read_bytes() != data for rel, data in want.items()):
            raise Refused("store files differ from the fictitious baseline")


def render_check(work: Path) -> str:
    """The image's own node + Playwright + chromium headless shell render a page this guest serves on its own loopback
    to PNG; the image's Pillow reads it (size, not blank) and its tesseract reads the page's words back. Proves the
    render stack the listing card needs runs with nothing but /usr; any failure refuses."""
    served: list[str] = []

    class Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            served.append(self.path); self.send_response(200); self.send_header("Content-Type", "text/html")
            self.end_headers(); self.wfile.write(PROBE_HTML.encode())

        def log_message(self, format, *args): pass  # noqa: A002 (the base class's name)

    work.mkdir(mode=0o700)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    out, env = work / "probe.png", {**RENDER_ENV, "HOME": str(work)}
    try: subprocess.run(["/usr/bin/node", f"/usr/{rt.RENDER}/node_modules/playwright/cli.js", "screenshot", "--browser",
                         "chromium", "--viewport-size", "800,200", f"http://127.0.0.1:{srv.server_address[1]}/", str(out)],
                        env=env, check=True, capture_output=True, timeout=90, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError): raise Refused("the render stack did not produce a page image") from None
    finally: srv.shutdown(); srv.server_close()
    if served[:1] != ["/"]: raise Refused("the page image was not loaded from the guest's own loopback")
    sys.path.insert(0, f"/usr/{rt.PIL_DIR}")  # the image's Pillow wheel (PIL + pillow.libs), nothing else is there
    import PIL
    from PIL import Image
    if PIL.__version__ != rt.PILLOW_VERSION: raise Refused("the image's Pillow is not the pinned version")
    with Image.open(out) as im: size, (lo, hi) = im.size, im.convert("L").getextrema()
    if size != (800, 200) or lo == hi: raise Refused("the page image is not the rendered page")
    try: words = subprocess.run(["/usr/bin/tesseract", str(out), "-", "--psm", "7"], env=env, check=True, text=True,
                                capture_output=True, timeout=60, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError): raise Refused("tesseract did not run") from None
    if words.split() != PROBE_WORDS.split(): raise Refused("the page image does not show the page's words")
    return "node + Playwright + headless Chromium rendered a guest-loopback page; Pillow and tesseract read it back"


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
        if (Path("/usr") / rt.VERSION_FILE).read_text().strip() != rt.RUNTIME_VERSION:
            raise Refused("runtime image version differs")
        checks["images"] = "runtime, code and verifier digests match"
        state = Path(GUEST_HOME) / "state"
        state.mkdir(mode=0o700)  # FileExistsError -> refused: state must be new for this session
        (state / "session").write_text(env[ENV_SESSION])
        checks["state"] = "fresh"
        src = Path(GUEST_VERIFIER) / BASELINE_DIR
        verify_start(*build_start(state, src), src)
        checks["start"] = "fictitious baseline in a new local Git store; no remote, alternates or hook"
        checks["render"] = render_check(Path("/tmp/render"))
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
