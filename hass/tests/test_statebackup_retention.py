"""H20: a bad or overlapping create must never displace a working recovery point.

The timer, release installer and manual CLI share create. Exercise the unit's arguments on a
tiny synthetic Git history, database and photo store. No systemd, live paths or external links.
"""
import contextlib
from datetime import datetime, timedelta, timezone
import errno
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
import unittest
from unittest import mock

from hass import editor, media, statebackup as backup
from hass.skills.openreq import OpenRequests
from hass.tests.test_deploy_units import parse
from hass.tests.test_editor import git
from hass.tests.test_media import JPEG

START = datetime(2026, 10, 28, 10, 30, 0, 123456, tzinfo=timezone.utc)
TIMER = "hass-backup.timer"


def when(day):
    return START + timedelta(days=day)


def contents(path):
    """Keep the evidence independent of list/verify. Include modes and never read through links."""
    mode = path.lstat().st_mode
    if stat.S_ISDIR(mode): return mode, {p.name: contents(p) for p in path.iterdir()}
    if stat.S_ISREG(mode): return mode, hashlib.sha256(path.read_bytes()).digest()
    return mode, os.readlink(path) if stat.S_ISLNK(mode) else None


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state, self.out, self.photos = (self.tmp / n for n in ("state", "copies", "photos"))
        for directory in self.state, self.out, self.photos: directory.mkdir(mode=0o700)
        top, self.writer, self.drill = (self.tmp / n for n in ("repo", "writer", "drill"))
        git(self.tmp, "init", "-q", "-b", "main", str(top))
        (top / "hass/content").mkdir(parents=True)
        (top / "hass/content/example").write_text("fixture")
        (top / "hass/sitegen.py").write_text(
            "from pathlib import Path\nassert Path('hass/content/example').read_text() == 'fixture'\n")
        git(top, "add", "hass")
        git(top, "-c", "user.name=hass-test", "-c", "user.email=test@example.invalid", "commit", "-qs", "-m", "fixture")
        for wt in self.writer, self.drill:
            git(top, "worktree", "add", "-q", "-b", f"hass/{wt.name}", str(wt))
        self.head = git(self.writer, "rev-parse", "HEAD")
        editor._write_json(self.state / backup.CONFIG, {"worktree": str(self.writer),
                           "settings": {"npp": True, "mediaRoot": str(self.photos)}})
        self.photo = media.store_original(self.photos, JPEG, received_at=START.isoformat(), source="fixture")["sha256"]
        with contextlib.closing(sqlite3.connect(self.state / backup.DB)) as db, db:
            db.row_factory = sqlite3.Row
            req = OpenRequests(db).put("fixture", "first", START, texts=[], attachments=[self.photo])
            db.execute("CREATE TABLE npp_jobs(job_id, photo_sha, open_request_id, closed_at)")
            db.execute("INSERT INTO npp_jobs VALUES ('fixture', ?, ?, NULL)", (self.photo, req))
        (self.state / backup.DB).chmod(0o600)

    def path(self, day):
        return self.out / when(day).strftime("hass-state-%Y%m%dT%H%M%SZ")

    def seed(self, count=30):
        """One real full backup, independent historical copies with their matching UTC manifests."""
        made = backup.create(self.state, self.out, now=START)
        self.assertEqual((made["result"], made["backup"]), ("ok", str(self.path(0))))
        for day in range(1, count):
            shutil.copytree(self.path(0), self.path(day))
            self.edit(day, createdAt=when(day).isoformat())

    def edit(self, day, **fields):
        path = self.path(day) / backup.MANIFEST
        doc = json.loads(path.read_bytes())
        path.write_text(json.dumps({**doc, **fields}, indent=2, sort_keys=True))

    def service(self, day, trigger=TIMER):
        command = parse("hass-backup.service")["Service"]["ExecStart"].split()
        self.assertTrue(command[2].endswith("/hass/statebackup.py"))
        args = command[3:]
        self.assertEqual(args, ["create", "--state", "%h/.local/state/hass/state", "--out", "%h/.local/state/hass/backups"])
        args[2], args[4] = str(self.state), str(self.out)
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"TRIGGER_UNIT": trigger or ""}), contextlib.redirect_stdout(buf), \
                mock.patch.object(backup, "datetime", wraps=datetime) as clock:
            if trigger is None: os.environ.pop("TRIGGER_UNIT")
            clock.now.return_value = when(day)
            code = backup.main(args)
        [line] = buf.getvalue().splitlines()
        self.assertNotIn(self.photo, line)
        return code, json.loads(line)

    def test_timer_keeps_newest_30_by_utc_and_both_ends_restore_independently(self):
        self.seed(32)
        os.utime(self.path(0), (2100000000, 2100000000))
        os.utime(self.path(3), (1, 1))
        retained = {d: contents(self.path(d)) for d in range(3, 32)}
        source = contents(self.state), contents(self.photos)
        code, result = self.service(32)
        self.assertEqual((code, result["result"]), (0, "ok"), result)
        self.assertEqual((result["kept"], result["removed"], result["protected"]), (30, 3, 0))
        self.assertEqual(set(self.out.iterdir()), {self.path(d) for d in range(3, 33)})
        self.assertEqual({d: contents(self.path(d)) for d in retained}, retained)
        for day in (3, 32):
            state, photos, site = (self.tmp / f"{name}-{day}" for name in ("restored", "media", "site"))
            restored = backup.restore(self.path(day), state, self.drill, paused=True, now=when(33),
                                      media_into=photos, content_into=site)
            self.assertEqual((restored["result"], restored["paused"], restored["contentCheck"]), ("ok", True, "ok"))
            self.assertEqual(git(site, "rev-parse", "HEAD"), self.head)
            self.assertEqual(git(site, "remote"), "")
            self.assertEqual(contents(photos / "originals"), contents(self.photos / "originals"))
            config = json.loads((state / backup.CONFIG).read_bytes())
            self.assertEqual((config["worktree"], config["settings"]["mediaRoot"]), (str(self.drill), str(photos)))
            with contextlib.closing(sqlite3.connect(state / backup.DB)) as db:
                self.assertEqual(db.execute("SELECT photo_sha FROM npp_jobs").fetchall(), [(self.photo,)])
        self.assertEqual((contents(self.state), contents(self.photos)), source)

    def test_at_most_30_and_non_timer_creates_leave_every_copy_alone(self):
        self.seed(28)
        for day in (28, 29):
            code, result = self.service(day)
            self.assertEqual((code, result["kept"], result["removed"]), (0, day + 1, 0))
        for day, trigger in enumerate((None, "another.timer"), 30):
            code, result = self.service(day, trigger)
            self.assertEqual((code, result["result"]), (0, "ok"))
            self.assertNotIn("removed", result)
        with mock.patch.dict(os.environ, {"TRIGGER_UNIT": TIMER}):
            made = backup.create(self.state, self.out, now=when(32))
        self.assertEqual(made["result"], "ok")
        self.assertNotIn("removed", made)
        self.assertEqual(set(self.out.iterdir()), {self.path(d) for d in range(33)})

    def test_another_state_with_the_same_worktree_and_unsourced_copies_are_never_expired(self):
        self.seed(32)
        other = self.tmp / "another"
        shutil.copytree(self.state, other)
        before = {p: contents(p) for p in self.out.iterdir()}
        made = backup.create(other, self.out, now=when(32), nightly=True)
        self.assertEqual((made["result"], made["kept"], made["removed"], made["protected"]), ("ok", 1, 0, 32))
        self.assertEqual({p: contents(p) for p in before}, before)
        legacy = self.path(0) / backup.MANIFEST
        doc = json.loads(legacy.read_bytes())
        del doc["source"]
        legacy.write_text(json.dumps(doc))
        code, result = self.service(33)
        self.assertEqual((code, result["kept"], result["removed"], result["protected"]), (0, 30, 2, 2))
        self.assertTrue(self.path(0).exists() and self.path(32).exists())
        self.assertFalse(any(self.path(d).exists() for d in (1, 2)))

    def test_busy_exists_refusal_partial_and_publish_failure_do_not_expire(self):
        self.seed(31)
        before = contents(self.out)
        with editor._writer_lock(self.state) as held:
            self.assertTrue(held)
            self.assertEqual(self.service(31)[1]["result"], "busy")
        self.assertEqual(self.service(30)[1]["result"], "exists")
        with mock.patch.object(backup, "_bundle_holds", return_value=False):
            self.assertEqual(self.service(31)[1]["result"], "refused")
        for step in ("_snapshot", "_rename_noreplace"):
            with self.subTest(step=step), mock.patch.object(backup, step, side_effect=OSError(errno.EIO, "fixture")):
                self.assertEqual(self.service(31)[0], 1)
        with mock.patch.object(backup, "_copy", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.service(31)
        self.assertEqual(contents(self.out), before)

    def test_verify_fails_closed_on_damage_unreadable_or_incomplete_verdict(self):
        self.seed()
        before = {p: contents(p) for p in self.out.iterdir()}
        for day, answer in enumerate(({"result": "corrupt"}, {"result": "ok"}, None, OSError(errno.EIO, "fixture")), 30):
            with self.subTest(day=day), mock.patch.object(backup, "verify", side_effect=[answer]) as check:
                code, result = self.service(day)
                self.assertEqual((code, result["removed"]), (1, 0))
                check.assert_called_once_with(self.path(day))
        with mock.patch.object(os, "fsync", side_effect=OSError(errno.ENOSPC, "fixture")):
            self.assertEqual(self.service(34)[0], 1)
        self.assertEqual({p: contents(p) for p in before}, before)

    def test_nonzero_bundle_creation_is_failure_even_when_a_file_was_written(self):
        self.seed()
        before, real = contents(self.out), editor._git

        def interrupted(wt, *args):
            process = real(wt, *args)
            if "bundle" in args and "create" in args:
                self.assertEqual(process.returncode, 0)
                process.returncode = 1
            return process

        with mock.patch.object(editor, "_git", side_effect=interrupted):
            self.assertEqual(self.service(30)[1]["result"], "refused")
        self.assertEqual(contents(self.out), before)

    def test_zero_byte_snapshot_does_not_count_as_an_empty_healthy_database(self):
        self.seed()
        with mock.patch.object(backup, "_snapshot", side_effect=lambda src, dst: backup._write_new(dst, b"")):
            code, result = self.service(30)
        self.assertEqual((code, result["result"], result["removed"]), (1, "unverified", 0))
        self.assertEqual(set(self.out.iterdir()), {self.path(d) for d in range(31)})

    def test_replacement_or_damage_between_publish_and_verification_protects_history(self):
        self.seed()
        publish = backup._rename_noreplace
        for day, damage in enumerate(("substitution", "bytes", "manifest"), 30):
            def replace(src, dst):
                publish(src, dst)
                if damage == "substitution":
                    dst.rename(self.tmp / "original")
                    shutil.copytree(self.tmp / "original", dst)
                elif damage == "bytes": (dst / backup.DB).write_bytes(b"damaged")
                else: self.edit(day, createdAt=when(day).replace(microsecond=0).isoformat())
            with self.subTest(damage=damage), mock.patch.object(backup, "_rename_noreplace", side_effect=replace):
                code, result = self.service(day)
                self.assertEqual((code, result["removed"]), (1, 0))
        self.assertEqual(set(self.out.iterdir()), {self.path(d) for d in range(33)})

    def test_verify_alone_can_miss_an_absent_bundle_or_open_job_attachment(self):
        self.seed()
        with mock.patch.object(backup, "_head", return_value=None):
            self.assertEqual(self.service(30)[1]["result"], "unverified")
        with contextlib.closing(sqlite3.connect(self.state / backup.DB)) as db, db:
            db.execute("UPDATE open_requests SET attachments_json=?", (json.dumps([self.photo, "f" * 64]),))
        self.assertEqual(self.service(31)[1]["result"], "unverified")
        for day in (30, 31): self.assertEqual(backup.verify(self.path(day))["result"], "ok")
        self.assertEqual(set(self.out.iterdir()), {self.path(d) for d in range(32)})

    def test_another_state_cannot_publish_even_during_final_verification(self):
        self.seed()
        other = self.tmp / "another"
        shutil.copytree(self.state, other)
        verify = backup.verify
        attempts = []

        def overlap(path):
            if path == self.path(30):
                for nightly in (False, True):
                    attempts.append(backup.create(other, self.out, now=when(31), nightly=nightly))
            return verify(path)

        with mock.patch.object(backup, "verify", side_effect=overlap):
            self.assertEqual(self.service(30)[1]["removed"], 1)
        self.assertEqual(attempts, [{"result": "busy"}] * 2)
        self.assertFalse(self.path(31).exists())
        fd = os.open(self.out, os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.service(32)[1]["result"], "busy")
        finally: os.close(fd)

    def test_clock_rollback_and_verification_io_error_do_not_start_deletion(self):
        self.seed(32)
        self.assertEqual(self.service(-1)[1]["result"], "retention-failed")
        verify = backup.verify

        def fail_last(path):
            if path == self.path(-1): raise OSError(errno.EIO, "fixture")
            return verify(path)

        with mock.patch.object(backup, "verify", side_effect=fail_last):
            code, result = self.service(32)
            self.assertEqual((code, result["removed"]), (1, 0))
        self.assertEqual(set(self.out.iterdir()), {self.path(d) for d in range(-1, 33)})

    def test_after_verification_changes_to_retained_or_expiring_trees_abort_the_plan(self):
        self.seed(31)
        verify = backup.verify
        for day, change in enumerate(("keeper", "victim"), 31):
            def race(path):
                verdict = verify(path)
                if path == self.path(0):
                    if change == "keeper": (self.path(day) / backup.CONFIG).write_bytes(b"changed")
                    else: (path / "personal-note").write_bytes(b"keep")
                return verdict
            with self.subTest(change=change), mock.patch.object(backup, "verify", side_effect=race):
                code, result = self.service(day)
                self.assertEqual((code, result["removed"]), (1, 0))
        self.assertEqual((self.path(0) / "personal-note").read_bytes(), b"keep")
        self.assertEqual(set(self.out.iterdir()), {self.path(d) for d in range(33)})

    def test_linked_destination_or_ancestor_is_rejected_before_copy(self):
        self.seed()
        before = contents(self.out)
        link = self.tmp / "link"
        link.symlink_to(self.out, target_is_directory=True)
        for out in (link, link / ".." / "copies"):
            with self.assertRaises(editor.UnsafeState):
                backup.create(self.state, out, now=when(30), nightly=True)
        self.assertEqual(contents(self.out), before)

    def test_other_writer_and_linked_subtrees_are_spared_even_with_matching_bytes(self):
        self.seed(32)
        cfg = self.path(0) / backup.CONFIG
        cfg.write_text(json.dumps({**json.loads(cfg.read_bytes()), "worktree": str(self.drill)}))
        files = json.loads((self.path(0) / backup.MANIFEST).read_bytes())["files"]
        files[backup.CONFIG] = hashlib.sha256(cfg.read_bytes()).hexdigest()
        self.edit(0, files=files, worktree=str(self.drill))
        self.assertEqual(backup.verify(self.path(0))["result"], "ok")
        media_dir = self.path(1) / "media"
        media_dir.rename(self.tmp / "saved")
        media_dir.symlink_to(self.tmp / "saved", target_is_directory=True)
        protected = (self.path(0), self.path(1), self.tmp / "saved")
        before = [contents(p) for p in protected]
        code, result = self.service(32)
        self.assertEqual((code, result["removed"], result["protected"]), (0, 1, 2))
        self.assertFalse(self.path(2).exists())
        self.assertEqual([contents(p) for p in protected], before)

    def test_late_unlisted_file_survives_and_stops_further_expiry(self):
        self.seed(31)
        protected = {self.path(d): contents(self.path(d)) for d in range(1, 31)}
        late = self.path(0) / "appeared"
        unlink = os.unlink

        def arrival(name, *, dir_fd=None):
            if name == backup.MANIFEST and dir_fd is not None: late.write_bytes(b"keep")
            return unlink(name, dir_fd=dir_fd)

        with mock.patch.object(os, "unlink", side_effect=arrival):
            code, result = self.service(31)
        self.assertEqual((code, result["result"], result["step"]), (1, "retention-failed", "expiry"))
        self.assertEqual(late.read_bytes(), b"keep")
        self.assertEqual({p: contents(p) for p in protected}, protected)
        self.assertEqual(backup.verify(self.path(31))["result"], "ok")

    def test_ambiguous_old_or_newer_entries_are_neither_counted_nor_removed(self):
        self.seed(41)
        (self.path(0) / "audit").mkdir(mode=0o700)  # known name, unlisted empty directory
        (self.path(1) / "unknown").write_text("keep")
        self.edit(2, createdAt=when(1).isoformat())
        self.edit(3, futureFormat=True)
        (self.path(4) / backup.DB).chmod(0o640)
        (self.path(5) / backup.MANIFEST).unlink()
        (self.path(6) / backup.CONFIG).unlink()
        (self.path(6) / backup.CONFIG).symlink_to(self.state / backup.CONFIG)
        os.link(self.path(7) / backup.DB, self.tmp / "other-use")
        (self.path(38) / backup.DB).write_bytes(b"corrupt")
        (self.path(39) / backup.MANIFEST).write_text("{")
        bundle = self.path(40) / backup.BUNDLE
        bundle.write_bytes(bundle.read_bytes()[:-8])  # list-heads and a freshly matched hash are insufficient
        files = json.loads((self.path(40) / backup.MANIFEST).read_bytes())["files"]
        files[backup.BUNDLE] = hashlib.sha256(bundle.read_bytes()).hexdigest()
        self.edit(40, files=files)
        self.path(41).symlink_to(self.path(9), target_is_directory=True)
        self.path(42).write_text("ordinary file")
        self.path(43).mkdir(mode=0o700)
        os.mkfifo(self.path(43) / backup.MANIFEST, 0o600)
        for name in ("notes", "hass-state-20260230T120000Z", ".hass-state-20260201T000000Z.partial-42"):
            (self.out / name).mkdir(mode=0o700)
            (self.out / name / "keep").write_bytes(b"fixture")
        before = {p: contents(p) for p in self.out.iterdir() if p != self.path(8)}
        code, result = self.service(44)
        self.assertEqual((code, result["kept"], result["removed"]), (0, 30, 1))
        self.assertEqual({p: contents(p) for p in self.out.iterdir() if p != self.path(44)}, before)
