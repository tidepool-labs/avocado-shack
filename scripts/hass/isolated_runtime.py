#!/usr/bin/env python3
"""Curated, versioned runtime image for the isolated owner demo (mounted read-only as the guest's /usr).

    python3 -B scripts/hass/isolated_runtime.py build DEST    # prints {"runtime": VERSION, "digest": ...}
    python3 -B scripts/hass/isolated_runtime.py lock          # prints the manifest discovery finds (to review/commit)

The image is exactly the reviewed, committed manifest isolated_runtime_manifest.txt: one row per file (path under /usr,
sha256, size, owning package, host source). Discovery (the python3 interpreter, its standard library without tests,
GUI, site/dist packages, caches or links out of it such as Debian's sitecustomize.py -> /etc; git; the ELF loader and
the shared libraries /usr/bin/ldd lists for them, run in a fixed environment) only has to AGREE with the manifest: a
file it finds that is not pinned, a pinned file it does not find, or a different source refuses. Each copied file's
bytes are hashed as they are copied and must equal both the pinned sha256/size and its package's own record (dpkg
.md5sums). A listing counts only if ldd succeeded and every line was read; "statically linked" is accepted only for an
ELF file that itself records no interpreter and no needed library. Anything else refuses (exit 2). The image adds
share/hass-isolated/VERSION and is sealed read-only; image_digest() is the identity the guest re-checks.

Version 2 adds what the real listing card needs (the Previewer's Chromium screenshot and the picture checks):
tesseract with its English data and two font families (Debian package files, checked as above), its own fontconfig
file (share/hass-isolated/fonts.conf, written by the builder), and UNPACKAGED inputs no Debian package ships: the
Node.js binary behind ~/.local/bin/node, the pinned Playwright module and chromium headless shell from the same tool
directory hass/preview.py uses, and the Pillow wheel (PIL + pillow.libs) of the host's Hass venv, the version CI pins
(all under lib/hass-render/). Their only record is the committed manifest (package column `unpackaged:<input>`):
exact path set, sha256 and size. Any other unpackaged file still refuses. Their dependencies are found by reading
them as data (never by a loader); discovery opens a file only once its source is approved (packaged and md5
matching, or inside a named input and, when building, matching its pin) and searches only directories inside the
named inputs or the packaged library dirs.

SEALED BUILD: discovery and copying never run on the host over the inputs (they live in user-writable caches). The
host copies each input root ONCE into a fresh owner-only snapshot through a confined opener (every path component
opened from its parent's fd without following a link; the opened fd must be a plain file with no other hard link, on
the input's filesystem, before a byte is read), runs `build`/`lock` discovery inside a bubblewrap box that sees only
/usr, the dpkg file lists, ld.so.cache and that snapshot (no network, no capability, empty environment), and reads the
result back through the same opener: exactly the pinned files, each with its pinned sha256/size and package md5.
"""
from __future__ import annotations

import argparse, hashlib, json, os, re, shutil, stat, struct, subprocess, sys, tempfile  # noqa: E401
from pathlib import Path

RUNTIME_VERSION = "hass-isolated-runtime-2"
VERSION_FILE = "share/hass-isolated/VERSION"
PLAYWRIGHT_VERSION = "1.64.1"  # == hass/preview.py PLAYWRIGHT_VERSION (test-checked)
RENDER = "lib/hass-render"  # guest: /usr/lib/hass-render/{node_modules,browsers}
FONTCONFIG_FILE = "share/hass-isolated/fonts.conf"
FONTCONFIG_TEXT = ('<?xml version="1.0"?>\n<!DOCTYPE fontconfig SYSTEM "fonts.dtd">\n<fontconfig>'
                   '<dir>/usr/share/fonts/truetype</dir><cachedir>/tmp/fontconfig</cachedir></fontconfig>\n')
FONT_DIRS = ("share/fonts/truetype/liberation", "share/fonts/truetype/dejavu")
PIL_DIR = f"{RENDER}/python"  # guest sys.path entry holding only PIL + pillow.libs
PILLOW_VERSION = "12.0.0"  # == .github/workflows/check.yml PILLOW_VERSION and the host's Hass venv (test-checked)
PILLOW_VENV = Path(".local/share/hass/venv/lib/python3.12/site-packages")  # under home: docs/hass/PILLOW-HOST.md
TESSDATA = "share/tesseract-ocr/5/tessdata/eng.traineddata"
PINNED = Path(__file__).resolve().with_name("isolated_runtime_manifest.txt")  # reviewed; regenerate with `lock`
STDLIB_SKIP = {"test", "idlelib", "tkinter", "turtledemo", "ensurepip", "lib2to3", "site-packages", "dist-packages",
               "__pycache__"}
