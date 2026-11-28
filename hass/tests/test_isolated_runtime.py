"""Isolated owner demo runtime image: scripts/hass/isolated_runtime.py.

The image holds only the curated set (interpreter, stdlib without tests/GUI/site packages, git, loader and the listed
shared libraries) as sealed plain files, its digest is stable and refuses links, and (where bubblewrap and user
namespaces are available; skipped with a reason otherwise) a guest given ONLY this image as /usr runs python3's stdlib
and git with nothing else from the host.
Run: python3 -B -m unittest hass.tests.test_isolated_runtime -v
"""
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from hass.content_model import REPO_ROOT

SCRIPT = REPO_ROOT / "scripts" / "hass" / "isolated_runtime.py"
spec = importlib.util.spec_from_file_location("isolated_runtime", SCRIPT)
assert spec is not None and spec.loader is not None
rt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rt)


def _bwrap_usable():
    if not shutil.which("bwrap"): return "bubblewrap is not installed"
    r = subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
                        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "/usr/bin/true"],
                       capture_output=True)
    return None if r.returncode == 0 else "user namespaces are not available to bubblewrap here"


def unseal_remove(base):
    for p in [base, *base.rglob("*")]:
        if p.is_dir() and not p.is_symlink(): os.chmod(p, 0o700)
    shutil.rmtree(base)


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

    def test_only_the_curated_set_sealed(self):
        names = {p.relative_to(self.image).as_posix() for p in self.image.rglob("*")}
        self.assertTrue({"bin/python3", "bin/git", rt.VERSION_FILE} <= names)
        self.assertEqual((self.image / rt.VERSION_FILE).read_text(), rt.RUNTIME_VERSION + "\n")
        self.assertFalse([n for n in names if set(n.split("/")) & (rt.STDLIB_SKIP | {"sitecustomize.py"})])
        self.assertLessEqual({n.split("/")[0] for n in names}, {"bin", "lib", "lib64", "share"})
        self.assertEqual(sorted(os.listdir(self.image / "bin")), ["git", "python3"])
        self.assertFalse([p for p in self.image.rglob("*") if p.is_symlink() or os.stat(p).st_mode & 0o222])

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
    def test_guest_with_only_this_image_runs_stdlib_and_git(self):
        argv = ["bwrap", "--unshare-all", "--die-with-parent", "--clearenv", "--ro-bind", str(self.image), "/usr",
                "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--setenv", "PATH", "/usr/bin"]
        for cmd in (["/usr/bin/python3", "-B", "-I", "-S", "-m", "platform"],
                    ["/usr/bin/python3", "-B", "-I", "-S", "-m", "sqlite3", "--help"],
                    ["/usr/bin/git", "init", "-q", "--template=", "/tmp/store"]):
            with self.subTest(cmd=cmd[-1]):
                r = subprocess.run(argv + ["--"] + cmd, capture_output=True, text=True, env={})
                self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
