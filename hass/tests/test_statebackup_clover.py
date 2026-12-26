"""HASS-BACKUP-CLOVER-1: the state backup carries `clover/cache.sqlite3`; any other entry in clover/ is refused."""

import contextlib, json, os, sqlite3, tempfile, unittest  # noqa: E401
from pathlib import Path

from hass import conversation, editor, statebackup
from hass.clover import cache
from hass.tests.owner_dashboard_fixtures import NOW, item
from hass.tests.test_editor import git
from hass.tests.test_statebackup import BackupTestCase

REL = statebackup.CLOVER

class CloverBackupTests(BackupTestCase):
    def make(self):
        folder = self.repo.state / "clover"
        folder.mkdir(mode=0o700)
        with contextlib.closing(sqlite3.connect(self.repo.state / REL)) as db, db:
            db.execute("CREATE TABLE item (id TEXT, name TEXT)")
            db.executemany("INSERT INTO item VALUES (?, ?)", [("A1", "synthetic one"), ("B2", "synthetic two")])
        os.chmod(self.repo.state / REL, 0o600)
        return folder

    def rows(self, path):
        with contextlib.closing(sqlite3.connect(f"{Path(path).as_uri()}?mode=ro", uri=True)) as db:
            return db.execute("SELECT id, name FROM item ORDER BY id").fetchall()

    def test_round_trip_keeps_rows_and_private_modes(self):
        self.make()
        backup = self.backup()
        self.assertIn(REL, self.files(backup))
        self.assertEqual((backup / "clover").stat().st_mode & 0o777, 0o700)
        self.assertEqual((backup / REL).stat().st_mode & 0o777, 0o600)
        self.assertEqual(statebackup.verify(str(backup))["result"], "ok")
        new = self.tmp / "restored"
        self.assertEqual(statebackup.restore(str(backup), str(new), str(self.drill_wt))["result"], "ok")
        self.assertEqual((new / "clover").stat().st_mode & 0o777, 0o700)
        self.assertEqual((new / REL).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.rows(new / REL), self.rows(self.repo.state / REL))
        self.assertEqual(self.rows(new / REL), [("A1", "synthetic one"), ("B2", "synthetic two")])

    def test_unknown_entries_in_clover_are_refused_by_name(self):
        folder = self.make()
        for name, how in (("notes.txt", lambda p: p.write_text("x")), ("cache.sqlite3-journal", lambda p: p.write_text("")),
                          ("link", lambda p: p.symlink_to(folder / "cache.sqlite3"))):
            with self.subTest(name=name):
                how(folder / name)
                made = statebackup.create(str(self.repo.state), str(self.bk))
                self.assertEqual(made["result"], "refused")
                kinds = "symlink" if name == "link" else "unknown entry"
                self.assertEqual(made["problems"], [f"{kinds}: clover/{name}"])
                (folder / name).unlink()
        self.assertEqual(statebackup.create(str(self.repo.state), str(self.bk))["result"], "ok")

    def test_clover_as_a_symlink_is_refused(self):
        (self.tmp / "elsewhere").mkdir()
        (self.repo.state / "clover").symlink_to(self.tmp / "elsewhere")
        self.assertEqual(statebackup.create(str(self.repo.state), str(self.bk))["problems"], ["symlink: clover"])

    def test_no_clover_folder_backs_up_as_before(self):
        backup = self.backup()
        self.assertFalse([rel for rel in self.files(backup) if rel.startswith("clover")])
        self.assertFalse((backup / "clover").exists())
        self.assertEqual(statebackup.verify(str(backup))["result"], "ok")


class ConsoleCopyBackupTests(unittest.TestCase):
    def test_copy_and_in_flight_temporary_file_are_not_backed_up_or_restored(self):
        """Believable bug caught: a derived copy makes the nightly scan refuse, leaks into a backup, or is restored."""
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state, wt, drill, bk = (tmp / name for name in ("state", "writer", "drill", "backups"))
        main = tmp / "main"
        (main / "hass/content").mkdir(parents=True)
        (main / "hass/content/test.txt").write_text("synthetic worktree\n")
        git(main, "init", "-q", "-b", "main")
        git(main, "add", "hass")
        git(main, "-c", "user.name=Hass Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "base")
        git(main, "worktree", "add", "-qb", "writer", str(wt))
        git(main, "worktree", "add", "-qb", "drill", str(drill))
        self.assertEqual(editor.init(state, wt)["result"], "ok")
        settings = {"ownerSenders": ["owner@example.invalid"], "ownerChat": "iMessage;-;owner@example.invalid", "approvalTtlSeconds": 900,
                    "console": {"on": True}}
        editor._write_json(state / "config.json", {"worktree": str(wt), "settings": settings})
        with contextlib.closing(sqlite3.connect(state / statebackup.DB)) as db:
            db.executescript(conversation.SCHEMA)
        bk.mkdir(mode=0o700)
        identity = cache.Identity("sandbox", "TESTTILL")
        cache.write_items(state, [item("A1", "Synthetic item")], NOW, identity)
        path = cache.console_path(state)
        path.parent.mkdir(mode=0o700)
        path.write_bytes(b"not the live cache")
        (path.parent / ".cache-pending").write_bytes(b"in flight")
        made = statebackup.create(state, bk, nightly=True)
        self.assertEqual(made["result"], "ok", made)
        backup = Path(made["backup"])
        self.assertIn(REL, json.loads((backup / statebackup.MANIFEST).read_text())["files"])
        self.assertFalse((backup / path.parent.name).exists())
        for operation in (statebackup.restore, statebackup.drill):
            new = tmp / (operation.__name__ + "-state")
            out = operation(backup, new, drill)
            self.assertEqual(out["result"], "ok", out)
            self.assertFalse(cache.console_path(new).parent.exists())
            self.assertIs(json.loads((new / "config.json").read_text())["settings"]["console"]["on"], False)
            self.assertEqual(cache.read(new, identity), cache.read(state, identity))
        self.assertTrue(path.exists())
