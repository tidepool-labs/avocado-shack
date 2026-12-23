"""CL2a-1 (part of #679; design ASTRA-CLOVER-GATE-1): one owner yes = one admission, only inside an attended session that the
writer's own FENCE opened; the emergency STOP is never cleared by code. Carries #691 (one yes = one admission) and #693.

Two markers in a private folder `<state>/clover/gate/` (nothing else may live there):
  STOP   the emergency stop. The attended operator asserts it (`cli.py session stop`, lock-free, create-only). No code here or
         anywhere in the till path clears, replaces, renames or truncates it; clearing an old STOP is a by-hand attended step
         outside a session (MONDAY-PLAN section C), never a command.
  FENCE  the writer's own marker: present between sessions, removed only by a proved `session open`, put back by `close`
         (first lock-free, then again under the journal lock) and by any failed opening.
Either marker vetoes every admission and every write; both absent is necessary, never authority by itself. A marker is
"absent" only when its leaf is confirmed missing in valid storage: the folder reached from '/' with no symlink on the way,
this user's, mode exactly 0700, on a writable mount, holding only STOP/FENCE, and not the folder of another control file
(journal.control_paths: the site's STOP/FENCE/admission); a marker must be a single-link private regular file. Anything else
- an error, a link, a stray entry, a wrong owner or mode - is unknown, and unknown closes.

Opening (attended operator only; all under the journal lock, so no admission runs meanwhile): FENCE present at entry (missing =
fault: run `close` first), STOP absent; a fresh generation journalled as `opening` (authorizes nothing); fresh check; FENCE
unlinked + folder synced; fresh check; `open` committed, still unproved; fresh check; `proved` committed (the final durable
commit); fresh check AFTER it; only then THIS process holds live authority, in memory (CL2a-S, 699-R2A). Journal rows are
evidence, never authority: no other process, restarted worker, fork or later CLI adopts them - a new process starts closed.
A fresh check = this generation, FENCE as expected, then STOP absent (read last of the storage reads), then a new clock sample
not behind the previous one and strictly before the session end, and the monotonic session bound (taken at entry, before any
blocking step) not reached. Any failure or interruption puts FENCE back and revokes the row; if FENCE cannot be shown back:
`fault`. A crash never completes an opening; nothing in the worker opens, extends, repoints or resurrects a session.
Only the generation-released foreground child can open a live session (sender_ready()); the same gate applies at
admission and every write. A journal row never grants another process write authority.

At an owner's `yes CODE` the live engine (ApplyEngine with attended=True) admits it under the journal lock (session open, both
markers absent, settings equal the bound ones, no other unspent admission, the draft shown in THIS session); one row binds the
code to the sha256 of that exact stored draft (with the listing image's sha256 when given) for at most ADMISSION_SECONDS, never
past the session end; the write token is loaded once; the admission is spent before the first write; and immediately before
EVERY write's request bytes (after connection setup) `check` proves again: same generation, spent and unchanged draft, one
more of the draft's calls allowed (each recorded once), FENCE then STOP absent in valid storage, not paused, and
last accepted sample <= now < min(expiry, session end) (equality refuses; a backward step refuses) and the monotonic bound
taken at admission ENTRY - before the journal reads, the token load and the admission write - not reached (nor this process's
session bound). An uncertain change is read back once, never resent.
"""
import hashlib
import json
import os
import secrets
import stat
import time

from hass.clover import drafts as d
from hass.clover.cache import _private_dir
from hass.clover.client import SessionEnded
from hass.clover.credential import load_write_token
from hass.clover.mapper import create_payload
from hass.clover.sku import is_hass_sku

