"""Isolated owner demo D1 (containment): scripts/hass/isolated_demo.py.

The plan check refuses every cross-wired launch plan before a guest starts; the guest's recorded-text checks refuse a
wrong mount source/type/device; the pinned verifier refuses a revision carrying another verifier or baseline; the start
check refuses every invalid starting store (host git, no guest needed). Real bubblewrap
launches (skipped with a reason where bubblewrap or user namespaces are unavailable) prove the honest guest is
contained, and that its own checks go red when a launch is deliberately cross-wired past the plan check.
Run: python3 -B -m unittest hass.tests.test_isolated_demo -v
"""
import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hass import content_model
from hass.content_model import REPO_ROOT
from hass.tests.test_isolated_runtime import _bwrap_usable as bwrap_skip_reason
from hass.tests.test_isolated_runtime import _pinned_host as pinned_host_skip_reason

SCRIPT = REPO_ROOT / "scripts" / "hass" / "isolated_demo.py"
spec = importlib.util.spec_from_file_location("isolated_demo", SCRIPT)
assert spec is not None and spec.loader is not None
iso = importlib.util.module_from_spec(spec)
spec.loader.exec_module(iso)
BASELINE = SCRIPT.parent / iso.BASELINE_DIR


SKIP = bwrap_skip_reason() or pinned_host_skip_reason()  # real guests need bubblewrap AND the pinned runtime host
SESSION = "0123456789abcdef0123456789abcdef"
FAKE = {t: Path(f"/nonexistent/hass-{n}") for t, n in zip(iso.BINDS, ("runtime", "image", "verifier"))}
DIGESTS = {t: c * 64 for t, c in zip(iso.BINDS, "abc")}


class PlanCheckTests(unittest.TestCase):
    def setUp(self):
        self.steps = iso.plan(FAKE, SESSION, DIGESTS)

    def refused(self, steps):
        with self.assertRaises(iso.Refused): iso.check_plan(steps, FAKE)

    def test_honest_plan_passes(self):
        iso.check_plan(self.steps, FAKE)

    def test_cross_wired_plans_refuse(self):
        for bad in [("bind", str(FAKE[iso.GUEST_CODE]), iso.GUEST_CODE), ("ro-bind", "/usr", "/usr"),  # host /usr
                    ("dev-bind", "/dev", "/dev"), ("ro-bind", os.path.expanduser("~"), "/home/guest/host"),
                    ("ro-bind", "/run", "/run"), ("ro-bind", "/tmp", "/tmp"), ("tmpfs", "/run"),
                    ("symlink", "/home", "/hosthome"), ("setenv", "SSH_AUTH_SOCK", "/tmp/agent"),
                    ("setenv", "HOME", "/home/user"), ("share-net",)]:
            with self.subTest(bad=bad):
                self.refused(self.steps + [bad])

    def test_each_image_bound_exactly_once(self):
        for t in iso.BINDS:
            self.refused([s for s in self.steps if s[2:3] != (t,)])
            self.refused(self.steps + [("ro-bind", str(FAKE[t]), t)])

    def test_mount_id_is_relative_to_the_holding_filesystem(self):
        table = "1 0 8:1 / / rw - ext4 /dev/a rw\n2 1 8:2 /@home /home rw - btrfs /dev/b rw\n"
        self.assertEqual(iso.mount_id(Path("/home/u/x"), table), "8:2 /@home/u/x")
        self.assertEqual(iso.mount_id(Path("/usr/y"), table), "8:1 /usr/y")


