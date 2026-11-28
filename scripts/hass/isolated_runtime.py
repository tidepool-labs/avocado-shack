#!/usr/bin/env python3
"""Curated, versioned runtime image for the isolated owner demo (mounted read-only as the guest's /usr).

    python3 -B scripts/hass/isolated_runtime.py build DEST    # prints {"runtime": VERSION, "digest": ...}

Copies only: the python3 interpreter, its standard library (no tests, GUI, site/dist packages, caches, or links out of
it such as Debian's sitecustomize.py -> /etc), git, and the ELF loader plus exactly the shared libraries `ldd` lists for
them, as plain files; adds share/hass-isolated/VERSION; makes every entry read-only. image_digest() is the identity the
guest re-checks. Nothing else from the host /usr is present. Libraries come from /usr/bin/ldd run in a fixed environment
(a caller's LD_LIBRARY_PATH/LD_PRELOAD/PATH never applies); every copied file must be one an installed package ships,
with the bytes that package recorded (dpkg .md5sums). Anything unresolved, unlisted or changed refuses (exit 2).
"""
from __future__ import annotations

import argparse, hashlib, json, os, re, shutil, stat, subprocess, sys  # noqa: E401
from pathlib import Path

RUNTIME_VERSION = "hass-isolated-runtime-1"
VERSION_FILE = "share/hass-isolated/VERSION"
STDLIB_SKIP = {"test", "idlelib", "tkinter", "turtledemo", "ensurepip", "lib2to3", "site-packages", "dist-packages",
               "__pycache__"}
DYNLOAD_SKIP = re.compile(r"^(_test|_ctypes_test|_?xx|_curses|readline|_dbm|_gdbm|ossaudiodev)")
LDD, TOOL_ENV = "/usr/bin/ldd", {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}  # fixed tool, nothing from the caller
DPKG_INFO = Path("/var/lib/dpkg/info")  # trusted runtime manifest: the installed packages' own file lists + md5s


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


def package_manifest(info: Path = DPKG_INFO) -> dict[str, str]:
    """{absolute path: md5} of every file an installed Debian package ships (the packages' own .md5sums lists)."""
    out = {}
    for f in sorted(info.glob("*.md5sums")):
        for line in f.read_text(errors="replace").splitlines():
            md5, _, rel = line.partition("  ")
            if re.fullmatch(r"[0-9a-f]{32}", md5) and rel: out["/" + rel] = md5
    return out


def check_provenance(files: dict[str, Path], manifest: dict[str, str]) -> None:
    """Every source must be a plain file an installed package ships, with that package's recorded bytes (merged /usr:
    /usr/lib/x is also looked up as /lib/x). Anything else (a loader override, a local copy, a changed file) refuses."""
    for rel, src in files.items():
        name = str(src)
        want = manifest.get(name) or manifest.get(re.sub(r"^/usr/(lib|lib64|bin|sbin)/", r"/\1/", name))
        if not want or src.is_symlink() or not src.is_file():
            raise Refused(f"runtime input is not a file of an installed package: {name}")
        if hashlib.md5(src.read_bytes()).hexdigest() != want:
            raise Refused(f"runtime input differs from its package: {name}")


def libraries(exe: Path, ldd: str = LDD) -> list[str]:
    """Absolute paths of EXE's shared libraries from the fixed ldd in a fixed environment (no LD_* or PATH from the
    caller). An unresolved library, an unreadable line or a failed listing refuses."""
    try: done = subprocess.run([ldd, str(exe)], capture_output=True, text=True, env=TOOL_ENV, stdin=subprocess.DEVNULL)
    except OSError: raise Refused("cannot run ldd") from None
    if "statically linked" in done.stdout + done.stderr: return []
    if done.returncode: raise Refused(f"cannot list the libraries of {exe.name}")
    libs = []
    for line in done.stdout.splitlines():
        if "not found" in line: raise Refused(f"unresolved library of {exe.name}: {line.split()[0]}")
        if m := re.fullmatch(r"\s*\S+\s+=>\s+(/\S+)\s+\(0x[0-9a-f]+\)|\s*(/\S+)\s+\(0x[0-9a-f]+\)", line):
            libs.append(m.group(1) or m.group(2))
        elif not re.fullmatch(r"\s*linux-vdso\.so\.1\s+\(0x[0-9a-f]+\)", line):
            raise Refused(f"unreadable library listing of {exe.name}")
    return libs


def runtime_files(ldd: str = LDD, manifest: dict[str, str] | None = None) -> dict[str, Path]:
    """{path under /usr: host file} for the curated set described above, each checked against its package."""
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


def build_runtime(dest: Path) -> str:
    """Copy the curated set into the empty directory DEST, seal it and return its digest."""
    if any(dest.iterdir()): raise Refused("runtime destination is not empty")
    for rel, src in runtime_files().items():
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest / rel); os.chmod(dest / rel, 0o555 if os.stat(src).st_mode & 0o111 else 0o444)
    (dest / VERSION_FILE).parent.mkdir(parents=True)
    (dest / VERSION_FILE).write_text(RUNTIME_VERSION + "\n")
    return seal(dest)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("build", help="build the runtime image into an empty directory").add_argument("dest", type=Path)
    a = ap.parse_args(argv)
    try: out = {"runtime": RUNTIME_VERSION, "digest": build_runtime(a.dest)}
    except (Refused, OSError) as e: out = {"refused": str(e) if isinstance(e, Refused) else type(e).__name__}
    print(json.dumps(out, sort_keys=True))
    return 0 if "digest" in out else 2


if __name__ == "__main__":
    sys.exit(main())
