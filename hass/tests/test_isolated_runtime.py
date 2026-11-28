"""Isolated owner demo runtime image: scripts/hass/isolated_runtime.py.

The image is exactly the committed manifest (isolated_runtime_manifest.txt): discovery must agree with it, each copied
file's bytes must equal its pinned hash and its package's record, and a library listing counts only if it is complete
(failed, empty, unresolved or unreadable listings refuse; "statically linked" only for an ELF that links nothing). The
image is sealed, its digest stable, and (where bubblewrap and user namespaces are available; skipped with a reason
otherwise) a guest given ONLY this image as /usr runs python3's stdlib and git with nothing else from the host. Tests
that build the real image skip, with a reason, on a host whose interpreter is not the pinned one (e.g. hosted CI).
Run: python3 -B -m unittest hass.tests.test_isolated_runtime -v
"""
import functools
import hashlib
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hass.content_model import REPO_ROOT

SCRIPT = REPO_ROOT / "scripts" / "hass" / "isolated_runtime.py"
spec = importlib.util.spec_from_file_location("isolated_runtime", SCRIPT)
assert spec is not None and spec.loader is not None
rt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rt)
PY = Path(os.path.realpath("/usr/bin/python3"))
GIT = Path(os.path.realpath("/usr/bin/git"))
DYNLOAD = Path("/usr/lib") / PY.name / "lib-dynload"


def _bwrap_usable():
    if not shutil.which("bwrap"): return "bubblewrap is not installed"
    r = subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
                        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "/usr/bin/true"],
                       capture_output=True)
    return None if r.returncode == 0 else "user namespaces are not available to bubblewrap here"


def _pinned_host():
    pin = rt.pinned_manifest().get("bin/python3")
    if not pin or hashlib.sha256(PY.read_bytes()).hexdigest() != pin[0]:
        return "the pinned runtime manifest was made on another host (its interpreter differs)"
    return None


def unseal_remove(base):
    for p in [base, *base.rglob("*")]:
        if p.is_dir() and not p.is_symlink(): os.chmod(p, 0o700)
    shutil.rmtree(base)


def fake_ldd(d, listing, code=0, err=""):
    fake = Path(d) / "ldd"
    fake.write_text(f"#!/bin/sh\nprintf '{listing}'\nprintf '{err}' >&2\nexit {code}\n"); fake.chmod(0o755)
    return str(fake)


def logging_ldd(d):
    """A stand-in ldd that records every file it is asked about and lists only libc."""
    fake, log = Path(d) / "ldd", Path(d) / "ldd.log"
    fake.write_text(f"#!/bin/sh\necho \"$1\" >> '{log}'\nprintf '\\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x1)\\n'\n")
    fake.chmod(0o755); log.write_text("")
    return str(fake), log


@functools.lru_cache(maxsize=1)
def packages():
    return rt.package_manifest()


def deps(exe, roots=None):
    """Loader-free libraries of EXE; ROOTS = the unpackaged inputs it may come from (none: packaged files only)."""
    return rt.elf_libraries(exe, packages(), roots or {})


def libz():
    return Path(os.path.realpath(next(p for p in deps(GIT) if "libz.so" in p)))


def with_runpath(lib: bytes, value: bytes) -> bytes:
    """LIB with its DT_SONAME entry turned into a DT_RUNPATH of VALUE (written over the soname text, same length)."""
    data = bytearray(lib)
    phoff, = struct.unpack_from("<Q", data, 32); phentsize, phnum = struct.unpack_from("<HH", data, 54)
    segs = [struct.unpack_from("<IIQQQQ", data, phoff + i * phentsize) for i in range(phnum)]
    dyn = next(s for s in segs if s[0] == 2)
    tags = [(off, *struct.unpack_from("<qQ", data, off)) for off in range(dyn[2], dyn[2] + dyn[5] - 15, 16)]
    strtab = next(v for _, t, v in tags if t == 5)
    base = next(o + strtab - va for t, _, o, va, _, sz in segs if t == 1 and va <= strtab < va + sz)
    off, _, name = next(e for e in tags if e[1] == 14)
    assert data.index(b"\0", base + name) - (base + name) == len(value)
    data[base + name:base + name + len(value)] = value
    struct.pack_into("<q", data, off, 29)
    return bytes(data)


