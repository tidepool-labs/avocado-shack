"""Isolated owner demo D1 (containment): scripts/hass/isolated_demo.py.

The plan check refuses every cross-wired launch plan before a guest starts. Real bubblewrap launches (skipped with a
reason where bubblewrap or user namespaces are unavailable) prove the honest guest is contained, and that the guest's
own checks go red when a launch is deliberately cross-wired past the plan check (shared network, a host directory, a
writable code image, a leaked variable, another image digest).
Run: python3 -B -m unittest hass.tests.test_isolated_demo -v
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

SCRIPT = REPO_ROOT / "scripts" / "hass" / "isolated_demo.py"
spec = importlib.util.spec_from_file_location("isolated_demo", SCRIPT)
assert spec is not None and spec.loader is not None
iso = importlib.util.module_from_spec(spec)
spec.loader.exec_module(iso)


def _bwrap_usable():
    if not shutil.which("bwrap"): return "bubblewrap is not installed"
    r = subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
                        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "/usr/bin/true"],
                       capture_output=True)
    return None if r.returncode == 0 else "user namespaces are not available to bubblewrap here"


SKIP = _bwrap_usable()
SESSION = "0123456789abcdef0123456789abcdef"


class PlanCheckTests(unittest.TestCase):
    def setUp(self):
        self.image = Path("/nonexistent/hass-image")
        self.steps = iso.plan(self.image, SESSION, "d" * 64)

    def refused(self, steps):
        with self.assertRaises(iso.Refused): iso.check_plan(steps, self.image)

    def test_honest_plan_passes(self):
        iso.check_plan(self.steps, self.image)

    def test_cross_wired_plans_refuse(self):
        home = os.path.expanduser("~")
        for bad in [("bind", str(self.image), iso.GUEST_CODE),        # writable code image
                    ("bind", "/usr", "/usr"),                         # writable system
                    ("dev-bind", "/dev", "/dev"),                     # host devices
                    ("ro-bind", home, "/home/guest/host"),            # host home
                    ("ro-bind", "/run", "/run"),                      # host sockets / services
                    ("ro-bind", "/tmp", "/tmp"),                      # shared temp
                    ("tmpfs", "/run"), ("symlink", "/home", "/hosthome"),
                    ("setenv", "SSH_AUTH_SOCK", "/tmp/agent"),        # leaked variable
                    ("setenv", "HOME", "/home/user"),                 # allowed name, other value
                    ("share-net",)]:                                  # any other option
            with self.subTest(bad=bad[0]):
                self.refused(self.steps + [bad])

    def test_code_image_bound_exactly_once(self):
        self.refused([s for s in self.steps if s[2:3] != (iso.GUEST_CODE,)])
        self.refused(self.steps + [("ro-bind", str(self.image), iso.GUEST_CODE)])


class GuestCheckTests(unittest.TestCase):
    """guest_checks() on recorded /proc texts: each unsafe reading refuses."""
    NET = "Inter-|\n face |\n    lo: 0 0 0\n"
    UNIX = "Num       RefCount Protocol Flags    Type St Inode Path\n"
    MOUNTS = "".join(f"1 1 0:1 / {p} {'ro' if p in iso.READ_ONLY else 'rw'},nosuid - x x rw\n"
                     for p in sorted(iso.MOUNTS))
    STATUS = "Name:\tpython3\nCapEff:\t0000000000000000\n"

    def env(self, **extra):
        return {**iso.ENV, iso.ENV_SESSION: SESSION, iso.ENV_IMAGE: "d" * 64, **extra}

    def base(self):
        return {"/proc/net/dev": self.NET, "/proc/net/unix": self.UNIX, "/proc/self/mountinfo": self.MOUNTS,
                "/proc/self/status": self.STATUS}

    def test_honest_reading_passes(self):
        self.assertEqual(iso.guest_checks(self.env(), self.base().__getitem__)["net"], "lo only")

    def test_unsafe_readings_refuse(self):
        cases = {"eth0": dict(env=None, files={"/proc/net/dev": self.NET + "  eth0: 1 2 3\n"}),
                 "unix socket": dict(env=None, files={"/proc/net/unix": self.UNIX + "0000: 00000002 0 10000 1 01 1 @/tmp/.X11\n"}),
                 "host mount": dict(env=None, files={"/proc/self/mountinfo": self.MOUNTS + "9 1 0:9 / /run rw - x x rw\n"}),
                 "writable code": dict(env=None, files={"/proc/self/mountinfo": self.MOUNTS.replace(
                     f" {iso.GUEST_CODE} ro,", f" {iso.GUEST_CODE} rw,")}),
                 "missing mount": dict(env=None, files={"/proc/self/mountinfo": "".join(
                     l + "\n" for l in self.MOUNTS.splitlines() if " /tmp " not in l)}),
                 "capability": dict(env=None, files={"/proc/self/status": "CapEff:\t0000000000000400\n"}),
                 "leaked env": dict(env=self.env(DISPLAY=":0"), files={}),
                 "bad session": dict(env=self.env(**{iso.ENV_SESSION: "x"}), files={})}
        for name, c in cases.items():
            with self.subTest(case=name), self.assertRaises(iso.Refused):
                iso.guest_checks(c["env"] or self.env(), {**self.base(), **c["files"]}.__getitem__)


@unittest.skipIf(SKIP, SKIP or "")
class RealGuestTests(unittest.TestCase):
    """Real bubblewrap guests from an image exported from HEAD."""
    @classmethod
    def setUpClass(cls):
        cls.base = Path(tempfile.mkdtemp(prefix="hass-isolated-test-"))
        cls.image = cls.base / "image"; cls.image.mkdir()
        cls.digest = iso.export_image("HEAD", cls.image)

    @classmethod
    def tearDownClass(cls):
        for p in [cls.base, *cls.base.rglob("*")]:
            if p.is_dir(): os.chmod(p, 0o700)
        shutil.rmtree(cls.base)

    def launch(self, steps=None, extra=()):
        steps = steps or iso.plan(self.image, SESSION, self.digest)
        return iso.launch(iso.to_argv(steps, extra))

    def test_honest_guest_is_contained(self):
        v = self.launch()
        self.assertEqual(v["verdict"], "contained", v)
        self.assertEqual((v["session"], v["image"]), (SESSION, self.digest))
        self.assertEqual(set(v["checks"]), {"net", "unix", "mounts", "caps", "env", "paths", "state"})

    def test_preflight_end_to_end(self):
        v = iso.preflight("HEAD")
        self.assertEqual(v["verdict"], "contained", v)
        self.assertEqual(json.loads(json.dumps(v))["rev"], "HEAD")

    def test_cross_wired_launches_go_red(self):
        sock_dir = tempfile.mkdtemp(prefix="hass-iso-sock-", dir=self.base)
        cases = {"shared network": dict(extra=("--share-net",), why="network device"),
                 "host directory": dict(extra=("--ro-bind", sock_dir, "/hostdir"), why="mount set"),
                 "leaked variable": dict(extra=("--setenv", "SSH_AUTH_SOCK", "/tmp/agent"), why="environment"),
                 "writable code image": dict(steps=[("bind",) + s[1:] if s[:1] == ("ro-bind",) and s[2] == iso.GUEST_CODE
                                                    else s for s in iso.plan(self.image, SESSION, self.digest)],
                                             why="writable"),
                 "other image": dict(steps=iso.plan(self.image, SESSION, "e" * 64), why="digest")}
        for name, c in cases.items():
            with self.subTest(case=name):
                v = self.launch(c.get("steps"), c.get("extra", ()))
                self.assertEqual(v["verdict"], "refused", v)
                self.assertIn(c["why"], v["reason"])


if __name__ == "__main__":
    unittest.main()
