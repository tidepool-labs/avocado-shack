"""The console's disposable copy of the till cache. Only sync publishes it."""
import fcntl
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from hass import conversation
from hass.clover import cache


def prepare(state):
    """Keep this folder across replacements and while off, so the server's read rule stays valid."""
    folder = cache.console_path(state).parent
    folder.mkdir(mode=0o700, exist_ok=True)
    cache._private_dir(folder, create=False)
    return folder


def enabled(state):
    try:
        data = conversation._config_bytes(state)
        block = json.loads(data.decode("utf-8")).get("settings", {}).get("console") if data is not None else None
    except (conversation.ConfigError, OSError, ValueError, AttributeError, RecursionError):
        return False
    return isinstance(block, dict) and block.get("on") is True


def _progress(status, remaining, total):
    # SQLite's backup API retries a busy source by default. This copy must not wait for one.
    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        raise sqlite3.OperationalError("busy")


def _publish(state, path):
    source = cache._open_read(state, timeout=0)
    if source is None:
        raise FileNotFoundError()
    with closing(source):
        fd, name = tempfile.mkstemp(prefix=".cache-", dir=path.parent)
        temp = Path(name)
        try:
            os.close(fd)
            with closing(sqlite3.connect(temp, timeout=0)) as dest:
                source.backup(dest, progress=_progress)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _alone(state, path, wrote):
    """What is done with the lock on the folder: only syncs use it. The state writer, the backup and the console never take it."""
    folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for left in path.parent.glob(".cache-*"):   # of a copy that broke off; nobody else is making one now
            left.unlink(missing_ok=True)
        try:
            if wrote and enabled(state):
                _publish(state, path)
        finally:
            if not enabled(state):
                path.unlink(missing_ok=True)
    finally:
        os.close(folder)


def refresh(state, *, wrote):
    """A new copy after the live cache was written (`wrote`), or none while the console is off. `off` doesn't wait for a sync that is under way, and two syncs can overlap:
    so everything is decided under the lock, and whoever let it go, or didn't get it, looks once more. When somebody else has it by then, that one looks after him."""
    path = cache.console_path(state)
    if enabled(state):
        if not wrote:
            return
        prepare(state)
    elif not cache._private_dir(path.parent, create=False):
        return
    try:
        _alone(state, path, wrote)
    finally:
        while not enabled(state) and path.exists():
            try:
                _alone(state, path, False)
            except BlockingIOError:
                break