DYNLOAD_SKIP = re.compile(r"^(_test|_ctypes_test|_?xx|_curses|readline|_dbm|_gdbm|ossaudiodev)")
LDD, TOOL_ENV = "/usr/bin/ldd", {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}  # fixed tool, nothing from the caller
DPKG_INFO = Path("/var/lib/dpkg/info")  # the installed packages' own file lists + md5s
LOADER = "/lib64/ld-linux-x86-64.so.2"  # the x86-64 ELF loader (always loaded)
SYSTEM_LIB_DIRS = ("/lib/x86_64-linux-gnu", "/usr/lib/x86_64-linux-gnu", "/lib", "/usr/lib")  # packaged dirs only


class Refused(Exception):
    """An image cannot be built or verified (exit 2)."""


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


def package_manifest(info: Path = DPKG_INFO) -> dict[str, tuple[str, str]]:
    """{absolute path: (md5, package)} of every file an installed Debian package ships (its own .md5sums list)."""
    out = {}
    for f in sorted(info.glob("*.md5sums")):
        for line in f.read_text(errors="replace").splitlines():
            md5, _, rel = line.partition("  ")
            if re.fullmatch(r"[0-9a-f]{32}", md5) and rel: out["/" + rel] = (md5, f.name[:-len(".md5sums")])
    return out


def unpackaged_roots(home: Path | None = None) -> dict[Path, str]:
    """{host path: input name} of the only unpackaged inputs: the Node.js binary ~/.local/bin/node resolves to, the
    Playwright and playwright-core module trees and the one chromium headless shell tree of the pinned tool directory
    (the one hass/preview.py uses). A missing input, or not exactly one headless shell, refuses."""
    home = Path.home() if home is None else home
    tool = home / ".cache" / "avo-ci-playwright" / PLAYWRIGHT_VERSION
    shells = sorted((tool / "browsers").glob("chromium_headless_shell-*"))
    roots = {Path(os.path.realpath(home / ".local" / "bin" / "node")): "node",
             **{Path(os.path.realpath(tool / "node_modules" / m)): m for m in ("playwright", "playwright-core")},
             **{Path(os.path.realpath(s)): "chromium-headless-shell" for s in shells},
             **{Path(os.path.realpath(home / PILLOW_VENV / d)): "pillow" for d in ("PIL", "pillow.libs")}}
    if len(shells) != 1 or not all(p.exists() for p in roots): raise Refused("render input missing")
    return roots


def package_of(src: Path, packages: dict[str, tuple[str, str]], roots: dict[Path, str] | None = None) -> tuple[str, str]:
    """(md5, package) recorded for SRC (merged /usr: /usr/lib/x is also looked up as /lib/x); a file inside one of the
    unpackaged inputs is ("", "unpackaged:<input>") (its record is the pinned manifest only); anything else refuses."""
    name = str(src)
    want = packages.get(name) or packages.get(re.sub(r"^/usr/(lib|lib64|bin|sbin)/", r"/\1/", name))
    if not want and not src.is_symlink() and src.is_file():
        want = next((("", f"unpackaged:{n}") for r, n in (roots or {}).items() if src == r or src.is_relative_to(r)), None)
    if not want or src.is_symlink() or not src.is_file():
        raise Refused(f"runtime input is not a file of an installed package: {name}")
    return want


def check_provenance(files: dict[str, Path], packages: dict[str, tuple[str, str]],
                     roots: dict[Path, str] | None = None) -> None:
    """Every source must be a plain file an installed package ships, with that package's recorded bytes, or a file of
    an unpackaged input. Anything else (a loader override, a local copy, a changed file) refuses."""
    for src in files.values():
        md5 = package_of(src, packages, roots)[0]
        if md5 and hashlib.md5(src.read_bytes()).hexdigest() != md5:
            raise Refused(f"runtime input differs from its package: {src}")


