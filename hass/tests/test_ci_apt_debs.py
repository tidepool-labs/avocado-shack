"""CI set-up hands apt only intact, plain package files from the restored cache, and saves a new list only on main."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github/actions/test-env/apt-debs.sh"
ACTION = ROOT / ".github/actions/test-env/action.yml"
WORKFLOW = ROOT / ".github/workflows/check.yml"
ONE, TWO, THREE = "libone_1.0-1_amd64.deb", "fonts-two_1%3a0.7+b~1_all.deb", "libthree_2_amd64.deb"


def run(*args, run_id="77", attempt="2"):
    env = {**os.environ, "GITHUB_RUN_ID": run_id, "GITHUB_RUN_ATTEMPT": attempt}
    return subprocess.run(["bash", str(SCRIPT), *map(str, args)], capture_output=True, text=True, timeout=60, env=env)


def sums(files):
    return "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items()))


def restored(folder, files):
    """A cache folder as an earlier `keep` saved it: the files and their SHA256SUMS."""
    folder.mkdir()
    for name, data in files.items():
        (folder / name).write_bytes(data)
    (folder / "SHA256SUMS").write_text(sums(files), encoding="utf-8")


def key_of(files):
    return hashlib.sha256("".join(f"{name} {len(data)}\n" for name, data in sorted(files.items())).encode()).hexdigest()


def content(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir()}


class AptPackageFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cache, self.archives = self.tmp / "cache", self.tmp / "archives"
        self.archives.mkdir()

    def test_offer_copies_plain_package_files_and_never_replaces_apts_own(self):
        restored(self.cache, {ONE: b"restored one", TWO: b"restored two", "odd name_1_all.deb": b"a name apt never writes"})
        (self.cache / "notes.txt").write_bytes(b"not a package")
        outside = self.tmp / "outside"
        outside.write_bytes(b"a file outside the cache")
        (self.cache / "link_1_all.deb").symlink_to(outside)
        (self.cache / "folder_1_all.deb").mkdir()
        with (self.cache / "SHA256SUMS").open("a", encoding="utf-8") as listed:  # a checksum does not make a link a file
            listed.write(sums({"link_1_all.deb": outside.read_bytes()}))
        (self.archives / ONE).write_bytes(b"apt's own")
        done = run("offer", self.cache, self.archives)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(content(self.archives), {ONE: b"apt's own", TWO: b"restored two"})
        self.assertEqual(Path(f"{self.cache}.offered").read_text(encoding="utf-8"), f"{TWO} 12\n")
        self.assertFalse(Path(f"{self.cache}.damaged").exists())
        for skipped in ("odd name_1_all.deb", "link_1_all.deb", "folder_1_all.deb"):
            self.assertIn(f"skipped {skipped} (not a plain package file)", done.stderr)

    def test_offer_withholds_a_file_that_is_not_the_one_saved(self):
        # apt hands a file of the right name and size to dpkg unread, so a damaged one would fail every job that got it.
        for case, damage in (("one byte differs, same size", lambda c: (c / TWO).write_bytes(b"restored twO")),
                             ("its line is missing from the list", lambda c: (c / "SHA256SUMS").write_text(sums({ONE: b"restored one"}))),
                             ("the list is missing", lambda c: (c / "SHA256SUMS").unlink())):
            with self.subTest(case), tempfile.TemporaryDirectory(dir=self.tmp) as tmp:
                cache, archives = Path(tmp, "cache"), Path(tmp, "archives")
                restored(cache, {ONE: b"restored one", TWO: b"restored two"})
                damage(cache)
                done = run("offer", cache, archives)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertNotIn(TWO, content(archives))
                self.assertIn(f"skipped {TWO} (its checksum is not the one saved with it)", done.stderr)
                self.assertTrue(Path(f"{cache}.damaged").exists())
                # apt then downloads the withheld file; the clean list must not be saved under the damaged entry's key
                (archives / ONE).write_bytes(b"restored one")
                (archives / TWO).write_bytes(b"restored two")
                kept = run("keep", cache, archives)
                both = {ONE: b"restored one", TWO: b"restored two"}
                self.assertEqual(kept.stdout.splitlines(), [f"key={key_of(both)}-77-2", "changed=true"])
                self.assertEqual(content(cache), {**both, "SHA256SUMS": sums(both).encode()})

    def test_nothing_restored_is_not_an_error_and_touches_nothing(self):
        done = run("offer", self.tmp / "never-restored", self.archives)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("apt downloads as before", done.stdout)
        self.assertEqual(list(self.archives.iterdir()), [])

    def test_keep_asks_for_a_save_only_when_apt_ended_with_another_list(self):
        newer = TWO.replace("0.7", "0.8")
        for case, after_apt, changed in (
                ("apt used exactly what it was handed", {ONE: b"1111", TWO: b"222222"}, "false"),
                ("apt downloaded one more file", {ONE: b"1111", TWO: b"222222", THREE: b"33"}, "true"),
                ("apt dropped a version it can no longer download", {TWO: b"222222"}, "true"),
                ("a new version of the same size", {ONE: b"1111", newer: b"222222"}, "true"),
                ("the same name with another size", {ONE: b"1111", TWO: b"22222"}, "true"),
                ("nothing in apt's folder: nothing to save", {}, "false")):
            with self.subTest(case), tempfile.TemporaryDirectory(dir=self.tmp) as tmp:
                cache, archives = Path(tmp, "cache"), Path(tmp, "archives")
                restored(cache, {ONE: b"1111", TWO: b"222222"})
                self.assertEqual(run("offer", cache, archives).returncode, 0)
                self.assertEqual(content(archives), {ONE: b"1111", TWO: b"222222"})
                for path in archives.iterdir():
                    path.unlink()
                for name, data in after_apt.items():
                    (archives / name).write_bytes(data)
                (archives / "lock").write_bytes(b"")
                (archives / "partial").mkdir()
                done = run("keep", cache, archives)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(done.stdout.splitlines(), [f"key={key_of(after_apt)}", f"changed={changed}"])
                self.assertEqual(content(cache), {**after_apt, "SHA256SUMS": sums(after_apt).encode()})

    def test_what_one_job_keeps_the_next_job_hands_over(self):
        files = {ONE: b"downloaded one", TWO: b"downloaded two"}
        for name, data in files.items():
            (self.archives / name).write_bytes(data)
        first = run("keep", self.cache, self.archives)  # no earlier cache: nothing was handed over
        self.assertEqual(first.stdout.splitlines(), [f"key={key_of(files)}", "changed=true"])
        next_job = self.tmp / "next-job-archives"
        done = run("offer", self.cache, next_job)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(content(next_job), files)
        self.assertEqual(run("keep", self.cache, next_job).stdout.splitlines(), [f"key={key_of(files)}", "changed=false"])

    def test_bad_calls_are_refused_and_keep_never_empties_apts_own_folder(self):
        for args in ((), ("offer",), ("wipe", self.cache)):
            with self.subTest(args=args):
                done = run(*args)
                self.assertEqual(done.returncode, 2)
                self.assertIn("usage:", done.stderr)
        (self.archives / ONE).write_bytes(b"apt's own")
        done = run("keep", self.archives, self.archives)
        self.assertEqual(done.returncode, 2)
        self.assertEqual(content(self.archives), {ONE: b"apt's own"})

    def test_only_a_run_on_main_writes_the_cache_later_jobs_install_from(self):
        # Later jobs install the cached files as root, so the one step that writes the cache must stay tied to main.
        # `actions/cache@` (restore plus save in one) would save from every job that uses it.
        saving = re.compile(r"uses:\s*actions/cache(?:/save)?@")
        self.assertNotRegex(ACTION.read_text(encoding="utf-8"), saving)
        steps = [step for step in re.split(r"(?m)^      - ", WORKFLOW.read_text(encoding="utf-8")) if saving.search(step)]
        self.assertEqual(len(steps), 1)
        condition = re.search(r"(?m)^        if: (.+)$", steps[0])
        if condition is None:
            self.fail("the step that saves the cache has no condition")
        self.assertTrue(condition[1].startswith("github.ref == 'refs/heads/main' && github.event_name != 'pull_request' && "))
        self.assertNotIn("||", condition[1])


if __name__ == "__main__":
    unittest.main()