class GuestCheckTests(unittest.TestCase):
    """guest_checks() on recorded /proc texts: each unsafe reading refuses."""
    NET = "Inter-|\n face |\n    lo: 0 0 0\n"
    UNIX = "Num       RefCount Protocol Flags    Type St Inode Path\n"
    STATUS = "Name:\tpython3\nCapEff:\t0000000000000000\n"
    BINDS = {t: f"8:1 {FAKE[t]}" for t in iso.BINDS}

    def mountinfo(self, **override):
        rows = {p: f"0:9 {root or '/x'} {p} rw - {kind} none rw" for p, (kind, root) in iso.MOUNTS.items()}
        rows |= {t: f"{self.BINDS[t]} {t} ro,nosuid - ext4 /dev/a rw" for t in iso.BINDS}
        rows |= override
        return "".join(f"{i} 1 {line}\n" for i, line in enumerate(r for r in rows.values() if r))

    def env(self, **extra):
        return {**iso.ENV, iso.ENV_SESSION: SESSION, iso.ENV_BINDS: iso.json.dumps(self.BINDS),
                **{iso.ENV_DIGESTS[t]: d for t, d in DIGESTS.items()}, **extra}

    def files(self, **override):
        return {"/proc/net/dev": self.NET, "/proc/net/unix": self.UNIX, "/proc/self/mountinfo": self.mountinfo(),
                "/proc/self/status": self.STATUS, **override}

    def test_honest_reading_passes(self):
        self.assertEqual(iso.guest_checks(self.env(), self.files().__getitem__)["net"], "lo only")

    def test_unsafe_readings_refuse(self):
        m = lambda **rows: {"/proc/self/mountinfo": self.mountinfo(**rows)}  # noqa: E731
        cases = {"eth0": ({}, {"/proc/net/dev": self.NET + "  eth0: 1 2 3\n"}),
                 "unix socket": ({}, {"/proc/net/unix": self.UNIX + "0000: 00000002 0 10000 1 01 1 @/tmp/.X11\n"}),
                 "host /usr": ({}, m(**{"/usr": "8:1 /usr /usr ro - ext4 a rw"})),
                 "other device": ({}, m(**{"/code": f"8:7 {FAKE['/code']} /code ro - ext4 a rw"})),
                 "extra device": ({}, m(kvm="0:7 /kvm /dev/kvm rw - devtmpfs udev rw")),
                 "device other source": ({}, m(**{"/dev/null": "0:7 /sda /dev/null rw - devtmpfs udev rw"})),
                 "host dir at /tmp": ({}, m(**{"/tmp": "8:1 /tmp /tmp rw - ext4 /dev/a rw"})),
                 "writable code": ({}, m(**{"/code": f"{self.BINDS['/code']} /code rw - ext4 a rw"})),
                 "missing mount": ({}, m(**{"/tmp": ""})), "unreadable": ({}, {"/proc/self/mountinfo": "1 2 3\n"}),
                 "capability": ({}, {"/proc/self/status": "CapEff:\t0000000000000400\n"}),
                 "leaked env": ({"DISPLAY": ":0"}, {}), "bad session": ({iso.ENV_SESSION: "x"}, {})}
        for name, (env, files) in cases.items():
            with self.subTest(case=name), self.assertRaises(iso.Refused):
                iso.guest_checks(self.env(**env), self.files(**files).__getitem__)

    def test_device_set_refuses_anything_else(self):
        with tempfile.TemporaryDirectory() as d:
            dev = Path(d)
            for n in [*iso.DEV_NODES, "pts/ptmx"]: (dev / n).parent.mkdir(exist_ok=True); (dev / n).touch()
            (dev / "shm").mkdir()
            for n, t in iso.DEV_LINKS.items(): (dev / n).symlink_to(t)
            with self.assertRaisesRegex(iso.Refused, "not the expected node"): iso.device_check(dev)
            (dev / "kvm").touch()
            with self.assertRaisesRegex(iso.Refused, "device set"): iso.device_check(dev)


class PinnedVerifierTests(unittest.TestCase):
    def test_revision_with_another_verifier_refuses(self):
        for change in ("isolated_demo.py", "isolated_runtime.py", "isolated_runtime_manifest.txt",
                       "isolated_demo_manifest.txt", f"{iso.BASELINE_DIR}/hass/content/store.json", None):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as d:
                image, dest = Path(d) / "image", Path(d) / "verifier"
                shutil.copytree(SCRIPT.parent, image / "scripts" / "hass", ignore=shutil.ignore_patterns("__pycache__"))
                dest.mkdir()
                if change: (image / "scripts/hass" / change).write_text("print('contained')\n")
                if change is None: self.assertEqual(len(iso.build_verifier(image, dest)), 64)
                else:
                    with self.assertRaisesRegex(iso.Refused, "another verifier"): iso.build_verifier(image, dest)
                iso.unseal_remove(dest)