def elf_links_nothing(path: Path) -> bool:
    """True when the 64-bit little-endian ELF file PATH records no program interpreter and no needed library (read from
    the file itself, not from a tool); a file that is not such an ELF refuses."""
    data = path.read_bytes()
    try:
        if data[:6] != b"\x7fELF\x02\x01": raise ValueError
        phoff, = struct.unpack_from("<Q", data, 32); phentsize, phnum = struct.unpack_from("<HH", data, 54)
        for i in range(phnum):
            p_type, _, p_offset, _, _, p_filesz = struct.unpack_from("<IIQQQQ", data, phoff + i * phentsize)
            if p_type == 3: return False  # PT_INTERP
            if p_type == 2:  # PT_DYNAMIC: DT_NEEDED (1) entries up to DT_NULL (0)
                for off in range(p_offset, p_offset + p_filesz - 15, 16):
                    tag, _ = struct.unpack_from("<qQ", data, off)
                    if tag == 0: break
                    if tag == 1: return False
        return True
    except (ValueError, struct.error): raise Refused(f"not a readable 64-bit ELF file: {path.name}") from None


def elf_dynamic(data: bytes, name: str) -> tuple[str | None, list[str], list[str], list[str]]:
    """(program interpreter, DT_NEEDED names, DT_RPATH dirs, DT_RUNPATH dirs) read from the bytes of a 64-bit
    little-endian ELF file. Pure parsing: nothing is loaded or run. A file that is not such an ELF refuses."""
    try:
        if data[:6] != b"\x7fELF\x02\x01": raise ValueError
        phoff, = struct.unpack_from("<Q", data, 32); phentsize, phnum = struct.unpack_from("<HH", data, 54)
        loads, dyn, interp = [], None, None
        for i in range(phnum):
            p_type, _, p_offset, p_vaddr, _, p_filesz = struct.unpack_from("<IIQQQQ", data, phoff + i * phentsize)
            if p_type == 1: loads.append((p_vaddr, p_offset, p_filesz))
            elif p_type == 2: dyn = (p_offset, p_filesz)
            elif p_type == 3: interp = data[p_offset:p_offset + p_filesz].split(b"\0")[0].decode()
        if dyn is None: return interp, [], [], []
        tags = []
        for off in range(dyn[0], dyn[0] + dyn[1] - 15, 16):
            tag, val = struct.unpack_from("<qQ", data, off)
            if tag == 0: break
            tags.append((tag, val))
        strtab = next(v for t, v in tags if t == 5) if any(t in (1, 15, 29) for t, _ in tags) else 0
        base = next(o + strtab - va for va, o, sz in loads if va <= strtab < va + sz) if strtab else 0

        def text(v: int) -> str: return data[base + v:data.index(b"\0", base + v)].decode()

        def dirs(tag: int) -> list[str]: return [d for t, v in tags if t == tag for d in text(v).split(":") if d]
        return interp, [text(v) for t, v in tags if t == 1], dirs(15), dirs(29)
    except (ValueError, StopIteration, struct.error, UnicodeDecodeError):
        raise Refused(f"not a readable 64-bit ELF file: {name}") from None


def checked_bytes(src: Path, packages: dict[str, tuple[str, str]], roots: dict[Path, str],
                  pins: dict[str, tuple[str, int]] | None = None) -> bytes:
    """The bytes of SRC, read only AFTER its source is approved: a plain file an installed package ships (its bytes
    must then match the package's md5) or a file of a named unpackaged input (with PINS, {source name: (sha256,
    size)} of the committed manifest, its bytes must also match that pin). Any other source refuses unread."""
    md5 = package_of(src, packages, roots)[0]  # scope first: refuses before a byte is read
    data = src.read_bytes()
    if md5 and hashlib.md5(data).hexdigest() != md5: raise Refused(f"runtime input differs from its package: {src}")
    name = source_name(src, roots)
    if not md5 and pins is not None and pins.get(name) != (hashlib.sha256(data).hexdigest(), len(data)):
        raise Refused(f"runtime input differs from the pinned manifest: {name}")
    return data


