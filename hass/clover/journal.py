"""Private, merchant-bound write journal; flock serializes offer/apply/recovery across processes."""
import fcntl
import json
import os
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from hass.clover.cache import CacheUnsafe, _private_dir, _private_file

class Journal:
    def __init__(self, state, config):
        self.path = Path(state) / "clover" / "journal.sqlite3"
        self.identity = json.dumps([config.environment, config.merchant_id])
        self.control_paths: tuple = ()   # CL2a-1: other components' control files; the till's gate folder is never theirs

    @contextmanager
    def locked(self):
        _private_dir(self.path.parent, True)
        lock = self.path.with_suffix(".lock")
        _private_file(lock, True)
        try:
            fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
        except OSError:
            raise CacheUnsafe("file") from None
        with os.fdopen(fd, "r+b") as guard:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise CacheUnsafe("file")
            fcntl.flock(guard, fcntl.LOCK_EX)
            _private_file(self.path, True)
            db = sqlite3.connect(self.path, isolation_level=None)
            db.row_factory = sqlite3.Row
            try:
                db.executescript("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT);"
                                 "CREATE TABLE IF NOT EXISTS changes(code TEXT PRIMARY KEY, draft TEXT, sender TEXT, chat TEXT,"
                                 "expires REAL, status TEXT, day TEXT, result TEXT);"
                                 "CREATE TABLE IF NOT EXISTS batch_rows(code TEXT, n INTEGER, status TEXT, why TEXT, PRIMARY KEY(code,n));")
                db.execute("INSERT OR IGNORE INTO meta VALUES('identity',?)", (self.identity,))
                if db.execute("SELECT v FROM meta WHERE k='identity'").fetchone()[0] != self.identity:
                    raise ValueError("journal identity")
                yield db
            finally:
                db.close()

    @contextmanager
    def reading(self):
        """The EXISTING journal opened read-only for a receipt lookup: nothing created, initialised or changed. The folder, lock and
        journal must already exist, be this user's and private; the journal must already carry exactly this till's identity (an
        unbound, foreign or damaged journal raises ValueError/CacheUnsafe/sqlite3.Error - never adopted). A shared lock keeps a
        concurrent apply from being read half-way."""
        if not _private_dir(self.path.parent, False):
            raise CacheUnsafe("folder")
        lock = self.path.with_suffix(".lock")
        for path in (lock, self.path):
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise CacheUnsafe("file")
        fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
        with os.fdopen(fd, "rb") as guard:
            fcntl.flock(guard, fcntl.LOCK_SH)
            db = sqlite3.connect(f"file:{quote(str(self.path))}?mode=ro", uri=True, isolation_level=None)
            db.row_factory = sqlite3.Row
            try:
                row = db.execute("SELECT v FROM meta WHERE k='identity'").fetchone()
                if row is None or row[0] != self.identity:
                    raise ValueError("journal identity")
                yield db
            finally:
                db.close()

    @staticmethod
    def used(db, day):
        """Till changes that count for `day`: attempted ones, failed or unclear too, never an undo. A list (batch.py) counts its rows."""
        mine = "day=? AND json_extract(draft,'$.undo_of') IS NULL AND json_extract(draft,'$.kind')"
        return db.execute(f"SELECT (SELECT count(*) FROM changes WHERE {mine} IS NOT 'batch') + (SELECT count(*) FROM batch_rows WHERE status IN"
                          f" ('sent','done','wrong') AND code IN (SELECT code FROM changes WHERE {mine}='batch'))", (day, day)).fetchone()[0]

    @staticmethod
    def settle(db, code, status, result=None):
        db.execute("UPDATE changes SET status=?,result=? WHERE code=?", (status, json.dumps(result), code))