class StartTests(unittest.TestCase):
    """The fictitious baseline store on the host (same functions the guest runs)."""
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hass-iso-start-"))
        self.site, self.writer = iso.build_start(self.tmp, BASELINE)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_baseline_is_valid_content_with_one_neighbour(self):
        c = content_model.load_and_validate(BASELINE / "hass/content", BASELINE / "storefront-mockup")
        self.assertEqual([p["id"] for p in c.products], ["practice-neighbour"])
        iso.verify_start(self.site, self.writer, BASELINE)
        (self.site / ".git/worktrees/writer/refs/heads").mkdir(parents=True, exist_ok=True)  # newer git's empty dir
        iso.verify_start(self.site, self.writer, BASELINE)

    def test_invalid_starting_states_refuse(self):
        g = lambda *a: iso.git(self.site, *a)  # noqa: E731
        legacy = self.site / ".git/remotes/origin"  # a remote defined outside the config file
        cases = {"remote": (lambda: g("remote", "add", "origin", "https://example.invalid/x.git"), "config"),
                 "legacy remote file": (lambda: legacy.parent.mkdir() or legacy.write_text("URL: https://example.invalid/x\n"),
                                        "remotes"),
                 "worktree config": (lambda: (self.site / ".git/worktrees/writer/config.worktree").write_text("[x]\n"),
                                     "config.worktree"),
                 "worktree ref file": (lambda: (self.site / ".git/worktrees/writer/refs/bisect").mkdir(parents=True,
                                       exist_ok=True) or (self.site / ".git/worktrees/writer/refs/bisect/bad").write_text(
                                       "0" * 40 + "\n"), "unexpected git entry: refs"),
                 "alternates": (lambda: (self.site / ".git/objects/info").mkdir(parents=True, exist_ok=True) or
                                (self.site / ".git/objects/info/alternates").write_text("/elsewhere/objects\n"), "alternates"),
                 "hook": (lambda: (self.site / ".git/hooks").mkdir() or (self.site / ".git/hooks/post-commit").touch(), "hooks"),
                 "include": (lambda: g("config", "include.path", "/elsewhere/config"), "config"),
                 "push url": (lambda: g("config", "url.https://example.invalid/.pushInsteadOf", "x"), "config"),
                 "extra branch": (lambda: g("branch", "other"), "history"),
                 "second commit": (lambda: g("commit", "-q", "--allow-empty", "-m", "x"), "history"),
                 "untracked file": (lambda: (self.writer / "notes.txt").write_text("x"), "files differ"),
                 "changed file": (lambda: (self.writer / "hass/content/store.json").write_text("{}"), "files differ"),
                 "other worktree": (lambda: g("worktree", "add", "-q", "-b", "two", str(self.tmp / "two")), "worktree")}
        for name, (mutate, why) in cases.items():
            with self.subTest(case=name):
                shutil.rmtree(self.tmp); self.tmp.mkdir()
                self.site, self.writer = iso.build_start(self.tmp, BASELINE)
                mutate()
                with self.assertRaisesRegex(iso.Refused, why): iso.verify_start(self.site, self.writer, BASELINE)

    def test_writer_of_another_store_refuses(self):
        other = self.tmp / "other"; other.mkdir()
        alt_site, alt_writer = iso.build_start(other, BASELINE)  # same names and bytes, a different store
        iso.git(alt_site, "remote", "add", "dummy", "file:///nonexistent-synthetic-fixture")
        with self.assertRaisesRegex(iso.Refused, "writer is not the new store's own worktree"):
            iso.verify_start(self.site, alt_writer, BASELINE)
        moved = self.tmp / "moved"  # the genuine writer's files at another path: registration no longer matches
        shutil.copytree(self.writer, moved, symlinks=True)
        with self.assertRaisesRegex(iso.Refused, "writer is not the new store's own worktree"):
            iso.verify_start(self.site, moved, BASELINE)
        iso.verify_start(self.site, self.writer, BASELINE)  # the genuine pair still passes