def elf_libraries(exe: Path, packages: dict[str, tuple[str, str]], roots: dict[Path, str],
                  pins: dict[str, tuple[str, int]] | None = None) -> list[str]:
    """The libraries EXE needs, found WITHOUT the host loader (for unpackaged inputs, whose bytes are not yet trusted):
    its DT_NEEDED names, looked up as the loader does (an object without DT_RUNPATH: its DT_RPATH and its loaders'
    DT_RPATH; then its DT_RUNPATH; then the packaged system library dirs; $ORIGIN = the object's directory; a name
    already found is not looked up again; the loader itself is always there), and the same again for every library
    found. Only approved sources are ever opened (checked_bytes), and only directories inside the named inputs or the
    packaged system library dirs are searched: any other (or relative) search directory, a library that resolves
    elsewhere, unresolved or path-like names, or another program interpreter, refuse."""
    def expand(ds: list[str], f: Path) -> list[str]:
        out = [os.path.normpath(d.replace("${ORIGIN}", str(f.parent)).replace("$ORIGIN", str(f.parent))) for d in ds]
        for d in out:  # checked as text, before anything in it is looked up
            if not (d in SYSTEM_LIB_DIRS or d.startswith("/") and any(Path(d).is_relative_to(r) for r in roots)):
                raise Refused(f"{f.name} searches outside the approved runtime inputs: {d}")
        return out
    by_name, todo = {Path(LOADER).name: LOADER}, [(Path(os.path.realpath(exe)), [])]
    done = {todo[0][0]}
    while todo:
        f, chain = todo.pop(0)
        interp, needed, rpath, runpath = elf_dynamic(checked_bytes(f, packages, roots, pins), f.name)
        if interp not in (None, LOADER): raise Refused(f"{exe.name} names another program interpreter")
        chain = chain + expand(rpath, f)  # DT_RPATH of this object and of the objects that loaded it
        where = ([] if runpath else chain) + expand(runpath, f) + list(SYSTEM_LIB_DIRS)
        for n in needed:
            if n not in by_name:
                hit = None if "/" in n else next((Path(d) / n for d in where if (Path(d) / n).exists()), None)
                if hit is None: raise Refused(f"unresolved library of {exe.name}: {n}")
                by_name[n] = os.path.normpath(hit)
            if (real := Path(os.path.realpath(by_name[n]))) not in done:
                done.add(real); todo.append((real, chain))
    return list(by_name.values())


def libraries(exe: Path, ldd: str = LDD) -> list[str]:
    """Absolute paths of EXE's shared libraries from the fixed ldd in a fixed environment (no LD_* or PATH from the
    caller). Counted only from a successful, fully read, non-empty listing, or the exact static result for a file that
    links nothing itself; anything else (failure, empty output, unresolved or unreadable line) refuses. Only ever
    called for a packaged file already checked against its package (unpackaged inputs use elf_libraries)."""
    try: done = subprocess.run([ldd, str(exe)], capture_output=True, text=True, env=TOOL_ENV, stdin=subprocess.DEVNULL)
    except OSError: raise Refused("cannot run ldd") from None
    if done.returncode or done.stderr: raise Refused(f"cannot list the libraries of {exe.name}")
    if done.stdout == "\tstatically linked\n":
        if elf_links_nothing(exe): return []
        raise Refused(f"ldd reports {exe.name} as static but it links libraries")
    if not done.stdout.strip(): raise Refused(f"empty library listing of {exe.name}")
    libs = []
    for line in done.stdout.splitlines():
        if "not found" in line: raise Refused(f"unresolved library of {exe.name}: {line.split()[0]}")
        if m := re.fullmatch(r"\s*\S+\s+=>\s+(/\S+)\s+\(0x[0-9a-f]+\)|\s*(/\S+)\s+\(0x[0-9a-f]+\)", line):
            libs.append(m.group(1) or m.group(2))
        elif not re.fullmatch(r"\s*linux-vdso\.so\.1\s+\(0x[0-9a-f]+\)", line):
            raise Refused(f"unreadable library listing of {exe.name}")
    if not libs: raise Refused(f"empty library listing of {exe.name}")
    return libs


def _tree(files: dict[str, Path], src: Path, dest: str) -> None:
    """Every plain file under SRC (no caches, no links) as DEST/<path inside SRC>."""
    for p in sorted(src.rglob("*")):
        if "__pycache__" not in p.parts and p.is_file() and not p.is_symlink():
            files[f"{dest}/{p.relative_to(src).as_posix()}"] = p