LIVE_SENDER_READY = True   # CL2a-3: only the released foreground child can hold live authority
_SENDER = {}
MAX_SESSION_MINUTES = 120
ADMISSION_SECONDS = 120
ROW_SECONDS = 8   # each row of a list (batch.py): four paced calls, read, write, read back, list
MARKERS = ("STOP", "FENCE")
ENDED = "The till session is not open, so I can't change the till now. Nothing was changed."
BUSY = "Another till approval is still being processed, so nothing was changed."
MOVED = "The till settings changed since the session opened, so nothing was changed."
EARLIER = "That code was shown in an earlier till session, so nothing was changed. Ask for a fresh draft."
TESTITEM_ONLY = "The shared Clover key can only try one hidden TESTITEM at $1.23, without stock, category, or website changes."
TESTITEM_USED = "The shared-key TESTITEM trial was already attempted. Check the till, and don't send it again."
SCHEMA = ("CREATE TABLE IF NOT EXISTS admissions(code TEXT PRIMARY KEY, session TEXT NOT NULL, draft_sha TEXT NOT NULL,"
          " admitted_at REAL NOT NULL, expires REAL NOT NULL, state TEXT NOT NULL, legs INTEGER NOT NULL DEFAULT 0);"
          "CREATE UNIQUE INDEX IF NOT EXISTS one_unspent ON admissions(state) WHERE state='admitted';")


# ---- marker storage ------------------------------------------------------------------------------------------------------

def gate_dir(journal):
    return journal.path.parent / "gate"


def control_paths(release):
    """The site's own control files (host.json `release`): the gate folder may not be the folder of any of them."""
    if not isinstance(release, dict):
        return ()
    return tuple(v for k in ("stopFile", "fenceFile", "admitFile") if isinstance(v := release.get(k), str))