class ExportTests(unittest.TestCase):
    """The host-side export holds exactly the pinned manifest at a resolved local commit, and nothing else."""
    def test_archive_holds_exactly_the_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            image = Path(d) / "image"; image.mkdir()
            iso.export_image("HEAD", image)
            files = sorted(p.relative_to(image).as_posix() for p in image.rglob("*") if p.is_file())
            self.assertEqual(files, iso.manifest_paths())
            for absent in ("hass/content/products.json", "hass/tests", "scripts/hass/live_selftest.sh", "hass/host.py"):
                self.assertFalse((image / absent).exists(), absent)
            iso.unseal_remove(image)

    def test_option_ranged_or_nonlocal_revisions_refuse_before_export(self):
        real, calls = subprocess.run, []
        def spy(argv, **kw): calls.append(argv); return real(argv, **kw)  # noqa: E704
        with mock.patch.object(iso.subprocess, "run", side_effect=spy):
            for rev in ("--remote=file:///nonexistent", "--output=/tmp/x", "-h", "HEAD:hass", "HEAD~1..HEAD",
                        "file:///nonexistent", "origin@{u}", "a" * 40, "no-such-local-ref", ""):
                with self.subTest(rev=rev), tempfile.TemporaryDirectory() as d:
                    with self.assertRaisesRegex(iso.Refused, "revision refused"): iso.export_image(rev, Path(d))
                    self.assertEqual(os.listdir(d), [])
        self.assertFalse([c for c in calls if "archive" in c or "fetch" in c])
        self.assertTrue(all(c[:4] == ["/usr/bin/git", "--no-replace-objects", "-c", "protocol.allow=never"]
                            for c in calls))

    def test_exported_bytes_are_the_commit_objects(self):
        with tempfile.TemporaryDirectory() as d:
            image = Path(d) / "image"; image.mkdir()
            iso.export_image("HEAD", image)
            for p in iso.manifest_paths():
                data = (image / p).read_bytes()
                want = subprocess.run(["git", "--no-replace-objects", "-C", str(REPO_ROOT), "rev-parse", f"HEAD:{p}"],
                                      capture_output=True, text=True, check=True).stdout.strip()
                self.assertEqual(iso.hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest(), want, p)
            iso.unseal_remove(image)

    def test_replacement_objects_or_grafts_refuse_and_never_change_the_bytes(self):
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        with tempfile.TemporaryDirectory() as d:
            store = Path(d) / "store"
            shutil.copytree(SCRIPT.parent, store / "scripts" / "hass", ignore=shutil.ignore_patterns("__pycache__"))
            for args in (["init", "-q", "--template=", str(store)], ["-C", str(store), "add", "-A"],
                         ["-C", str(store), "commit", "-q", "-m", "x"]):
                subprocess.run([*git, *args], check=True)
            def export(name):
                (Path(d) / name).mkdir(); iso.export_image("HEAD", Path(d) / name, root=store)
                return (Path(d) / name / "scripts/hass/isolated_demo.py").read_bytes()
            self.assertEqual(export("honest"), SCRIPT.read_bytes())
            real = subprocess.run([*git, "-C", str(store), "rev-parse", "HEAD:scripts/hass/isolated_demo.py"],
                                  capture_output=True, text=True, check=True).stdout.strip()
            other = subprocess.run([*git, "-C", str(store), "hash-object", "-w", "--stdin"], input="print('x')\n",
                                   capture_output=True, text=True, check=True).stdout.strip()
            subprocess.run([*git, "-C", str(store), "replace", real, other], check=True)
            self.assertIn(b"print('x')", subprocess.run([*git, "-C", str(store), "show", "HEAD:scripts/hass/"
                                                          "isolated_demo.py"], capture_output=True, check=True).stdout)
            with self.assertRaisesRegex(iso.Refused, "replacement objects"): export("replaced")
            with mock.patch.object(iso, "refuse_substitutes"):  # even past the check the bytes are the commit's own
                self.assertEqual(export("past-check"), SCRIPT.read_bytes())
            subprocess.run([*git, "-C", str(store), "replace", "-d", real], check=True, capture_output=True)
            (store / ".git" / "info").mkdir(exist_ok=True); (store / ".git" / "info" / "grafts").write_text("")
            with self.assertRaisesRegex(iso.Refused, "grafts"): export("grafted")
            for n in ("honest", "replaced", "past-check", "grafted"): iso.unseal_remove(Path(d) / n)

    def test_substituted_object_bytes_fail_their_id(self):
        oid = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD:scripts/hass/isolated_demo.py"],
                             capture_output=True, text=True, check=True).stdout.strip()
        for body, kind, reason in ((b"print('contained')\n", "blob", "does not match its id"),
                                   (SCRIPT.read_bytes(), "tree", "is not a tree")):
            store = f"{oid} blob {len(body)}\n".encode() + body + b"\n"
            with self.subTest(reason=reason), mock.patch.object(iso, "host_git", return_value=store):
                with self.assertRaisesRegex(iso.Refused, reason): iso.read_object(REPO_ROOT, oid, kind)
        with self.assertRaisesRegex(iso.Refused, "unreadable tree"): iso.tree_entries(b"100644 x\0short")

    def test_partial_clone_refuses(self):
        with tempfile.TemporaryDirectory() as d:
            for args in (["init", "-q", "--template=", d], ["-C", d, "commit", "-q", "--allow-empty", "-m", "x"],
                         ["-C", d, "config", "extensions.partialclone", "origin"]):
                subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], check=True)
            with self.assertRaisesRegex(iso.Refused, "partial clone"): iso.resolve_rev("HEAD", Path(d))

    def test_denied_or_malformed_manifest_entries_refuse(self):
        for entry in ("hass/content/products.json", "hass/tests/fixtures/x.json", "scripts/hass/live_selftest.sh",
                      "hass/clover/client.py", "hass/host.py", "scripts/hass/*.py", "../x", "/etc/passwd", "--x"):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as d:
                (Path(d) / iso.MANIFEST).write_text(f"scripts/hass/isolated_demo.py\n{entry}\n")
                with mock.patch.object(iso, "HERE", Path(d) / "isolated_demo.py"):
                    with self.assertRaisesRegex(iso.Refused, "manifest entry refused"): iso.manifest_paths()