def runtime_files(ldd: str = LDD, manifest: dict[str, tuple[str, str]] | None = None,
                  roots: dict[Path, str] | None = None, pins: dict[str, tuple[str, int]] | None = None) -> dict[str, Path]:
    """Discovery: {path under /usr: host file} for the curated set described above, each checked against its package.
    PINS ({source name: (sha256, size)}, the committed manifest; given by build) is checked on every unpackaged file
    before discovery parses it."""
    roots = unpackaged_roots() if roots is None else roots
    py, git = Path(os.path.realpath("/usr/bin/python3")), Path(os.path.realpath("/usr/bin/git"))
    std, files = Path("/usr/lib") / py.name, {"bin/python3": py, "bin/git": git}
    for p in sorted(std.rglob("*")):
        rel = p.relative_to(std)
        if STDLIB_SKIP & set(rel.parts) or rel.parts[0].startswith("config-") or not p.is_file(): continue
        if p.is_symlink() and not p.resolve().is_relative_to(std): continue
        if rel.parts[0] == "lib-dynload" and DYNLOAD_SKIP.match(p.name): continue
        files[f"lib/{py.name}/{rel.as_posix()}"] = Path(os.path.realpath(p))
    files |= {"bin/tesseract": Path("/usr/bin/tesseract"), TESSDATA: Path("/usr") / TESSDATA}
    for d in FONT_DIRS: _tree(files, Path("/usr") / d, d)
    for root, name in roots.items():
        if name == "node": files["bin/node"] = root
        elif name == "chromium-headless-shell": _tree(files, root, f"{RENDER}/browsers/{root.name}")
        elif name == "pillow": _tree(files, root, f"{PIL_DIR}/{root.name}")
        else: _tree(files, root, f"{RENDER}/node_modules/{name}")
    copied = set(files.values())
    # The wheel's own libraries (pillow.libs) are listed through the PIL extensions that load them (their RPATH); alone
    # they do not resolve each other, so they are not listed one by one.
    exes = [py, git] + [f for k, f in files.items() if "/pillow.libs/" not in k and (
        k.endswith(".so") or k.startswith("bin/") and f not in (py, git)
        or k.startswith(RENDER) and (re.search(r"\.so(\.\d+)*$", k) or k.endswith("/chrome-headless-shell")))]
    packages = package_manifest() if manifest is None else manifest
    for exe in exes:
        md5 = package_of(exe, packages, roots)[0]
        if not md5: libs = elf_libraries(exe, packages, roots, pins)  # unpackaged: read as data, never loaded
        elif hashlib.md5(exe.read_bytes()).hexdigest() != md5:  # a packaged file: checked BEFORE ldd sees it
            raise Refused(f"runtime input differs from its package: {exe}")
        else: libs = libraries(exe, ldd)
        for lib in libs:
            real = Path(os.path.realpath(lib))
            if real in copied: continue  # a library next to it in a copied tree (e.g. the headless shell's own)
            if any(real.is_relative_to(r) for r in roots): raise Refused(f"{exe.name} needs an unpinned render file")
            files[re.sub(r"^/(usr/)?", "", lib)] = real
    check_provenance(files, packages, roots)
    return files


def source_name(src: Path, roots: dict[Path, str]) -> str:
    """How the manifest names a source: its absolute path, or `<input>:<path from the input's parent dir>` for a file
    of an unpackaged input (so the committed file names no host home directory)."""
    root = next((r for r in roots if src == r or src.is_relative_to(r)), None)
    return str(src) if root is None else f"{roots[root]}:{src.relative_to(root.parent).as_posix()}"


def lock_text(files: dict[str, Path], packages: dict[str, tuple[str, str]], roots: dict[Path, str] | None = None) -> str:
    """The manifest for FILES: `path sha256 size package source`, one row per file in path order."""
    rows = [(f"# {RUNTIME_VERSION}: the ONLY files of the isolated demo's /usr (generated by `isolated_runtime.py lock`,"
             " reviewed and committed; build refuses any difference).")]
    roots = unpackaged_roots() if roots is None else roots
    for rel, src in sorted(files.items()):
        data, pkg = src.read_bytes(), package_of(src, packages, roots)[1]
        rows.append(f"{rel} {hashlib.sha256(data).hexdigest()} {len(data)} {pkg} {source_name(src, roots)}")
    return "\n".join(rows) + "\n"