def _anchored(path):
    """fd of the folder `path`, every component opened from '/' with O_NOFOLLOW (a symlink anywhere on the way fails).
    AGE-1602: '/' and the folders above are held as O_PATH (walked, never read), so a sandboxed service - systemd
    PrivateTmp under AppArmor's unprivileged_userns, which denies reading root's folders - sees the same gate as the
    attended terminal. Only the gate folder itself is opened for reading."""
    parts = [p for p in str(path).split("/") if p]
    fd = os.open("/", (os.O_PATH if parts else os.O_RDONLY) | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for i, part in enumerate(parts):
            mode = os.O_RDONLY if i == len(parts) - 1 else os.O_PATH
            nxt = os.open(part, mode | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def _storage(journal, create=False):
    """fd of the valid gate folder, else OSError. Checked at every use (identity, owner, mode, mount, entries), never cached."""
    folder = gate_dir(journal)
    if not os.path.isabs(folder) or os.path.normpath(folder) != str(folder):
        raise OSError("gate-path")
    if create:
        _private_dir(folder.parent, True)
        try:
            os.mkdir(folder, 0o700)
        except FileExistsError:
            pass
    fd = _anchored(folder)
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
            raise OSError("gate-folder")
        if os.fstatvfs(fd).f_flag & os.ST_RDONLY:
            raise OSError("gate-read-only")
        if set(os.listdir(fd)) - set(MARKERS):
            raise OSError("gate-entry")
        for other in journal.control_paths:   # the site's STOP/FENCE/admission files must live elsewhere
            try:
                ost = os.stat(os.path.dirname(os.path.abspath(other)))
            except OSError:
                continue
            if (ost.st_dev, ost.st_ino) == (st.st_dev, st.st_ino):
                raise OSError("gate-alias")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _marker_ok(st):
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.getuid() and not stat.S_IMODE(st.st_mode) & 0o077


def marker(journal, name):
    """'present', 'absent' (leaf confirmed missing in valid storage) or None (unknown: closes exactly like 'present')."""
    try:
        fd = _storage(journal)
    except OSError:
        return None
    try:
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return "absent"
        return "present" if _marker_ok(st) else None
    except OSError:
        return None
    finally:
        os.close(fd)


def closed(journal):
    """True unless BOTH markers are confirmed absent. STOP is read LAST (699 RETURN item 1): a STOP asserted while the FENCE
    read blocks is still seen."""
    return marker(journal, "FENCE") != "absent" or marker(journal, "STOP") != "absent"


def gate_identity(journal):
    """[dev, inode] of the valid gate folder, or None. A session binds it at open: a swapped folder (empty, so it would read
    'absent' for both markers) is not that session's storage."""
    try:
        fd = _storage(journal)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        return [st.st_dev, st.st_ino]
    finally:
        os.close(fd)


def _clear(journal, sess):
    """Both markers confirmed absent in the very folder the session bound (its identity read before and after them)."""
    bound = sess.get("gate")
    return (bound is not None and gate_identity(journal) == bound and marker(journal, "FENCE") == "absent"
            and gate_identity(journal) == bound and marker(journal, "STOP") == "absent")   # STOP last: 699 RETURN item 1


# CL2a-S (699-R2A): live authority exists ONLY in the memory of the one process whose `open_session` finished every check,
# including the one after its final durable commit. Journal rows are evidence, never authority: no other process (a restarted
# worker, a fork, a later CLI) and no later opening adopts them. A new process always starts closed.
_AUTHORITY = {}


def _grant(row, mono_end):
    _AUTHORITY.clear()
    _AUTHORITY.update(id=row["id"], pid=os.getpid(), mono_end=mono_end)


def _drop():
    _AUTHORITY.clear()


def authorized(sess):
    """True only for the `open` + `proved` row whose opening ran in THIS process and passed its post-commit recheck, and only
    while the monotonic session bound (taken before any blocking opening step) has not passed. A row written by an opening
    that was interrupted, or by any other process, authorizes nothing."""
    held = _AUTHORITY.get("id")
    return (bool(sess) and sess.get("state") == "open" and sess.get("proved") is True and held is not None
            and sess.get("id") == held and _AUTHORITY.get("pid") == os.getpid() and time.monotonic() < _AUTHORITY["mono_end"])


def authority_bound():
    """The monotonic session end held by this process, or None (no authority here)."""
    return _AUTHORITY.get("mono_end") if _AUTHORITY.get("pid") == os.getpid() else None


def arm_sender(supervisor, end):
    """Called by the foreground child only, after the generation-bound release."""
    _SENDER.update(pid=os.getpid(), supervisor=supervisor, end=end)


def sender_ready():
    return (LIVE_SENDER_READY and _SENDER.get("pid") == os.getpid()
            and _SENDER.get("supervisor") == os.getppid())


def _put(journal, name):
    """Create-or-keep the marker (no-follow, private, single link); fsync it and its folder. True only when it is down.
    An existing marker is kept as it is: never replaced, renamed or truncated."""
    try:
        fd = _storage(journal, create=True)
    except OSError:
        return False
    try:
        f = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
        try:
            if not _marker_ok(os.fstat(f)):
                return False
            os.fsync(f)
        finally:
            os.close(f)
        os.fsync(fd)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def assert_stop(journal):
    """The emergency STOP (operator; lock-free, create-only). Reported from a fresh read, never assumed."""
    _put(journal, "STOP")
    state = marker(journal, "STOP")
    return {"result": "ok" if state == "present" else "fault", "stop": state or "unknown"}


def _lift_fence(journal):
    """Unlink ONLY the FENCE and sync its folder: the one physical opening step. True only when both finished."""
    try:
        fd = _storage(journal)
    except OSError:
        return False
    try:
        if not _marker_ok(os.stat("FENCE", dir_fd=fd, follow_symlinks=False)):
            return False
        os.unlink("FENCE", dir_fd=fd)
        os.fsync(fd)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


# ---- session -------------------------------------------------------------------------------------------------------------

def bound_settings(config):
    """The write settings a session binds: no token, only where it is and which file it is."""
    path = os.path.realpath(config.effective_write_token_file)
    st = os.stat(path)
    bound = {"environment": config.environment, "merchant": config.merchant_id, "writeTokenFile": path,
             "token": [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]}
    if config.single_key_testitem:
        bound["singleKeyTestitem"] = True
    return bound


def check_testitem(db, entry):
    """Check the values AND actual request, both at preview and after the owner's yes. The shared key may do exactly these
    things, once each: add the hidden TESTITEM, (AGE-2389, G 12-09) change that TESTITEM's price $1.23 -> $1.24 and undo
    it back to $1.23, and (AGE-2237) delete for good the very TESTITEM that create added."""
    if entry.get("kind") == "delete_item":
        return _check_testitem_delete(db, entry)
    if entry.get("kind") == "set_price":
        return _check_testitem_price(db, entry)
    if db.execute("SELECT 1 FROM meta WHERE k='singleKeyTestitemAttempt'").fetchone():
        raise d.DraftRefused(TESTITEM_USED)
    sku = entry.get("after", {}).get("sku")
    if (entry.get("kind") != "create_item" or entry.get("item_id") is not None or entry.get("undo_of") is not None
            or entry.get("site_ops") or "image_sha256" in entry or entry.get("label") != "TESTITEM"
            or not isinstance(sku, str) or not is_hass_sku(sku) or not sku.startswith("AS-GEN-TESTITEM-")
            or entry.get("after") != {"name": "TESTITEM", "sku": sku, "price": 123, "hidden": True}
            or entry.get("requests") != [{"method": "POST", "path": "/items", "json": create_payload("TESTITEM", 123, sku, True)}]):
        raise d.DraftRefused(TESTITEM_ONLY)


TESTITEM_DELETE_USED = "The shared-key TESTITEM delete was already attempted. Check the till, and don't send it again."
TESTITEM_DELETE_ONLY = "The shared Clover key can only delete the hidden TESTITEM that I added with it, once."


def _check_testitem_delete(db, entry):
    """AGE-2237: one single-item DELETE of the TESTITEM the shared key's own applied create added (its journalled item id
    and AS-GEN-TESTITEM- SKU), never anything else, attempted at most once (its own marker, set at spend)."""
    if db.execute("SELECT 1 FROM meta WHERE k='singleKeyTestitemDelete'").fetchone():
        raise d.DraftRefused(TESTITEM_DELETE_USED)
    item_id, sku = _testitem_made(db)
    if (not isinstance(item_id, str) or not item_id or not isinstance(sku, str) or not sku.startswith("AS-GEN-TESTITEM-")
            or entry.get("item_id") != item_id or entry.get("label") != "TESTITEM" or entry.get("undo_of") is not None
            or entry.get("site_ops") or "image_sha256" in entry or entry.get("after") != {"deleted": True}
            or (entry.get("before") or {}).get("sku") != sku
            or entry.get("requests") != [{"method": "DELETE", "path": f"/items/{item_id}", "json": None}]):
        raise d.DraftRefused(TESTITEM_DELETE_ONLY)


def _testitem_made(db):
    """(item id, SKU) of the one TESTITEM the shared key's own applied create added, or (None, None)."""
    made = db.execute("SELECT result FROM changes WHERE status='applied' AND json_extract(result,'$.kind')='create_item'"
                      " AND json_extract(result,'$.label')='TESTITEM'").fetchall()
    made = json.loads(made[0][0]) if len(made) == 1 else {}
    return made.get("result_item_id"), (made.get("after") or {}).get("sku")


TESTITEM_PRICE_USED = "The shared-key TESTITEM price test was already attempted. Check the till, and don't send it again."
TESTITEM_UNDO_USED = "The shared-key TESTITEM price undo was already attempted. Check the till, and don't send it again."
TESTITEM_PRICE_ONLY = ("The shared Clover key can only change the TESTITEM I added from $1.23 to $1.24, and undo that "
                       "back to $1.23, once each.")
TESTITEM_PRICES = (123, 124)  # AGE-2389 (G 12-09): the only price move, and its undo is the reverse


def testitem_marker(entry):
    """The meta key set at spend for a shared-key write: each allowed write is attempted at most once."""
    kind = entry.get("kind")
    if kind == "delete_item":
        return "singleKeyTestitemDelete"
    if kind == "set_price":
        return "singleKeyTestitemPriceUndo" if entry.get("undo_of") else "singleKeyTestitemPrice"
    return "singleKeyTestitemAttempt"


def _check_testitem_price(db, entry):
    """AGE-2389 (G 12-09, verbatim: "Yes: allow the price-change and undo test on TESTITEM only, then delete it"): the
    shared key's own TESTITEM (journalled item id + AS-GEN-TESTITEM- SKU) from $1.23 to $1.24, then the undo of exactly
    that applied change back to $1.23. Price only, one call each, each attempted at most once (own markers, set at spend)."""
    undo = entry.get("undo_of")
    if db.execute("SELECT 1 FROM meta WHERE k=?", (testitem_marker(entry),)).fetchone():
        raise d.DraftRefused(TESTITEM_UNDO_USED if undo else TESTITEM_PRICE_USED)
    item_id, sku = _testitem_made(db)
    old, new = TESTITEM_PRICES[::-1] if undo else TESTITEM_PRICES
    reverses = True
    if undo:  # the undo reverses exactly the applied $1.23 -> $1.24 change on this item
        done = db.execute("SELECT result FROM changes WHERE status='applied' AND json_extract(result,'$.kind')='set_price'"
                          " AND json_extract(result,'$.label')='TESTITEM' AND json_extract(result,'$.undo_of') IS NULL").fetchall()
        done = json.loads(done[0][0]) if len(done) == 1 else {}
        reverses = (done.get("change_id") == undo and done.get("result_item_id") == item_id
                    and done.get("after") == {"price": TESTITEM_PRICES[1]})
    if (not reverses or not isinstance(item_id, str) or not item_id or not isinstance(sku, str)
            or not sku.startswith("AS-GEN-TESTITEM-") or entry.get("item_id") != item_id or entry.get("label") != "TESTITEM"
            or entry.get("site_ops") or "image_sha256" in entry or entry.get("second_confirmation")
            or entry.get("before") != {"price": old} or entry.get("after") != {"price": new}
            or entry.get("requests") != [{"method": "POST", "path": f"/items/{item_id}", "json": {"price": new}}]):
        raise d.DraftRefused(TESTITEM_PRICE_ONLY)


def seconds(entry):
    """How long one yes lasts: a single change, or a list with time for each of its rows. Never past the session end."""
    return ADMISSION_SECONDS + ROW_SECONDS * len(entry.get("rows") or ())


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def session(db):
    row = db.execute("SELECT v FROM meta WHERE k='session'").fetchone()
    return json.loads(row[0]) if row else None


def _write_session(db, row):
    db.execute("INSERT OR REPLACE INTO meta VALUES('session',?)", (json.dumps(row),))   # autocommit, synchronous=FULL


def open_session(journal, config, minutes, clock):
    """Attended operator only. {'result': 'ok'|'refused'|'fault', ...}; never returns or stores the token; never touches STOP.
    The monotonic origin is taken first, before any blocking step; authority is granted to this process only after the
    recheck that follows the final durable commit."""
    mono_end = min(time.monotonic() + 60 * (minutes if type(minutes) is int else 0), _SENDER.get("end", float("inf")))
    if not sender_ready():
        return {"result": "refused", "reason": "practice-only"}
    if config.write_mode != "live" or not config.writes_allowed:
        return {"result": "refused", "reason": "not-live"}
    if type(minutes) is not int or not 1 <= minutes <= MAX_SESSION_MINUTES:
        return {"result": "refused", "reason": "minutes"}
    try:
        bound = bound_settings(config)
    except OSError:
        return {"result": "refused", "reason": "write-token-file"}
    with journal.locked() as db:
        db.executescript(SCHEMA)
        db.execute("PRAGMA synchronous=FULL")
        old, start = session(db), clock()
        if old and old.get("state") == "opening":
            return {"result": "refused", "reason": "unfinished-opening"}   # a crash mid-opening: `close` first
        if old and old.get("state") == "open" and start < old["until"]:
            return {"result": "refused", "reason": "session-open"}   # never extended or repointed: close it first
        gate = gate_identity(journal)
        if gate is None:
            return {"result": "refused", "reason": "gate-storage"}   # no valid gate folder (first time: run `close`)
        if marker(journal, "STOP") != "absent":
            return {"result": "refused", "reason": "stop-present"}
        if marker(journal, "FENCE") != "present":
            return {"result": "refused", "reason": "fence-not-present"}   # a fault: nothing fenced the till since last time
        row = {"id": secrets.token_hex(8), "state": "opening", "opened": start, "until": start + 60 * minutes,
               "settings": bound, "gate": gate}

        def fresh(fence, after):
            # 699 RETURN items 1+2: every blocking storage read first, then STOP, then the clock sample last.
            sess = session(db)
            if not sess or sess != row:
                return None, "not-this-session"
            if gate_identity(journal) != gate:
                return None, "gate-storage"
            if marker(journal, "FENCE") != fence or gate_identity(journal) != gate:
                return None, "fence"
            if marker(journal, "STOP") != "absent":
                return None, "stopped"
            now = clock()
            if not after <= now:
                return None, "clock"   # unknown or regressing time closes
            if not now < row["until"] or not time.monotonic() < mono_end:
                return None, "session-end"
            return now, None

        def fail(reason):
            _drop()
            fenced = _put(journal, "FENCE")
            _write_session(db, {**row, "state": "revoked", "until": min(row["until"], clock())})
            fenced = fenced and marker(journal, "FENCE") == "present"
            return {"result": "refused" if fenced else "fault", "reason": reason, "fence": "present" if fenced else "unknown"}

        try:
            _write_session(db, row)
            now, why = fresh("present", start)          # 1. prepared behind FENCE
            if why:
                return fail(why)
            if not _lift_fence(journal):
                return fail("fence")
            now, why = fresh("absent", now)             # 2. FENCE unlinked and its folder synced
            if why:
                return fail(why)
            row = {**row, "state": "open", "proved": False}
            _write_session(db, row)                     # durable, but authorizes nothing yet (not `proved`)
            now, why = fresh("absent", now)             # 3. the open row is durable
            if why:
                return fail(why)
            row = {**row, "proved": True}
            _write_session(db, row)                     # the final durable commit
            now, why = fresh("absent", now)             # 4. 699-R2 item 1: rechecked AFTER that commit
            if why:
                return fail(why)
            _grant(row, mono_end)                       # nothing blocks between that check and this in-memory grant
        except BaseException:
            fail("interrupted")                         # an interruption never leaves a usable opening
            raise
    return {"result": "ok", "session": row["id"], "until": row["until"]}


def close_session(journal, clock):
    """Attended operator (or anyone at the shop): FENCE first, lock-free - the next write's pre-byte check sees it at once,
    even mid-change - then, under the journal lock, FENCE again, the session closed, unspent admissions revoked, closure read
    back. When FENCE cannot be put down at once it does NOT wait on the journal lock (an in-flight change may hold it): it
    asserts STOP and reports `fault`; CL2a-2's sender veto is what ends such a change."""
    _drop()   # this process's authority ends first, before any storage step
    if not _put(journal, "FENCE"):
        stop = assert_stop(journal)["stop"]
        return {"result": "fault", "fence": marker(journal, "FENCE") or "unknown", "stop": stop}
    with journal.locked() as db:
        db.executescript(SCHEMA)
        fenced = _put(journal, "FENCE")
        old, now = session(db), clock()
        if old and old.get("state") != "closed":
            _write_session(db, {**old, "state": "closed", "until": min(old["until"], now)})
        db.execute("UPDATE admissions SET state='revoked' WHERE state='admitted'")
        sess = session(db)
        done = fenced and marker(journal, "FENCE") == "present" and (sess is None or sess["state"] == "closed")
    return {"result": "ok" if done else "fault", "fence": marker(journal, "FENCE") or "unknown",
            "stop": marker(journal, "STOP") or "unknown"}


def _evident(journal, sess):
    """The chat worker's view (journal evidence, never authority): a proved open row whose bound gate shows both markers
    absent. Enough to prepare a draft in that session; only the sender's in-memory grant can send."""
    return bool(LIVE_SENDER_READY and sess and sess.get("state") == "open" and sess.get("proved") is True
                and _clear(journal, sess))


def preview_still_open(journal, sess, clock):
    """Last preview-read check after settings/budget: bound markers, then a fresh expiry sample."""
    return _evident(journal, sess) and sess["opened"] <= clock() < sess["until"]


def status(journal, clock):
    """Read-only for the runbook: session state, each marker separately (present / absent / unknown) and unspent count.
    `open`/`authority` are this process's own grant, so from another terminal they always read false/none; `chatOpen` is
    what the chat worker sees (it can show drafts in this session)."""
    with journal.locked() as db:
        db.executescript(SCHEMA)
        sess, now = session(db), clock()
        unspent = db.execute("SELECT count(*) FROM admissions WHERE state='admitted' AND expires>?", (now,)).fetchone()[0]
    is_open = authorized(sess) and now < sess["until"] and _clear(journal, sess)
    return {"result": "ok", "open": is_open, "authority": "this-process" if authorized(sess) else "none",
            "chatOpen": _evident(journal, sess) and sess["opened"] <= now < sess["until"],
            "state": sess and sess.get("state"), "until": sess and sess["until"],
            "stop": marker(journal, "STOP") or "unknown", "fence": marker(journal, "FENCE") or "unknown",
            "unspent": unspent, "liveSender": sender_ready()}


class SessionGate:
    def __init__(self, journal, config, factory, clock):
        self.journal, self.config, self.factory, self.clock = journal, config, factory, clock

    def holds(self):
        """Route the sender directly to require_open; it must never hand work to itself."""
        return sender_ready()

    def visible(self, db):
        """Journal evidence suffices to prepare a draft, never to send it."""
        db.executescript(SCHEMA)
        sess = session(db)
        if not _evident(self.journal, sess):
            raise d.DraftRefused(ENDED)
        return self._in_time(sess)

    def require_open(self, db):
        db.executescript(SCHEMA)
        sess = session(db)
        # Storage reads first; clock sample after them.
        if not sender_ready() or not authorized(sess) or not _clear(self.journal, sess):
            raise d.DraftRefused(ENDED)
        return self._in_time(sess)

    def _in_time(self, sess):
        now = self.clock()
        if not sess["opened"] <= now < sess["until"]:
            raise d.DraftRefused(ENDED)
        try:
            same = bound_settings(self.config) == sess["settings"]
        except OSError:
            same = False
        if not same:
            raise d.DraftRefused(MOVED)
        return sess

    def started(self):
        """The monotonic instant an owner's yes is taken up - before its journal lock and every blocking read."""
        return time.monotonic()

    def admit(self, db, code, stored_draft, started=None):
        # 699-R2 item 2: the approval's monotonic bound starts when the yes is taken up (`started`, before the journal lock)
        # or at the latest HERE, before any blocking preparation (journal reads, token load, the admission write); time
        # spent preparing is spent from the approval, never added to it.
        begun = time.monotonic() if started is None else min(started, time.monotonic())
        sess, now = self.require_open(db), self.clock()
        try:
            entry = json.loads(stored_draft)
            issued_in, legs = entry.get("session"), len(entry.get("requests") or ())
        except (ValueError, AttributeError, TypeError):
            entry, issued_in, legs = {}, None, 0
        mono_end, wall = begun + seconds(entry), seconds(entry)
        if issued_in != sess["id"]:   # #691 RETURN item 2: a code is good only in the session that showed its draft
            raise d.DraftRefused(EARLIER)
        db.execute("UPDATE admissions SET state='expired' WHERE state='admitted' AND expires<=?", (now,))
        if db.execute("SELECT 1 FROM admissions WHERE state='admitted'").fetchone():
            raise d.DraftRefused(BUSY)
        if db.execute("SELECT 1 FROM admissions WHERE code=?", (code,)).fetchone():
            raise d.DraftRefused("That is not a current till approval code.")
        if self.config.single_key_testitem:
            check_testitem(db, entry)
            token = load_write_token(self.config, testitem_admitted=True)
        else:
            token = load_write_token(self.config)   # once per admission; never reloaded for this change
        self.require_open(db)                        # the token file is still the bound one after loading it
        mono_end = min(mono_end, authority_bound() or 0.0)
        if not time.monotonic() < mono_end:          # preparation outlasted the approval or the session: nothing admitted
            raise d.DraftRefused(ENDED)
        expires = min(sess["until"], now + wall)
        db.execute("INSERT INTO admissions(code,session,draft_sha,admitted_at,expires,state) VALUES(?,?,?,?,?,'admitted')",
                   (code, sess["id"], sha(stored_draft), now, expires))
        return Admission(self, db, code, sess, sha(stored_draft), now, expires, legs, token, mono_end, testitem_marker(entry))


class Admission:
    def __init__(self, gate, db, code, sess, draft_sha, admitted_at, expires, legs, token, mono_end, marker=None):
        self.gate, self.db, self.code, self.session_id, self.draft_sha = gate, db, code, sess["id"], draft_sha
        self.admitted_at, self.deadline, self.legs = admitted_at, min(expires, sess["until"]), legs
        # 699 RETURN item 3 + 699-R2 item 2: the wall clock may only move forward from the last accepted sample, and the
        # approval also ends by the monotonic bound taken at admission entry (and never after this process's session bound).
        self.last, self.mono_end = admitted_at, mono_end
        self.client = gate.factory(token, check=self.check)
        self.marker = marker  # the shared-key once-only meta key (testitem_marker)

    def spend(self):
        """admitted -> spent, once, right before the first write. Refused (nothing sent) when it is no longer admitted or live."""
        cur = self.db.execute("UPDATE admissions SET state='spent' WHERE code=? AND state='admitted' AND expires>?",
                              (self.code, self.gate.clock()))
        if cur.rowcount != 1:
            raise d.DraftRefused(ENDED)
        self._guard()
        if self.gate.config.single_key_testitem:
            # Commit the only attempt before sending, including when the result is uncertain or the process crashes.
            key = self.marker or "singleKeyTestitemAttempt"   # AGE-2237, AGE-2389: one attempt for each allowed write
            self.db.execute("INSERT INTO meta VALUES(?,?)", (key, self.code))

    def void(self):
        """Refused before any write (stale item, SKU taken, ...): the admission can never be spent later."""
        self.db.execute("UPDATE admissions SET state='void' WHERE code=? AND state='admitted'", (self.code,))

    def _guard(self):
        journal, db = self.gate.journal, self.db
        sess = session(db)
        if not sess or not sender_ready() or not authorized(sess) or sess.get("id") != self.session_id:
            raise SessionEnded("the till session has ended")
        if db.execute("SELECT 1 FROM meta WHERE k='paused'").fetchone():
            raise SessionEnded("till changes are paused")
        row = db.execute("SELECT a.state, a.legs, c.draft FROM admissions a JOIN changes c ON c.code=a.code WHERE a.code=?",
                         (self.code,)).fetchone()
        if row is None or row["state"] != "spent" or sha(row["draft"]) != self.draft_sha:
            raise SessionEnded("the approval no longer matches")
        if not _clear(journal, sess):   # both markers absent in the session's own valid gate folder
            raise SessionEnded("till changes are stopped")
        now = self.gate.clock()   # the last sample, after every other check
        if not self.last <= now < min(self.deadline, sess["until"]):   # equality refuses; regressing time too
            raise SessionEnded("the approval has expired")
        if not time.monotonic() < self.mono_end:
            raise SessionEnded("the approval has expired")
        self.last = now
        return row

    def check(self):
        """Immediately before a write's request bytes go out (after connection setup). Raises SessionEnded: then nothing of
        that write was sent. Each authorized call of the admitted draft is recorded once; there is no further one."""
        row = self._guard()
        if row["legs"] >= self.legs or self.db.execute(
                "UPDATE admissions SET legs=legs+1 WHERE code=? AND state='spent' AND legs=?",
                (self.code, row["legs"])).rowcount != 1:
            raise SessionEnded("no further till call is approved")
        self._guard()   # again after that journal write (a blocking step): the markers, storage and clock are the last checks
