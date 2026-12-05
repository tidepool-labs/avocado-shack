"""AGE-880 tests: the state backup carries the skills' private append-only records (item-intake.jsonl, maker-sources.jsonl).

Contract: a state folder holding these 0600 records backs up, verifies and restores byte for byte, and a backup listing
them (as the installed runtime's backup already does) verifies, so a release's self-test accepts the backup taken before
the switch. Believable bug: a skill starts writing a new record beside the stores, the backup refuses the whole state
folder as an unknown entry, and the next release rolls back on backup-verify. Corrupt new-format backups still fail.
Fixture setup of test_statebackup (throwaway repo and state dir under the test's temp dir; no live state).
"""

import hashlib, json, os  # noqa: E401

from hass import statebackup
from hass.tests.test_statebackup import BackupTestCase

INTAKE, MAKERS = statebackup.RECORDS
ROWS = {INTAKE: b'{"code":"k1","name":"kumquat"}\n', MAKERS: b'{"draft":"d1","source":"label"}\n'}

class RecordBackupTests(BackupTestCase):
    def put(self, name, mode=0o600):
        statebackup._write_new(path := self.repo.state / name, ROWS[name])
        os.chmod(path, mode)
        return path

    def test_records_back_up_verify_and_restore_byte_for_byte(self):
        self.apply("kumquat desc")
        for name in ROWS: self.put(name)
        backup = self.backup()
        listed = self.files(backup)
        for name, data in ROWS.items():
            self.assertEqual(listed[name], hashlib.sha256(data).hexdigest())
        self.assertEqual(statebackup.verify(str(backup))["result"], "ok")
        new = self.tmp / "restored"
        self.assertEqual(statebackup.restore(str(backup), str(new), str(self.drill_wt))["result"], "ok")
        for name, data in ROWS.items():
            self.assertEqual(((new / name).read_bytes(), (new / name).stat().st_mode & 0o777), (data, 0o600))

    def test_backup_made_by_the_installed_runtime_verifies(self):
        """The installed runtime lists item-intake.jsonl in an otherwise unchanged schemaVersion 1 manifest."""
        self.apply("kumquat desc")
        self.put(INTAKE)
        backup = self.backup()
        doc = json.loads((backup / statebackup.MANIFEST).read_text("utf-8"))
        self.assertEqual((doc["schemaVersion"], INTAKE in doc["files"], MAKERS in doc["files"]), (1, True, False))
        self.assertEqual(statebackup.verify(str(backup))["result"], "ok")

    def test_damaged_or_unlisted_record_is_still_corrupt(self):
        self.apply("kumquat desc")
        self.put(INTAKE)
        backup = self.backup()
        (backup / INTAKE).write_bytes(b'{"code":"k2"}\n')
        self.assertEqual(statebackup.verify(str(backup)), {"result": "corrupt", "problems": [f"hash mismatch: {INTAKE}"]})
        statebackup._write_new(backup / MAKERS, ROWS[MAKERS])  # present but not in the manifest
        self.assertIn(f"unlisted: {MAKERS}", statebackup.verify(str(backup))["problems"])

    def test_loose_mode_and_lookalikes_are_refused(self):
        self.apply("kumquat desc")
        cases = [(INTAKE, 0o644, f"mode: {INTAKE}"), (MAKERS, 0o640, f"mode: {MAKERS}")]
        for name, mode, problem in cases:
            with self.subTest(name):
                path = self.put(name, mode)
                got = statebackup.create(str(self.repo.state), str(self.bk))
                self.assertEqual((got["result"], got["problems"], os.listdir(self.bk)), ("refused", [problem], []))
                path.unlink()
        for name in (f"{INTAKE}.bak", "item-intake.json", f"drafts/{INTAKE}"):
            with self.subTest(name):
                (self.repo.state / "drafts").mkdir(mode=0o700, exist_ok=True)
                statebackup._write_new(path := self.repo.state / name, b"x")
                got = statebackup.create(str(self.repo.state), str(self.bk))
                self.assertEqual((got["result"], got["problems"]), ("refused", [f"unknown entry: {name}"]))
                path.unlink()

    def test_symlinked_record_is_refused_and_target_untouched(self):
        self.apply("kumquat desc")
        statebackup._write_new(aside := self.tmp / "intake-aside.jsonl", ROWS[INTAKE])
        (self.repo.state / INTAKE).symlink_to(aside)
        got = statebackup.create(str(self.repo.state), str(self.bk))
        self.assertEqual((got["result"], got["problems"]), ("refused", [f"symlink: {INTAKE}"]))
        self.assertEqual((aside.read_bytes(), os.listdir(self.bk)), (ROWS[INTAKE], []))