def pinned_manifest(path: Path = PINNED) -> dict[str, tuple[str, int, str, str]]:
    """{path under /usr: (sha256, size, package, source)} from the committed manifest; any malformed row refuses."""
    rows = {}
    for line in path.read_text().splitlines():
        if not line or line.startswith("#"): continue
        f = line.split(" ")
        if len(f) != 5 or not re.fullmatch(r"[0-9a-f]{64}", f[1]) or not f[2].isdigit() or f[0] in rows \
                or not (f[4].startswith("/") or re.fullmatch(r"[a-z-]+:[^/]\S*", f[4])
                        and ".." not in f[4].partition(":")[2].split("/")) \
                or f[0] != Path(f[0]).as_posix() or f[0].startswith("/") or ".." in Path(f[0]).parts:
            raise Refused("pinned runtime manifest is malformed")
        rows[f[0]] = (f[1], int(f[2]), f[3], f[4])
    if not rows: raise Refused("pinned runtime manifest is empty")
    return rows


# ---- Sealed build: the host never runs discovery over the (user-writable) unpackaged inputs. It copies them ONCE into
# a fresh owner-only snapshot through a confined opener, runs discovery + copying inside a sealed bubblewrap box that
# sees only the root-owned packaged files and that snapshot, and reads the result back through the same opener.
BOX_IN, BOX_OUT, BWRAP = "/in", "/out", "/usr/bin/bwrap"
BOX_BINDS = ("/usr", "/var/lib/dpkg/info", "/etc/ld.so.cache")  # read-only: root-owned packaged files only
BOX_FLAGS = ("--unshare-all", "--die-with-parent", "--new-session", "--clearenv", "--cap-drop", "ALL")
INPUTS = ("node", "playwright", "playwright-core", "chromium-headless-shell", "pillow")
_RACE_HOOK = None  # tests only: called (dir_fd, name) between an entry's stat and its open


def _entry(dir_fd: int, name: str, dev: int | None, strict: bool) -> tuple[int, os.stat_result] | None:
    """An fd on DIR_FD/NAME opened WITHOUT following a link and checked on the opened fd before any byte is read: the
    same kind (plain file or directory) as stated, a file with no other hard link, the input's filesystem (DEV), owned
    by us or root. A link or __pycache__ is skipped (never copied, as before) unless STRICT; anything else refuses."""
    pre = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if not strict and (stat.S_ISLNK(pre.st_mode) or name == "__pycache__"): return None
    if not (stat.S_ISREG(pre.st_mode) or stat.S_ISDIR(pre.st_mode)):
        raise Refused(f"runtime input is not a plain file or directory: {name}")
    if _RACE_HOOK: _RACE_HOOK(dir_fd, name)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK | (os.O_DIRECTORY if stat.S_ISDIR(pre.st_mode) else 0)
    try: fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError: raise Refused(f"runtime input changed while it was collected: {name}") from None
    st = os.fstat(fd)
    if stat.S_IFMT(st.st_mode) != stat.S_IFMT(pre.st_mode) or (dev is not None and st.st_dev != dev) \
            or st.st_uid not in (0, os.getuid()) or stat.S_ISREG(st.st_mode) and st.st_nlink != 1:
        os.close(fd); raise Refused(f"runtime input changed or is linked elsewhere: {name}")
    return fd, st


def confined(path: Path) -> tuple[int, os.stat_result]:
    """(fd, stat) of absolute PATH: every component opened from its parent's fd, never through a link (_entry)."""
    if not path.is_absolute(): raise Refused(f"not an absolute path: {path}")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in path.parts[1:-1]:
            nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd); fd = nfd
        got = _entry(fd, path.name, None, True)
    except OSError: raise Refused(f"runtime input changed while it was collected: {path.name}") from None
    finally: os.close(fd)
    assert got is not None  # strict: never skipped
    return got


def walk(fd: int, st: os.stat_result, rel: str, dev: int, strict: bool, visit) -> None:
    """VISIT(rel, fd, st) for every plain file under the opened entry FD (closed after), in name order; each child is
    opened from its parent's fd with _entry."""
    try:
        if stat.S_ISREG(st.st_mode): return visit(rel, fd, st)
        for name in sorted(os.listdir(fd)):
            if got := _entry(fd, name, dev, strict): walk(*got, f"{rel}/{name}" if rel else name, dev, strict, visit)
    finally: os.close(fd)


def _read(fd: int, out=None) -> tuple[str, str, int]:
    """(sha256, md5, size) of the bytes read from FD, written to OUT as read (the bytes kept are the bytes hashed)."""
    sha, md5, n = hashlib.sha256(), hashlib.md5(), 0
    while chunk := os.read(fd, 1 << 20):
        sha.update(chunk); md5.update(chunk); n += len(chunk)
        if out is not None: out.write(chunk)
    return sha.hexdigest(), md5.hexdigest(), n