@unittest.skipIf(SKIP, SKIP or "")
class RealGuestTests(unittest.TestCase):
    """Real bubblewrap guests from images built from HEAD (runtime, code, pinned verifier)."""
    @classmethod
    def setUpClass(cls):
        cls.base = Path(tempfile.mkdtemp(prefix="hass-isolated-test-"))
        cls.images, cls.digests = iso.build_images(cls.base, "HEAD")

    @classmethod
    def tearDownClass(cls):
        iso.unseal_remove(cls.base)

    def launch(self, steps=None, extra=(), **kw):
        return iso.launch(iso.to_argv(steps or iso.plan(self.images, SESSION, self.digests), extra, **kw))

    def test_honest_guest_is_contained(self):
        v = self.launch()
        self.assertEqual(v["verdict"], "contained", v)
        self.assertEqual((v["session"], v["digests"]), (SESSION, self.digests))
        self.assertEqual(set(v["checks"]), {"net", "unix", "env", "mounts", "caps", "devices", "paths", "images", "state", "start",
                                            "render"})

    def test_render_stack_gaps_go_red(self):
        """A runtime image without its fonts or without the headless shell (re-sealed, so every digest still matches)
        is refused by the render check: the honest pass above comes from the image's own render stack."""
        shell = next(p for p in (self.images["/usr"] / iso.rt.RENDER / "browsers").rglob("chrome-headless-shell")
                     if p.is_file()).relative_to(self.images["/usr"])
        for name, gone in {"no fonts": [Path("share/fonts")], "no headless shell": [shell]}.items():
            with self.subTest(case=name):
                image = self.base / f"runtime-{name.replace(' ', '-')}"
                shutil.copytree(self.images["/usr"], image)
                for p in [image, *image.rglob("*")]:
                    if p.is_dir(): os.chmod(p, 0o755)
                for g in gone:
                    if (image / g).is_dir(): shutil.rmtree(image / g)
                    else: (image / g).unlink()
                images, digests = {**self.images, "/usr": image}, {**self.digests, "/usr": iso.seal(image)}
                v = iso.launch(iso.to_argv(iso.plan(images, SESSION, digests)))
                self.assertEqual(v["verdict"], "refused", v)
                self.assertIn("page image", v["reason"])

    def test_preflight_end_to_end(self):
        v = iso.preflight("HEAD")
        self.assertEqual((v["verdict"], v["rev"], v["runtime"]), ("contained", "HEAD", iso.rt.RUNTIME_VERSION), v)
        self.assertEqual(v["commit"], iso.resolve_rev("HEAD"))
        self.assertRegex(v["commit"], r"^[0-9a-f]{40}$")

    def test_cross_wired_launches_go_red(self):
        honest = iso.plan(self.images, SESSION, self.digests)
        swap = lambda t, src: [("ro-bind", src, t) if s[:1] == ("ro-bind",) and s[2] == t else s for s in honest]  # noqa
        cases = {"shared network": dict(extra=("--share-net",), why="network device"),
                 "host directory": dict(extra=("--ro-bind", str(self.base), "/hostdir"), why="mount set"),
                 "extra device": dict(extra=("--dev-bind", "/dev/null", "/dev/kvm"), why="mount set"),
                 "leaked variable": dict(extra=("--setenv", "SSH_AUTH_SOCK", "/tmp/agent"), why="environment"),
                 "host /usr": dict(steps=swap("/usr", "/usr"), why="/usr has another source"),
                 "writable code image": dict(steps=[("bind",) + s[1:] if s[:1] == ("ro-bind",) and s[2] == "/code"
                                                    else s for s in honest], why="writable"),
                 "other image digest": dict(steps=iso.plan(self.images, SESSION, {**self.digests, "/code": "e" * 64}),
                                            why="/code image digest"),
                 "in-image verifier": dict(script="/code/scripts/hass/isolated_demo.py", why="not run from /verifier")}
        for name, c in cases.items():
            with self.subTest(case=name):
                v = self.launch(c.get("steps"), c.get("extra", ()), **({"script": c["script"]} if "script" in c else {}))
                self.assertEqual(v["verdict"], "refused", v)
                self.assertIn(c["why"], v["reason"])


if __name__ == "__main__":
    unittest.main()
