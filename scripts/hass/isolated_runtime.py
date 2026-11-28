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
"""
from __future__ import annotations

import argparse, hashlib, json, os, re, stat, struct, subprocess, sys  # noqa: E401
from pathlib import Path

RUNTIME_VERSION = "hass-isolated-runtime-1"
VERSION_FILE = "share/hass-isolated/VERSION"
PINNED = Path(__file__).resolve().with_name("isolated_runtime_manifest.txt")  # reviewed; regenerate with `lock`
STDLIB_SKIP = {"test", "idlelib", "tkinter", "turtledemo", "ensurepip", "lib2to3", "site-packages", "dist-packages",
               "__pycache__"}
DYNLOAD_SKIP = re.compile(r"^(_test|_ctypes_test|_?xx|_curses|readline|_dbm|_gdbm|ossaudiodev)")
LDD, TOOL_ENV = "/usr/bin/ldd", {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}  # fixed tool, nothing from the caller
DPKG_INFO = Path("/var/lib/dpkg/info")  # the installed packages' own file lists + md5s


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


def package_of(src: Path, packages: dict[str, tuple[str, str]]) -> tuple[str, str]:
    """(md5, package) recorded for SRC (merged /usr: /usr/lib/x is also looked up as /lib/x); unpackaged refuses."""
    name = str(src)
    want = packages.get(name) or packages.get(re.sub(r"^/usr/(lib|lib64|bin|sbin)/", r"/\1/", name))
    if not want or src.is_symlink() or not src.is_file():
        raise Refused(f"runtime input is not a file of an installed package: {name}")
    return want


def check_provenance(files: dict[str, Path], packages: dict[str, tuple[str, str]]) -> None:
    """Every source must be a plain file an installed package ships, with that package's recorded bytes. Anything else
    (a loader override, a local copy, a changed file) refuses."""
    for src in files.values():
        if hashlib.md5(src.read_bytes()).hexdigest() != package_of(src, packages)[0]:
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


def libraries(exe: Path, ldd: str = LDD) -> list[str]:
    """Absolute paths of EXE's shared libraries from the fixed ldd in a fixed environment (no LD_* or PATH from the
    caller). Counted only from a successful, fully read, non-empty listing, or the exact static result for a file that
    links nothing itself; anything else (failure, empty output, unresolved or unreadable line) refuses."""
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


def runtime_files(ldd: str = LDD, manifest: dict[str, tuple[str, str]] | None = None) -> dict[str, Path]:
    """Discovery: {path under /usr: host file} for the curated set described above, each checked against its package."""
    py, git = Path(os.path.realpath("/usr/bin/python3")), Path(os.path.realpath("/usr/bin/git"))
    std, files = Path("/usr/lib") / py.name, {"bin/python3": py, "bin/git": git}
    for p in sorted(std.rglob("*")):
        rel = p.relative_to(std)
        if STDLIB_SKIP & set(rel.parts) or rel.parts[0].startswith("config-") or not p.is_file(): continue
        if p.is_symlink() and not p.resolve().is_relative_to(std): continue
        if rel.parts[0] == "lib-dynload" and DYNLOAD_SKIP.match(p.name): continue
        files[f"lib/{py.name}/{rel.as_posix()}"] = Path(os.path.realpath(p))
    for exe in [py, git] + [f for k, f in files.items() if k.endswith(".so")]:
        for lib in libraries(exe, ldd):
            files[re.sub(r"^/(usr/)?", "", lib)] = Path(os.path.realpath(lib))
    check_provenance(files, package_manifest() if manifest is None else manifest)
    return files


def lock_text(files: dict[str, Path], packages: dict[str, tuple[str, str]]) -> str:
    """The manifest for FILES: `path sha256 size package source`, one row per file in path order."""
    rows = [(f"# {RUNTIME_VERSION}: the ONLY files of the isolated demo's /usr (generated by `isolated_runtime.py lock`,"
             " reviewed and committed; build refuses any difference).")]
    for rel, src in sorted(files.items()):
        data = src.read_bytes()
        rows.append(f"{rel} {hashlib.sha256(data).hexdigest()} {len(data)} {package_of(src, packages)[1]} {src}")
    return "\n".join(rows) + "\n"


def pinned_manifest(path: Path = PINNED) -> dict[str, tuple[str, int, str, Path]]:
    """{path under /usr: (sha256, size, package, source)} from the committed manifest; any malformed row refuses."""
    rows = {}
    for line in path.read_text().splitlines():
        if not line or line.startswith("#"): continue
        f = line.split(" ")
        if len(f) != 5 or not re.fullmatch(r"[0-9a-f]{64}", f[1]) or not f[2].isdigit() or not f[4].startswith("/") \
                or f[0] != Path(f[0]).as_posix() or f[0].startswith("/") or ".." in Path(f[0]).parts or f[0] in rows:
            raise Refused("pinned runtime manifest is malformed")
        rows[f[0]] = (f[1], int(f[2]), f[3], Path(f[4]))
    if not rows: raise Refused("pinned runtime manifest is empty")
    return rows


def build_runtime(dest: Path, ldd: str = LDD, pinned: Path = PINNED) -> str:
    """Copy exactly the pinned manifest into the empty directory DEST, seal it and return its digest."""
    if any(dest.iterdir()): raise Refused("runtime destination is not empty")
    pins, packages = pinned_manifest(pinned), package_manifest()
    found = runtime_files(ldd, packages)
    if diff := sorted(set(found) ^ set(pins)) or sorted(r for r in pins if found[r] != pins[r][3]):
        raise Refused(f"runtime inputs differ from the pinned manifest: {diff[0]}")
    for rel, (sha, size, pkg, src) in pins.items():
        data = src.read_bytes()  # the bytes copied are the bytes checked
        md5, owner = package_of(src, packages)
        if hashlib.sha256(data).hexdigest() != sha or len(data) != size or owner != pkg:
            raise Refused(f"runtime input differs from the pinned manifest: {rel}")
        if hashlib.md5(data).hexdigest() != md5: raise Refused(f"runtime input differs from its package: {src}")
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        (dest / rel).write_bytes(data); os.chmod(dest / rel, 0o555 if os.stat(src).st_mode & 0o111 else 0o444)
    (dest / VERSION_FILE).parent.mkdir(parents=True)
    (dest / VERSION_FILE).write_text(RUNTIME_VERSION + "\n")
    return seal(dest)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("build", help="build the runtime image into an empty directory").add_argument("dest", type=Path)
    sub.add_parser("lock", help="print the manifest discovery finds on this host")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "lock":
            packages = package_manifest()
            sys.stdout.write(lock_text(runtime_files(manifest=packages), packages))
            return 0
        out = {"runtime": RUNTIME_VERSION, "digest": build_runtime(a.dest)}
    except (Refused, OSError) as e: out = {"refused": str(e) if isinstance(e, Refused) else type(e).__name__}
    print(json.dumps(out, sort_keys=True))
    return 0 if "digest" in out else 2


if __name__ == "__main__":
    sys.exit(main())