class ListingTests(unittest.TestCase):
    """The library listing and the ELF reading (no image build; runs on any host)."""
    def test_unverifiable_listings_refuse(self):
        cases = (("\\tlibmissing.so.9 => not found\\n", 0, "", "unresolved library"),
                 ("\\tsomething odd\\n", 0, "", "unreadable library listing"),
                 ("", 0, "", "empty library listing"),  # a successful but empty listing
                 ("\\tlinux-vdso.so.1 (0x1)\\n", 0, "", "empty library listing"),
                 ("", 1, "\\tstatically linked\\n", "cannot list"),  # a failed listing mentioning static
                 ("\\tstatically linked\\n", 1, "", "cannot list"),
                 ("\\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x1)\\n", 0, "warning\\n", "cannot list"))
        with tempfile.TemporaryDirectory() as d:
            for listing, code, err, reason in cases:
                with self.subTest(listing=listing, code=code, err=err), self.assertRaisesRegex(rt.Refused, reason):
                    rt.libraries(PY, fake_ldd(d, listing, code, err))

    def test_static_result_refused_for_a_file_that_links_libraries(self):
        with tempfile.TemporaryDirectory() as d:
            static = fake_ldd(d, "\\tstatically linked\\n")
            with self.assertRaisesRegex(rt.Refused, "static but it links libraries"): rt.libraries(PY, static)
            (Path(d) / "x.so").write_bytes(b"not an elf")
            with self.assertRaisesRegex(rt.Refused, "not a readable 64-bit ELF"): rt.libraries(Path(d) / "x.so", static)
        self.assertFalse(rt.elf_links_nothing(PY))

    @unittest.skipIf(_pinned_host(), _pinned_host() or "")
    def test_static_result_accepted_for_a_file_that_links_nothing(self):
        leaf = next(p for p in sorted(DYNLOAD.glob("_json.*.so")))  # on the pinned host: an extension needing no library
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(rt.libraries(leaf, fake_ldd(d, "\\tstatically linked\\n")), [])
        self.assertTrue(rt.elf_links_nothing(leaf))

    def test_caller_loader_override_never_reaches_the_listing(self):
        lib = next(p for p in rt.libraries(Path(os.path.realpath("/usr/bin/git"))) if "libz.so" in p)
        with tempfile.TemporaryDirectory() as d:
            shutil.copyfile(lib, Path(d) / Path(lib).name)  # a look-alike outside every package
            old = os.environ.get("LD_LIBRARY_PATH")
            os.environ["LD_LIBRARY_PATH"] = d
            try: self.assertNotIn(d, " ".join(rt.libraries(Path(os.path.realpath("/usr/bin/git")))))
            finally:
                if old is None: os.environ.pop("LD_LIBRARY_PATH")
                else: os.environ["LD_LIBRARY_PATH"] = old
            listing = f"\\tlibz.so.1 => {d}/{Path(lib).name} (0x1)\\n"  # a listing naming it is refused by provenance
            with self.assertRaisesRegex(rt.Refused, "not a file of an installed package"):
                rt.runtime_files(ldd=fake_ldd(d, listing), roots={})

    def test_library_inside_an_input_but_not_copied_refuses(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "__pycache__").mkdir(); (Path(d) / "__pycache__" / "x.so").write_bytes(b"x")  # never copied
            listing = f"\\tx.so => {d}/__pycache__/x.so (0x1)\\n"
            with self.assertRaisesRegex(rt.Refused, "needs an unpinned render file"):
                rt.runtime_files(ldd=fake_ldd(d, listing), roots={Path(d): "playwright"})

    def test_unpackaged_inputs_never_reach_the_host_loader(self):
        """An unpackaged input (here a copy of a real library, and a file that is not an ELF) is read as data only:
        the logging ldd sees the packaged programs and never a path inside the input."""
        lib = libz()
        for bad in (False, True):
            with self.subTest(not_an_elf=bad), tempfile.TemporaryDirectory() as d:
                tool = Path(d) / "tool"; tool.mkdir()
                shutil.copyfile(lib, tool / "a.so")
                if bad: (tool / "b.so").write_bytes(b"\x7fELF but not really")
                ldd, log = logging_ldd(d)
                if bad:
                    with self.assertRaisesRegex(rt.Refused, "not a readable 64-bit ELF file: b.so"):
                        rt.runtime_files(ldd=ldd, roots={tool: "playwright"})
                else:
                    found = rt.runtime_files(ldd=ldd, roots={tool: "playwright"})
                    self.assertEqual(found[f"{rt.RENDER}/node_modules/playwright/a.so"], tool / "a.so")
                seen = log.read_text()
                self.assertIn(str(GIT), seen)  # packaged programs still get the fixed ldd ...
                self.assertNotIn(str(tool), seen)  # ... an unpackaged input never does

    def test_loader_free_listing_matches_ldd_and_refuses_what_it_cannot_resolve(self):
        for exe in (PY, GIT):
            with self.subTest(exe=exe.name):
                self.assertEqual({os.path.realpath(p) for p in deps(exe)},
                                 {os.path.realpath(p) for p in rt.libraries(exe)})
        lib = libz()
        with tempfile.TemporaryDirectory() as d:
            roots = {Path(d): "playwright"}
            (Path(d) / "a.so").write_bytes(lib.read_bytes().replace(b"libc.so.6\0", b"libq.so.6\0"))
            with self.assertRaisesRegex(rt.Refused, "unresolved library of a.so: libq.so.6"):
                deps(Path(d) / "a.so", roots)
            (Path(d) / "p").write_bytes(PY.read_bytes().replace(b"ld-linux-x86-64.so.2\0", b"ld-linux-x86-64.so.3\0"))
            with self.assertRaisesRegex(rt.Refused, "another program interpreter"): deps(Path(d) / "p", roots)
            (Path(d) / "x.so").write_bytes(b"not an elf")
            with self.assertRaisesRegex(rt.Refused, "not a readable 64-bit ELF"): deps(Path(d) / "x.so", roots)

    def test_discovery_opens_only_approved_sources(self):
        """Loader-free discovery reads a file only after its source is approved, and searches only approved dirs:
        a search dir named by an input outside every input and the packaged library dirs (absolute or relative)
        refuses before any lookup; a library found in an approved dir that resolves elsewhere refuses before a byte
        of it is read (every read_bytes call is recorded; the out-of-scope file is also unreadable to this user);
        an input file the build's pins do not match refuses before it is parsed."""
        lib, real_read = libz(), Path.read_bytes
        with tempfile.TemporaryDirectory() as d:
            tool, other = Path(d) / "tool", Path(d) / "other"
            (tool / "x").mkdir(parents=True); other.mkdir()
            roots = {tool: "playwright"}
            (other / "libc.so.6").write_bytes(b"outside every input"); (other / "libc.so.6").chmod(0)
            (tool / "x" / "libc.so.6").symlink_to(other / "libc.so.6")  # found via $ORIGIN/x, resolves outside
            for value, reason in ((b"/tmp/zzzz", "searches outside the approved runtime inputs: /tmp/zzzz"),
                                  (b"zzzz/zzzz", "searches outside the approved runtime inputs: zzzz/zzzz"),
                                  (b"$ORIGIN/x", "not a file of an installed package: " + str(other))):
                (tool / "a.so").write_bytes(with_runpath(lib.read_bytes(), value))
                with self.subTest(runpath=value), mock.patch.object(Path, "read_bytes", autospec=True,
                                                                    side_effect=real_read) as reads:
                    with self.assertRaisesRegex(rt.Refused, reason): deps(tool / "a.so", roots)
                    opened = [str(c.args[0]) for c in reads.call_args_list]
                    self.assertEqual(opened, [str(tool / "a.so")])  # the approved input only, nothing it points at
            (tool / "b.so").write_bytes(lib.read_bytes())
            name = rt.source_name(tool / "b.so", roots)
            good = {name: (hashlib.sha256(lib.read_bytes()).hexdigest(), lib.stat().st_size)}
            self.assertTrue([p for p in rt.elf_libraries(tool / "b.so", packages(), roots, good) if "libc.so" in p])
            for pins in ({}, {name: ("0" * 64, good[name][1])}):
                with self.subTest(pins=pins), self.assertRaisesRegex(rt.Refused, "differs from the pinned manifest"):
                    rt.elf_libraries(tool / "b.so", packages(), roots, pins)

    def test_changed_package_file_refuses(self):
        packages = rt.package_manifest()
        git = os.path.realpath("/usr/bin/git")
        key = git if git in packages else git.replace("/usr/bin/", "/bin/")
        with self.assertRaisesRegex(rt.Refused, "differs from its package"):
            rt.runtime_files(manifest={**packages, key: ("0" * 32, packages[key][1])}, roots={})

    def test_unpackaged_files_only_inside_the_named_inputs(self):
        packages = rt.package_manifest()
        with tempfile.TemporaryDirectory() as d:
            tool, other = Path(d) / "tool", Path(d) / "other"
            tool.mkdir(); other.mkdir()
            for p in (tool / "a.so", other / "a.so"): p.write_bytes(b"x")
            (tool / "link").symlink_to(other / "a.so")
            roots = {tool: "playwright"}
            self.assertEqual(rt.package_of(tool / "a.so", packages, roots), ("", "unpackaged:playwright"))
            for refused in (other / "a.so", tool / "link"):  # outside every input; a link inside one
                with self.subTest(src=refused), self.assertRaisesRegex(rt.Refused, "not a file of an installed package"):
                    rt.package_of(refused, packages, roots)
            # a packaged file is still checked against its package even when an input root would contain it
            git = Path(os.path.realpath("/usr/bin/git"))
            self.assertNotEqual(rt.package_of(git, packages, {git.parent: "node"})[0], "")
        with tempfile.TemporaryDirectory() as d, self.assertRaisesRegex(rt.Refused, "render input missing"):
            rt.unpackaged_roots(Path(d))  # a home without the pinned tools

    def test_pinned_tool_versions_match_their_users(self):
        self.assertIn(f'PLAYWRIGHT_VERSION = "{rt.PLAYWRIGHT_VERSION}"', (REPO_ROOT / "hass" / "preview.py").read_text())
        self.assertIn(f'PILLOW_VERSION: "{rt.PILLOW_VERSION}"', (REPO_ROOT / ".github/workflows/check.yml").read_text())

    def test_malformed_pinned_manifest_refuses(self):
        good = "bin/git " + "a" * 64 + " 1 git /usr/bin/git"
        for text in ("", "# only a comment\n", good + " extra\n", good.replace("a" * 64, "a" * 63) + "\n",
                     good.replace(" 1 ", " x ") + "\n", good.replace("bin/git", "/bin/git") + "\n",
                     good.replace("bin/git", "../git") + "\n", good.replace(" /usr/bin/git", " usr/bin/git") + "\n",
                     good.replace(" /usr/bin/git", " node:../git") + "\n", good.replace(" /usr/bin/git", " node:/git") + "\n",
                     f"{good}\n{good}\n"):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as d:
                (Path(d) / "m.txt").write_text(text)
                with self.assertRaisesRegex(rt.Refused, "pinned runtime manifest"): rt.pinned_manifest(Path(d) / "m.txt")