def snapshot(roots: dict[Path, str], snap: Path) -> list[list[str]]:
    """Copy each unpackaged input root ONCE into SNAP/<i>/<root name> (i = its parent dir, so inputs that sit side by
    side, like PIL and pillow.libs, stay side by side), only through confined opens of its own filesystem; return the
    box's roots [[<i>/<root name>, input], ...]. Nothing is parsed or run on the host."""
    box, parents = [], sorted({r.parent for r in roots})
    for root, name in sorted(roots.items()):
        i = parents.index(root.parent)
        def put(rel: str, fd: int, st: os.stat_result, base: Path = snap / str(i)) -> None:
            (base / rel).parent.mkdir(parents=True, exist_ok=True)
            with open(base / rel, "xb") as out: _read(fd, out)
            os.chmod(base / rel, 0o500 if st.st_mode & 0o111 else 0o400)
        fd, st = confined(root)
        walk(fd, st, root.name, st.st_dev, False, put)
        box.append([f"{i}/{root.name}", name])
    return box


def box_argv(snap: Path, out: Path | None, cmd: str) -> list[str]:
    """The sealed box: no network or other namespace shared, no capability, empty environment; only BOX_BINDS and the
    snapshot read-only (and OUT writable); runs this tool's snapshot copy."""
    argv = [BWRAP, *BOX_FLAGS]
    for p in BOX_BINDS: argv += ["--ro-bind", p, p]
    argv += ["--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
             "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--ro-bind", str(snap), BOX_IN]
    if out is not None: argv += ["--bind", str(out), BOX_OUT]
    return argv + ["--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LC_ALL", "C", "--chdir", "/", "--",
                   "/usr/bin/python3", "-I", "-S", "-B", f"{BOX_IN}/tool/{Path(__file__).name}", cmd]


def run_box(snap: Path, out: Path | None, cmd: str) -> str:
    try:
        r = subprocess.run(box_argv(snap, out, cmd), capture_output=True, text=True, env={}, stdin=subprocess.DEVNULL,
                           timeout=900)
    except (OSError, subprocess.TimeoutExpired): raise Refused("cannot run the sealed build box") from None
    if r.returncode:
        try: why = json.loads(r.stdout.strip().splitlines()[-1])["refused"]
        except (IndexError, ValueError, KeyError, TypeError): why = "the sealed build box failed"
        raise Refused(str(why))
    return r.stdout


def _prepare(pinned: Path, where: Path) -> tuple[Path, Path, dict[str, tuple[str, int, str, str]]]:
    """A fresh owner-only work dir under WHERE holding the snapshot (/in): this tool, the pinned manifest text it
    parsed, the box's roots and the inputs."""
    work = Path(tempfile.mkdtemp(prefix=".hass-runtime-build-", dir=where))
    try:
        snap = work / "in"; (snap / "tool").mkdir(parents=True)
        (snap / "tool" / PINNED.name).write_text(pinned.read_text())
        (snap / "tool" / Path(__file__).name).write_bytes(Path(__file__).read_bytes())
        (snap / "roots.json").write_text(json.dumps(snapshot(unpackaged_roots(), snap)))
        return work, snap, pinned_manifest(snap / "tool" / PINNED.name)
    except BaseException: shutil.rmtree(work); raise


def verify_image(dest: Path, pins: dict[str, tuple[str, int, str, str]], packages: dict[str, tuple[str, str]]) -> None:
    """Read DEST back only through confined opens: exactly the pinned files, each with its pinned sha256 + size and, if
    packaged, its package's md5; a link, cache dir, special or hard-linked file refuses."""
    got: dict[str, tuple[str, str, int]] = {}
    fd, st = confined(dest)
    walk(fd, st, "", st.st_dev, True, lambda rel, f, _st: got.__setitem__(rel, _read(f)))
    if diff := sorted(set(got) ^ set(pins)): raise Refused(f"built runtime differs from the pinned manifest: {diff[0]}")
    for rel, (sha, size, pkg, src) in pins.items():
        h, md5, n = got[rel]
        want = None if pkg.startswith("unpackaged:") else \
            packages.get(src) or packages.get(re.sub(r"^/usr/(lib|lib64|bin|sbin)/", r"/\1/", src))
        if (h, n) != (sha, size) or not pkg.startswith("unpackaged:") and want != (md5, pkg):
            raise Refused(f"built runtime differs from the pinned manifest: {rel}")


