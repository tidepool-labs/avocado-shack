"""Private storage for an attended challenge, never a conversation outbox row.

Storage only: callers must hold the admission lock before the DB work, establish
post-commit interval evidence, and check the actual window again after blocking
work. No function here sends a message, grants permission, or retries a claim.
No schema or data is changed until the writer explicitly enqueues a card.
"""
import re
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import NamedTuple


class Binding(NamedTuple):
    generation: str
    code: str
    chat: str
    change_id: str
    draft_hash: str


_TABLE = '''CREATE TABLE IF NOT EXISTS held_challenges (
    id INTEGER PRIMARY KEY, generation TEXT NOT NULL UNIQUE,
    code TEXT NOT NULL, chat TEXT NOT NULL, change_id TEXT NOT NULL,
    draft_hash TEXT NOT NULL, challenge TEXT NOT NULL, created_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('held','claimed','delivered','invalid')),
    delivered_at TEXT)'''
_MATCH = 'id=? AND generation=? AND code=? AND chat=? AND change_id=? AND draft_hash=?'


@contextmanager
def _write(db):
    # Never commit a worker's open transaction or confuse a nested savepoint
    # release with a durable claim. Reject unsafe durability, don't change it.
    if db.in_transaction:
        raise ValueError('dedicated idle connection required')
    if (db.execute('PRAGMA synchronous').fetchone()[0] < 2 or
            db.execute('PRAGMA journal_mode').fetchone()[0] not in ('delete', 'truncate', 'persist', 'wal')):
        raise ValueError('durable journal required')
    db.execute('BEGIN IMMEDIATE')
    try:
        yield
        db.execute('COMMIT')
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise


def _instant(value):
    if value.utcoffset() is None:
        raise ValueError('host instant required')
    return value.isoformat()


def enqueue(db, binding, challenge, created_at):
    """Return the row id only after commit. Duplicate generation = error, never adoption."""
    if (not re.fullmatch('[0-9a-f]{32}', binding.generation) or not re.fullmatch('[0-9a-f]{32}', challenge)
            or challenge == binding.generation or not all(binding)):
        raise ValueError('invalid binding')
    with _write(db):
        db.execute(_TABLE)
        row = db.execute('INSERT INTO held_challenges(generation,code,chat,change_id,draft_hash,challenge,created_at,state) '
                         "VALUES (?,?,?,?,?,?,?,'held')", (*binding, challenge, _instant(created_at))).lastrowid
    return row


def pickup_row(db, row, binding):
    """Private sender read on its dedicated connection under the admission lock."""
    return db.execute(f'SELECT state, created_at, challenge FROM held_challenges WHERE {_MATCH}',
                      (row, *binding)).fetchone()


def claim(db, row, binding):
    """Burn the one send attempt. A committed but unacknowledged claim is NOT available again."""
    with _write(db):
        changed = db.execute(f"UPDATE held_challenges SET state='claimed' WHERE {_MATCH} AND state='held'",
                             (row, *binding)).rowcount
    return changed == 1


def record_delivery(db, row, binding, delivered_at):
    """For the guarded sender only, after confirmed handoff. Never overwrite a receipt."""
    with _write(db):
        changed = db.execute(f"UPDATE held_challenges SET state='delivered', delivered_at=? WHERE {_MATCH} AND state='claimed'",
                             (_instant(delivered_at), row, *binding)).rowcount
    return changed == 1


def delivered(db, row, binding):
    """Under the caller's admission lock, read committed evidence, not its WAL snapshot."""
    # An unfinished SELECT can pin a snapshot even when in_transaction is False.
    # Use the handle only to locate its main store; never commit/close its work.
    filename = next((r[2] for r in db.execute('PRAGMA database_list') if r[1] == 'main'), '')
    if not filename or not Path(filename).is_absolute():
        raise ValueError('file-backed store required')
    with closing(sqlite3.connect(Path(filename).as_uri() + '?mode=ro&cache=private', uri=True)) as fresh:
        found = fresh.execute(f"SELECT delivered_at FROM main.held_challenges WHERE {_MATCH} AND state='delivered'",
                              (row, *binding)).fetchone()
    return found[0] if found else None


def invalidate(db, row, binding):
    """A close leaves a terminal tombstone; even a previous receipt is no longer usable."""
    with _write(db):
        changed = db.execute(f"UPDATE held_challenges SET state='invalid' WHERE {_MATCH}", (row, *binding)).rowcount
    return changed == 1