class SealedBuildTests(unittest.TestCase):
    """The host collects the user-writable inputs only through confined opens and reads the box's output back the same
    way (any host; the box itself is exercised by RuntimeImageTests)."""
    SECRET = b"OUT-OF-SCOPE SENTINEL BYTES"

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="hass-sealed-test-"))
        self.root = self.d / "inputs" / "playwright"
        (self.root / "lib" / "__pycache__").mkdir(parents=True)
        (self.root / "lib" / "a.js").write_bytes(b"a"); (self.root / "cli.js").write_bytes(b"cli")
        (self.root / "lib" / "__pycache__" / "x.pyc").write_bytes(b"cache")
        (self.root / "lib" / "link.js").symlink_to("a.js")
        (self.d / "outside").mkdir(); (self.d / "outside" / "a.js").write_bytes(self.SECRET)
        self.snap = self.d / "snap"; self.snap.mkdir()
        self.reads = []
        real_read = os.read

        def read(fd, n):
            data = real_read(fd, n); self.reads.append(data); return data
        patcher = mock.patch.object(os, "read", read); patcher.start(); self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.addCleanup(setattr, rt, "_RACE_HOOK", None)

    def never_read_the_sentinel(self):
        self.assertFalse([c for c in self.reads if self.SECRET in c], "the out-of-scope file was read")

    def test_snapshot_copies_plain_files_once_and_skips_links_and_caches(self):
        self.assertEqual(rt.snapshot({self.root: "playwright"}, self.snap), [["0/playwright", "playwright"]])
        got = sorted(p.relative_to(self.snap).as_posix() for p in self.snap.rglob("*") if p.is_file())
        self.assertEqual(got, ["0/playwright/cli.js", "0/playwright/lib/a.js"])
        self.assertEqual((self.snap / "0/playwright/lib/a.js").read_bytes(), b"a")
        two = {self.d / "inputs" / "PIL": "pillow", self.d / "inputs" / "pillow.libs": "pillow", self.root: "playwright"}
        for p in list(two)[:2]: p.mkdir(); (p / "f").write_bytes(b"f")
        snap2 = self.d / "snap2"; snap2.mkdir()
        self.assertEqual(sorted(k for k, _ in rt.snapshot(two, snap2)), ["0/PIL", "0/pillow.libs", "0/playwright"])

    def swap(self, target, replacement):
        def hook(dir_fd, name):
            if name == target.name and os.path.samestat(os.fstat(dir_fd), os.stat(target.parent)):
                rt._RACE_HOOK = None
                (shutil.rmtree if target.is_dir() and not target.is_symlink() else os.unlink)(target)
                replacement(target)
        rt._RACE_HOOK = hook

    def swapped_for_a_link_refuses_unread(self, target, to):
        self.swap(target, lambda t: t.symlink_to(to))
        with self.assertRaisesRegex(rt.Refused, "changed while it was collected"):
            rt.snapshot({self.root: "playwright"}, self.snap)
        self.never_read_the_sentinel()

    def test_file_swapped_for_a_link_after_its_check_is_refused_unread(self):
        self.swapped_for_a_link_refuses_unread(self.root / "lib" / "a.js", self.d / "outside" / "a.js")

    def test_parent_dir_swapped_for_a_link_after_its_check_is_refused_unread(self):
        self.swapped_for_a_link_refuses_unread(self.root / "lib", self.d / "outside")

    def fresh(self, name):
        (self.d / name).mkdir(); return self.d / name

    def test_hard_link_fifo_and_swapped_in_fifo_refuse_before_any_read(self):
        os.link(self.d / "outside" / "a.js", self.root / "secret.js")
        with self.assertRaisesRegex(rt.Refused, "linked elsewhere"): rt.snapshot({self.root: "playwright"}, self.snap)
        self.never_read_the_sentinel()
        os.unlink(self.root / "secret.js"); os.mkfifo(self.root / "pipe")
        with self.assertRaisesRegex(rt.Refused, "not a plain file"): rt.snapshot({self.root: "playwright"}, self.fresh("s2"))
        os.unlink(self.root / "pipe")
        self.swap(self.root / "cli.js", os.mkfifo)  # stated a file, opened a FIFO (O_NONBLOCK: never waits)
        with self.assertRaisesRegex(rt.Refused, "changed or is linked"):
            rt.snapshot({self.root: "playwright"}, self.fresh("s3"))

    def test_built_image_is_read_back_only_as_exactly_the_pinned_files(self):
        out = self.d / "out"; (out / "lib").mkdir(parents=True)
        files = {"bin/node": b"node", "lib/x.js": b"x"}
        (out / "bin").mkdir()
        for rel, data in files.items(): (out / rel).write_bytes(data)
        pins = {rel: (hashlib.sha256(b).hexdigest(), len(b), "unpackaged:node", f"node:{rel}") for rel, b in files.items()}
        rt.verify_image(out, pins, {})
        cases = {"extra": lambda: (out / "lib" / "y.js").write_bytes(b"y"),
                 "missing": lambda: (out / "lib" / "x.js").unlink(),
                 "changed": lambda: (out / "lib" / "x.js").write_bytes(b"z"),
                 "link": lambda: ((out / "lib" / "x.js").unlink(), (out / "lib" / "x.js").symlink_to(out / "bin/node")),
                 "hard link": lambda: ((out / "lib" / "x.js").unlink(), os.link(self.d / "outside/a.js", out / "lib/x.js"))}
        for name, change in cases.items():
            with self.subTest(case=name):
                change()
                with self.assertRaises(rt.Refused): rt.verify_image(out, pins, {})
                for p in (out / "lib").iterdir(): p.unlink()
                (out / "lib" / "x.js").write_bytes(b"x")
        self.never_read_the_sentinel()
        packaged = {"bin/node": (*pins["bin/node"][:2], "nodejs", "/usr/bin/node"), "lib/x.js": pins["lib/x.js"]}
        with self.assertRaisesRegex(rt.Refused, "bin/node"):  # a packaged file must also match its package's md5
            rt.verify_image(out, packaged, {"/usr/bin/node": ("0" * 32, "nodejs")})
        rt.verify_image(out, packaged, {"/usr/bin/node": (hashlib.md5(b"node").hexdigest(), "nodejs")})

    def test_box_sees_only_packaged_files_and_the_snapshot(self):
        argv = rt.box_argv(Path("/w/in"), Path("/w/out"), "box-build")
        self.assertEqual(argv[:7], [rt.BWRAP, *rt.BOX_FLAGS])
        binds = [(argv[i], argv[i + 1], argv[i + 2]) for i, a in enumerate(argv) if a.endswith("bind")]
        self.assertEqual(binds, [*(("--ro-bind", p, p) for p in rt.BOX_BINDS), ("--ro-bind", "/w/in", "/in"),
                                 ("--bind", "/w/out", "/out")])
        self.assertFalse({"--share-net", "--bind-try", "--dev-bind", "--setenv"} & set(argv[:argv.index("--proc")]))
        self.assertEqual(argv[argv.index("--") + 1:], ["/usr/bin/python3", "-I", "-S", "-B",
                                                       "/in/tool/isolated_runtime.py", "box-build"])
        for cmd in ("box-build", "box-lock"):  # outside the box these refuse
            r = subprocess.run(["python3", "-B", str(SCRIPT), cmd], capture_output=True, text=True)
            self.assertEqual((r.returncode, json.loads(r.stdout)), (2, {"refused": "box commands run only inside the sealed build box"}))