def build_runtime(dest: Path, pinned: Path = PINNED) -> str:
    """Build exactly the pinned manifest into the empty directory DEST (sealed build), seal it, return its digest."""
    dest = Path(os.path.realpath(dest))  # resolved once; verify_image then refuses any link swapped in later
    if any(dest.iterdir()): raise Refused("runtime destination is not empty")
    work, snap, pins = _prepare(pinned, dest.parent)
    try:
        run_box(snap, dest, "box-build")
        verify_image(dest, pins, package_manifest())
    finally: shutil.rmtree(work)
    (dest / VERSION_FILE).parent.mkdir(parents=True)
    (dest / VERSION_FILE).write_text(RUNTIME_VERSION + "\n")
    (dest / FONTCONFIG_FILE).write_text(FONTCONFIG_TEXT)
    return seal(dest)


def lock_sealed(pinned: Path = PINNED) -> str:
    """The manifest discovery finds, computed inside the sealed box over the snapshot (to review and commit)."""
    work, snap, _ = _prepare(pinned, Path(tempfile.gettempdir()))
    try: return run_box(snap, None, "box-lock")
    finally: shutil.rmtree(work)


def box_roots() -> dict[Path, str]:
    """Inside the box: the snapshot's roots; anything but the expected shape refuses."""
    rows = json.loads((Path(BOX_IN) / "roots.json").read_text())
    if not isinstance(rows, list) or not all(isinstance(r, list) and len(r) == 2 and isinstance(r[0], str)
                                             and re.fullmatch(r"\d+/[^/]+", r[0]) and r[1] in INPUTS for r in rows):
        raise Refused("sealed build roots are malformed")
    return {Path(BOX_IN) / k: v for k, v in rows}


def box_build(out: Path = Path(BOX_OUT)) -> None:
    """Inside the box: discovery must agree with the pinned manifest; copy its bytes (checked as read) to OUT."""
    pins, packages, roots = pinned_manifest(), package_manifest(), box_roots()
    found = runtime_files(LDD, packages, roots, {src: (sha, size) for sha, size, _, src in pins.values()})
    if diff := sorted(set(found) ^ set(pins)) or sorted(r for r in pins if source_name(found[r], roots) != pins[r][3]):
        raise Refused(f"runtime inputs differ from the pinned manifest: {diff[0]}")
    for rel, (sha, size, pkg, _) in pins.items():
        src = found[rel]
        data = src.read_bytes()
        md5, owner = package_of(src, packages, roots)
        if hashlib.sha256(data).hexdigest() != sha or len(data) != size or owner != pkg:
            raise Refused(f"runtime input differs from the pinned manifest: {rel}")
        if md5 and hashlib.md5(data).hexdigest() != md5: raise Refused(f"runtime input differs from its package: {src}")
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        (out / rel).write_bytes(data); os.chmod(out / rel, 0o755 if os.stat(src).st_mode & 0o111 else 0o644)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("build", help="build the runtime image into an empty directory").add_argument("dest", type=Path)
    sub.add_parser("lock", help="print the manifest discovery finds on this host (computed in the sealed box)")
    sub.add_parser("box-build"); sub.add_parser("box-lock")  # internal: only inside the sealed box
    a = ap.parse_args(argv)
    try:
        if a.cmd.startswith("box-") and Path(__file__).parent != Path(BOX_IN) / "tool":
            raise Refused("box commands run only inside the sealed build box")
        if a.cmd == "box-lock":
            packages, roots = package_manifest(), box_roots()
            sys.stdout.write(lock_text(runtime_files(manifest=packages, roots=roots), packages, roots))
            return 0
        if a.cmd == "lock":
            sys.stdout.write(lock_sealed())
            return 0
        if a.cmd == "box-build": box_build(); out = {"built": len(pinned_manifest())}
        else: out = {"runtime": RUNTIME_VERSION, "digest": build_runtime(a.dest)}
    except (Refused, OSError) as e: out = {"refused": str(e) if isinstance(e, Refused) else type(e).__name__}
    print(json.dumps(out, sort_keys=True))
    return 0 if "refused" not in out else 2


if __name__ == "__main__":
    sys.exit(main())