@unittest.skipIf(_pinned_host(), _pinned_host() or "")
@unittest.skipIf(_bwrap_usable(), _bwrap_usable() or "")
class RuntimeImageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = Path(tempfile.mkdtemp(prefix="hass-runtime-test-"))
        (cls.base / "a").mkdir(); (cls.base / "b").mkdir()
        cls.digest = rt.build_runtime(cls.base / "a")
        cls.image = cls.base / "a"

    @classmethod
    def tearDownClass(cls):
        unseal_remove(cls.base)

    def test_image_is_exactly_the_pinned_manifest(self):
        names = {p.relative_to(self.image).as_posix() for p in self.image.rglob("*") if p.is_file()}
        self.assertEqual(names, set(rt.pinned_manifest()) | {rt.VERSION_FILE, rt.FONTCONFIG_FILE})
        for rel, (sha, size, _, _) in rt.pinned_manifest().items():
            data = (self.image / rel).read_bytes()
            self.assertEqual((hashlib.sha256(data).hexdigest(), len(data)), (sha, size), rel)
        self.assertEqual((self.image / rt.VERSION_FILE).read_text(), rt.RUNTIME_VERSION + "\n")
        self.assertEqual((self.image / rt.FONTCONFIG_FILE).read_text(), rt.FONTCONFIG_TEXT)
        stdlib = [n for n in names if n.startswith(f"lib/{PY.name}/")]
        self.assertFalse([n for n in stdlib if set(n.split("/")) & (rt.STDLIB_SKIP | {"sitecustomize.py"})])
        self.assertLessEqual({n.split("/")[0] for n in names}, {"bin", "lib", "lib64", "share"})
        self.assertEqual(sorted(os.listdir(self.image / "bin")), ["git", "node", "python3", "tesseract"])
        unpackaged = {r for r, (_, _, pkg, _) in rt.pinned_manifest().items() if pkg.startswith("unpackaged:")}
        self.assertTrue(unpackaged)
        self.assertFalse([r for r in unpackaged if r != "bin/node" and not r.startswith(rt.RENDER + "/")])
        self.assertFalse([p for p in self.image.rglob("*") if p.is_symlink() or os.stat(p).st_mode & 0o222])

    def test_committed_manifest_is_what_discovery_finds(self):
        self.assertEqual(rt.lock_sealed(), rt.PINNED.read_text())  # computed inside the sealed box

    def test_unpinned_missing_or_changed_inputs_refuse(self):
        lines = rt.PINNED.read_text().splitlines(keepends=True)
        for prefix in ("lib/x86_64-linux-gnu/libz.so", "bin/node "):  # a packaged and an unpackaged row
            row = next(i for i, ln in enumerate(lines) if ln.startswith(prefix))
            self.changed_rows_refuse(lines, row)

    def changed_rows_refuse(self, lines, row):
        f = lines[row].split(" ")
        cases = {"missing row (unpinned input)": lines[:row] + lines[row + 1:],
                 "extra row (input not found)": lines + [" ".join([f[0] + "x"] + f[1:])],
                 "other source": lines[:row] + [" ".join(f[:4] + ["/usr/lib/other.so\n"])] + lines[row + 1:],
                 "other sha256": lines[:row] + [" ".join([f[0], "0" * 64] + f[2:])] + lines[row + 1:],
                 "other size": lines[:row] + [" ".join(f[:2] + ["1"] + f[3:])] + lines[row + 1:],
                 "other package": lines[:row] + [" ".join(f[:3] + [f[3] + "-other"] + f[4:])] + lines[row + 1:]}
        for name, text in cases.items():
            with self.subTest(case=name, row=f[0]), tempfile.TemporaryDirectory() as d:
                (Path(d) / "m.txt").write_text("".join(text)); (Path(d) / "out").mkdir()
                with self.assertRaisesRegex(rt.Refused, "differ.* from the pinned manifest"):
                    rt.build_runtime(Path(d) / "out", pinned=Path(d) / "m.txt")
                unseal_remove(Path(d) / "out")

    def test_digest_is_stable_and_refuses_links_and_reuse(self):
        self.assertEqual(rt.build_runtime(self.base / "b"), self.digest)
        self.assertEqual(rt.image_digest(self.image), self.digest)
        with self.assertRaisesRegex(rt.Refused, "not empty"): rt.build_runtime(self.base / "b")
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "x").symlink_to("/etc/passwd")
            with self.assertRaisesRegex(rt.Refused, "not a plain file"): rt.image_digest(Path(d))

    def test_cli_prints_version_and_digest(self):
        with tempfile.TemporaryDirectory() as d:
            out = subprocess.run(["python3", "-B", str(SCRIPT), "build", f"{d}/rt"], capture_output=True, text=True)
            self.assertEqual(out.returncode, 2)  # destination must exist and be empty
            os.mkdir(f"{d}/rt")
            out = subprocess.run(["python3", "-B", str(SCRIPT), "build", f"{d}/rt"], capture_output=True, text=True)
            self.assertEqual(json.loads(out.stdout), {"runtime": rt.RUNTIME_VERSION, "digest": self.digest})
            unseal_remove(Path(d) / "rt")

    @unittest.skipIf(_bwrap_usable(), _bwrap_usable() or "")
    def test_guest_with_only_this_image_runs_stdlib_git_node_and_tesseract(self):
        argv = ["bwrap", "--unshare-all", "--die-with-parent", "--clearenv", "--ro-bind", str(self.image), "/usr",
                "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--setenv", "PATH", "/usr/bin"]
        for cmd in (["/usr/bin/python3", "-B", "-I", "-S", "-m", "platform"],
                    ["/usr/bin/python3", "-B", "-I", "-S", "-m", "sqlite3", "--help"],
                    ["/usr/bin/git", "init", "-q", "--template=", "/tmp/store"],
                    ["/usr/bin/node", "--version"], ["/usr/bin/tesseract", "--version"]):
            with self.subTest(cmd=cmd[-1]):
                r = subprocess.run(argv + ["--"] + cmd, capture_output=True, text=True, env={})
                self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
