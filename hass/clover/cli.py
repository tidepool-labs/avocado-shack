#!/usr/bin/env python3
"""HASS-CLOVER-2: the operator's Clover commands. READ ONLY. Each takes --host host.json and prints ONE JSON line.

  check   loads the token (ONLY through hass/clover/credential.py) and makes TWO live read-only GETs through the client's allow-list, pacing
          and the real HTTPS transport: the merchant's basic record, and the first page of items with limit=1. It prints redacted facts:
          the HTTP status class of each call, the item count if Clover reports one, elapsed ms, the configured merchant id, and booleans
          (tokenFileOk, tokenAccepted, merchantMatches). It writes nothing.
  sync    pulls every item and stock record into the PRIVATE cache <state>/clover/cache.sqlite3 (folder 0700, file 0600) with paging,
          pacing, retries and a backoff between failing runs. The hass-clover-sync.timer runs it every hour. --force ignores the backoff.
  status  the cache facts (as of, item count, last result, failures) and the till they belong to (environment, merchantId); no
          network, no token. A cache of another till, or with no identity, prints result "identity" (HASS-CLOVER-1-FIX-2).

  sales sync [--since YYYY-MM-DD] | sales status   (hass/clover/sales_store.py) reads the orders changed since the last run into the private
          sales store, with its own key (clover.salesTokenFile; without it: "not-configured", nothing is read), then up to eight older weeks
          back to --since (kept once given). Prints the range the store covers, never a count or an amount. No timer runs it.

  link suggest  (HASS-LINK, docs/hass/CLOVER.md section 2) saves exact-name link matches as one draft for the owner's `link all <code>`;
          cache and local products only. Prints counts and the code, never a name.
  report stock|mismatch|pos [--out DIR] (or report --all) writes private local Markdown files from the cache only. `pos` (HASS-POS-1,
          docs/hass/POS.md) also writes pos-totals.json: totals only, no name, price or SKU.
          No token or network. Stdout remains one redacted JSON status line; details stay in local files.
  batch rehearse|offer --file F --out DIR [--strike 3,7] | batch show --code CODE --out DIR   (docs/hass/CLOVER-AUTO.md, hass/clover/batch.py)
          rehearse: the page, the yes and the report from the cached till, in a throwaway journal: no token, no network, nothing to approve.
          offer: in an open attended session, checks the list against the till as it is now (read key), stores it for the owner's one yes
          and writes its page. queue: FILE is {"lists": [{"kind", "rows"}]}, what `next till change` offers one by one. show: the page with what happened to each row. Each prints counts and the code, never a name or a number.
  item --code CODE | --id ID --sku SKU  [--hidden yes|no] [--count N]  ONE fresh read-only GET of exactly that item (with its count) -
          no cache, no sync, no hook, nothing written. --code takes the id + SKU from the journal receipt of an APPLIED create (this
          session's own item). result "pass" only when the id answers with that SKU and every asked fact holds; prints booleans
          and readAt only. The attended Clover session's after-write proof (TESTITEM C0d, the real item's readbacks, cleanup proofs).
          --code CODE --draft DCODE [--count N]: BEFORE G's yes, DCODE must be a waiting count draft whose only till call is the count
          of exactly CODE's item (and, with --count, to N); then the same fresh read checks that item's id + SKU. Else refused, no read.
  session run --minutes N | close | stop | status   the attended live till session (hass/clover/admission.py, sender.py):
          run = the attended FOREGROUND supervisor: behind the writer's FENCE with STOP absent it forks the ONE sender (the
          only process that can send), pins it with a pidfd, arms the session-end timer, then lets it open the session (an
          end <= 120 min ahead, no token printed); the chat worker hands each `yes CODE` to it. Type `stop` or `close` (or
          Ctrl-C = stop). stop / close (here or from another terminal): the supervisor SIGKILLs the sender first (no storage,
          no lock), then stop puts the emergency STOP down (no command clears it), the death is verified, the FENCE goes back
          and the closed row is read back; anything not proved = `closure-fault`. status shows STOP and FENCE as
          present/absent/unknown, and chatOpen: whether the chat worker can show drafts in the session (open/authority
          are only ever true inside the sender itself).
Exit 0 ok (sync: also "skipped" by the backoff), 1 Clover failed or an unexpected error (class name only), 2 not configured, config,
state, cache or token refused. Output never holds a header, the token, a response body, an item name, a price, a path, or any customer
or sales data. The live `check` and `sync` are run by the operator after review and merge (docs/hass/CLOVER.md, "Go live: read-only").
"""
import argparse
import json
import os
import re
import sqlite3
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

if __package__ in (None, ""):
    sys.path[0] = str(Path(__file__).resolve().parents[2])   # run as a file: the repo root, never this folder (its module names are short)

from hass import voice  # noqa: E402
from hass.clover import cache, client as cl, credential, mapper, sync as syncmod  # noqa: E402
from hass.clover.config import ConfigProblem, from_settings  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]


class Stop(Exception):
    def __init__(self, out, code=2):
        super().__init__(out.get("result"))
        self.out, self.code = out, code


def _now():
    return datetime.now(timezone.utc)


def _status_class(exc):
    status = getattr(exc, "status", None)
    if isinstance(exc, cl.CloverRefused):
        return "refused"
    if type(status) is int and 100 <= status <= 599:
        return f"{status // 100}xx"
    return "unreachable"


def _setup(host_path):
    """(clover config, state Path) from host.json, or Stop. Validation is hass/host.py's load_host (field names only)."""
    from hass import host   # lazy: host.py imports the whole conversation stack
    try:
        cfg = host.load_host(host_path)
    except host.HostConfigError as exc:
        raise Stop({"result": "config", "fields": exc.fields}) from None
    if cfg.get("clover") is None:
        raise Stop({"result": "not-configured"})
    try:
        clover = from_settings(cfg["clover"])
    except ConfigProblem as exc:   # load_host already checked; kept so this module never trusts a caller
        raise Stop({"result": "config", "fields": [f"clover.{f}" for f in exc.fields]}) from None
    return clover, _state_dir(cfg["state"])


def _state_dir(raw):
    """The Hass state folder: an existing folder of this user, mode 0700-ish, outside the repository (so the cache is never in git)."""
    try:
        path = Path(raw).resolve()
        st = os.stat(path)
    except (OSError, ValueError):
        raise Stop({"result": "state", "problem": "missing"}) from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise Stop({"result": "state", "problem": "unsafe"})
    if path == REPO_ROOT or REPO_ROOT in path.parents:
        raise Stop({"result": "state", "problem": "inside-repo"})
    return path


def _token(clover):
    try:
        return credential.load_token(clover.token_file)
    except credential.CredentialError as exc:
        raise Stop({"result": "token", "problem": exc.reason, "tokenFileOk": False}) from None


def _client(clover, token, transport, sleep, monotonic, kind=cl.CloverClient):
    if transport is None:
        from hass.clover.transport import UrllibTransport
        transport = UrllibTransport()
    return kind(clover.merchant_id, token, transport, clover.environment, sleep=sleep, monotonic=monotonic)


def check(args, transport=None, sleep=time.sleep, monotonic=time.monotonic):
    clover, _ = _setup(args.host)
    token = _token(clover)
    client = _client(clover, token, transport, sleep, monotonic)
    out = {"result": "failed", "environment": clover.environment, "merchantId": clover.merchant_id, "readOnly": True, "tokenFileOk": True}
    start, refused_key = monotonic(), False
    try:
        doc = client.get_merchant()
        out["merchant"], out["merchantMatches"] = "2xx", doc.get("id") == clover.merchant_id
    except cl.CloverError as exc:
        out["merchant"], out["merchantMatches"] = _status_class(exc), None
        refused_key = isinstance(exc, cl.CloverAuthError)
    try:
        page = client.first_items(1)
        count = page.get("count", page.get("total"))
        out["items"], out["itemsOnPage"] = "2xx", len(page["elements"])
        out["itemCount"] = count if type(count) is int and count >= 0 else None
    except cl.CloverError as exc:
        out["items"], out["itemsOnPage"], out["itemCount"] = _status_class(exc), None, None
        refused_key = refused_key or isinstance(exc, cl.CloverAuthError)
    out["elapsedMs"] = int(round((monotonic() - start) * 1000))
    # True: Clover answered at least one read with the token; False: Clover said 401 (bad key or no inventory permission); None: no answer
    out["tokenAccepted"] = True if "2xx" in (out["merchant"], out["items"]) else False if refused_key else None
    if out["items"] == "2xx":
        out["result"] = "ok"
    return out, 0 if out["result"] == "ok" else 1


FAILURES = ((cl.CloverAuthError, "refused-key"), (cl.RateLimited, "rate-limited"), (cl.CloverUnavailable, "unreachable"),
            (cl.CloverError, "clover-error"))


def sync(args, transport=None, sleep=time.sleep, monotonic=time.monotonic, clock=_now):
    clover, state = _setup(args.host)
    out, wrote = {}, False

    def committed():
        nonlocal wrote
        wrote = True

    try:
        out, code = _sync_live(args, clover, state, transport, sleep, monotonic, clock, committed)
        return out, code
    except Stop as stop:
        out = stop.out
        raise
    finally:
        try:
            from hass.clover import console_copy   # lazy: it brings the whole conversation with it, and a fault there must not stop the sync either
            console_copy.refresh(state, wrote=wrote)
        except Exception:   # the disposable copy never changes the result of the live sync
            out["copy"] = "failed"


def _sync_live(args, clover, state, transport, sleep, monotonic, clock, committed):
    identity = cache.identity_of(clover)
    now = clock()
    try:
        before = cache.facts(state, identity)
    except cache.CacheUnsafe:
        raise Stop({"result": "cache", "problem": "unsafe"}) from None
    if before is not None and before.get("refused"):
        before = None          # another till's (or an unidentified) backoff is never obeyed; this till's first pull replaces it
    nxt = cache._parse_iso((before or {}).get("nextAttempt"))
    if not args.force and before is not None and nxt is not None and now < nxt:
        return {"result": "skipped", "reason": "backoff", "nextAttempt": before["nextAttempt"], "failures": before["failures"]}, 0
    try:
        token = _token(clover)
    except Stop as stop:
        stop.out["failures"] = cache.record_failure(state, "token", now, identity=identity)
        committed()
        raise
    client = _client(clover, token, transport, sleep, monotonic)
    start = monotonic()
    try:
        coverage = {}
        rows, skipped, unknown = syncmod.pull(client, coverage)
    except cl.CloverError as exc:
        word = next(w for kind, w in FAILURES if isinstance(exc, kind))
        failures = cache.record_failure(state, word, clock(), getattr(exc, "retry_after", None), identity=identity)
        committed()
        return {"result": word, "status": _status_class(exc), "failures": failures}, 1
    done = clock()
    cache.write_items(state, rows, done, identity)
    committed()
    return {"result": "ok", "items": len(rows), "counted": sum(1 for r in rows if r["stock"] is not None), "skipped": skipped, **coverage,
            "categoriesUnknown": unknown,   # a list never fills in a category there: an answer without the whole list is no proof of "none"
            "asOf": cache._iso(done), "elapsedMs": int(round((monotonic() - start) * 1000))}, 0


def status(args):
    """The cache facts for the configured till, with its identity (environment, merchantId). A cache of another till, or one with no
    identity, is {"result": "identity"} with the configured identity and what the cache says it holds (cacheEnvironment/cacheMerchantId)."""
    clover, state = _setup(args.host)
    try:
        facts = cache.facts(state, cache.identity_of(clover))
    except cache.CacheUnsafe:
        raise Stop({"result": "cache", "problem": "unsafe"}) from None
    if facts and facts.get("refused"):
        return {"result": facts["refused"], "environment": clover.environment, "merchantId": clover.merchant_id,
                "cacheEnvironment": facts["environment"], "cacheMerchantId": facts["merchantId"]}, 0
    return ({"result": "ok", **facts} if facts else {"result": "no-cache"}), 0


def _same_file(a, b):
    try:
        return bool(a and b) and os.path.samefile(a, b)
    except OSError:   # one of them is not there
        return False


def sales_cmd(args, transport=None, sleep=time.sleep, monotonic=time.monotonic, clock=_now):
    from hass.clover import sales, sales_store
    clover, state = _setup(args.host)
    if not clover.sales_token_file:
        raise Stop({"result": "not-configured"})
    identity = cache.identity_of(clover)
    try:
        if args.action == "status":
            stored = sales_store.load(state, identity)
            return ({"result": "no-sales"} if stored is None else {"result": "ok", "from": cache._iso(stored.span[0]), "asOf": cache._iso(stored.as_of)}), 0
        try:
            since = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=ZoneInfo("America/Los_Angeles")) if args.since else None
        except ValueError:
            raise Stop({"result": "sales", "problem": "since"}) from None
        if since and not datetime(2010, 1, 1, tzinfo=timezone.utc) < since < clock():   # Clover's first year
            raise Stop({"result": "sales", "problem": "since"})
        if _same_file(clover.sales_token_file, clover.effective_write_token_file):   # two names for the key that can write; it is not opened
            raise Stop({"result": "token", "problem": "write-key"})
        if _same_file(clover.sales_token_file, clover.token_file):
            raise Stop({"result": "token", "problem": "inventory-key"})
        try:
            token = credential.load_token(clover.sales_token_file)
        except credential.CredentialError as exc:
            raise Stop({"result": "token", "problem": exc.reason, "tokenFileOk": False}) from None
        (low, high), done = sales_store.sync(state, identity, _client(clover, token, transport, sleep, monotonic, sales.SalesClient), clock, since)
        return {"result": "ok", "from": cache._iso(low), "asOf": cache._iso(high), "older": "done" if done else "more"}, 0
    except sales_store.StoreRefused as exc:
        raise Stop({"result": "sales", "problem": str(exc)}) from None
    except cache.CacheUnsafe:
        raise Stop({"result": "sales", "problem": "unsafe"}) from None
    except sales.Unreadable as exc:   # the name of the field that was not understood, never its value
        return {"result": "bad-data", "field": str(exc)}, 1
    except cl.CloverError as exc:
        return {"result": next(w for kind, w in FAILURES if isinstance(exc, kind)), "status": _status_class(exc)}, 1


def report(args, clock=_now):
    """Cache only: no client or token loading; stdout contains status/counts only."""
    from hass import editor
    from hass.clover import reports
    clover, state = _setup(args.host)
    snapshot, reachable = cache.read(state, cache.identity_of(clover))
    if snapshot is None:
        raise Stop({"result": "no-cache"})
    worktree = editor._load(str(state))[2] if args.out or args.all or args.kind in ("mismatch", "pos") else None
    if args.out:
        out = Path(args.out).absolute()
        resolved = out.resolve()
        if any(resolved == root or root in resolved.parents for root in (REPO_ROOT, worktree.resolve())):
            raise Stop({"result": "report", "problem": "inside-repo"})
    now = clock()
    kinds = reports.KINDS if args.all else (args.kind,)
    if not args.all and args.kind is None or args.all and args.kind is not None:
        raise Stop({"result": "report", "problem": "choose-kind-or-all"})
    prepared = []
    for kind in kinds:
        if kind == "pos":
            continue
        if kind == "stock":
            prepared.append(reports.low_stock(snapshot, clover.low_stock_threshold))
        else:
            content, links = reports.read_inputs(state, worktree)
            prepared.append(reports.till_vs_site(snapshot, content, links, reports.read_notes(state)))
    pos_built = None
    from hass.clover import pos
    if args.all or args.kind == "pos":   # HASS-POS-1: the private till summary plus pos-totals.json (totals only); cache only, no token
        pos_built = pos.build(snapshot, cache.history(state, cache.identity_of(clover)), now, *reports.read_inputs(state, worktree), reachable,
                              clover.low_stock_threshold)
    for doc in prepared:
        reports.write_report(state, doc, now, reachable, args.out)
    if pos_built:
        pos.write_files(state, pos_built, now, args.out)
    return {"result": "ok", "reports": len(prepared) + bool(pos_built), "asOf": cache._iso(snapshot.fetched_at)}, 0


def link_review(args):
    """HASS-LINK: a list a person checked (links.reviewed). Without --confirm it only counts; with the printed code it writes the private
    links and reasons, or with --undo <code of an applied list> takes that list back. Cache and local products only: no token, no network, no Clover write, and
    no website word. Prints counts and the code, never a name."""
    from hass import editor
    from hass.clover import links, reports
    clover, state = _setup(args.host)
    snapshot, _ = cache.read(state, cache.identity_of(clover))
    if snapshot is None:
        raise Stop({"result": "no-cache"})
    if bool(args.file) == bool(args.undo):
        raise Stop({"result": "refused", "problem": "file-or-undo"})
    doc = json.loads(reports._read_regular(Path(args.file))) if args.file else None
    try:
        content, _ = reports.read_inputs(state, editor._load(str(state))[2])
        out = links.review(state, snapshot, content, doc, args.undo, args.confirm)
    except ValueError as exc:
        problem = str(exc)
        raise Stop({"result": "refused", "problem": problem if problem.startswith("link ") else "file"}) from None
    return {**out, "asOf": cache._iso(snapshot.fetched_at)}, 1 if out["result"] == "stale" else 0


ITEM_ID = re.compile(r"[A-Za-z0-9]{1,32}")
SKU = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _receipt_item(clover, state, code, draft_code=None, want_count=None):
    """(id, SKU) of the item made by `code`: an APPLIED create_item in this till's journal (its result_item_id + the SKU it was made
    with). Anything else is a Stop with one word. The journal is only READ (Journal.reading): never created, initialised or bound -
    a journal without this till's identity already in it is refused, never adopted.
    With `draft_code`: that code must be a count draft STILL WAITING for G's yes whose only till call is the count of exactly this
    item id (no site op, not an undo), and, with `want_count`, whose new count is that number - checked BEFORE G is asked to approve."""
    from hass.clover.journal import Journal
    journal = Journal(state, clover)
    if not journal.path.is_file():
        raise Stop({"result": "item", "problem": "no-journal"})
    try:
        with journal.reading() as db:
            row = db.execute("SELECT status, result FROM changes WHERE code=?", (code,)).fetchone()
            pending = db.execute("SELECT status, draft FROM changes WHERE code=?", (draft_code,)).fetchone() if draft_code else None
    except (cache.CacheUnsafe, ValueError, sqlite3.Error, OSError):
        raise Stop({"result": "item", "problem": "journal"}) from None
    if row is None:
        raise Stop({"result": "item", "problem": "no-receipt"})
    if row["status"] != "applied":
        raise Stop({"result": "item", "problem": "not-applied"})
    made = _json_dict(row["result"])
    if made is None:
        raise Stop({"result": "item", "problem": "no-receipt"})
    if made.get("kind") != "create_item":
        raise Stop({"result": "item", "problem": "not-create"})
    item_id, sku = made.get("result_item_id"), (made.get("after") or {}).get("sku")
    if not isinstance(item_id, str) or not isinstance(sku, str):
        raise Stop({"result": "item", "problem": "no-receipt"})
    if draft_code:
        _bound_count_draft(pending, item_id, want_count)
    return item_id, sku


def _json_dict(text):
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _bound_count_draft(pending, item_id, want_count):
    if pending is None:
        raise Stop({"result": "item", "problem": "no-draft"})
    if pending["status"] != "draft":
        raise Stop({"result": "item", "problem": "draft-not-waiting"})
    draft = _json_dict(pending["draft"])
    if draft is None or draft.get("kind") != "set_stock" or draft.get("undo_of") is not None or draft.get("site_ops"):
        raise Stop({"result": "item", "problem": "draft-not-a-count"})
    calls = draft.get("requests")
    if (draft.get("item_id") != item_id or not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict)
            or calls[0].get("method") != "PUT" or calls[0].get("path") != f"/item_stocks/{item_id}"):
        raise Stop({"result": "item", "problem": "draft-not-this-item"})
    if want_count is not None and syncmod._stock_text((draft.get("after") or {}).get("stock")) != want_count:
        raise Stop({"result": "item", "problem": "draft-count"})


def item(args, transport=None, sleep=time.sleep, monotonic=time.monotonic, clock=_now):
    """ONE fresh read-only GET of exactly one item (and its count, via itemStock) by its Clover id - never the cache, never a sync, no
    hook, nothing written. The item is `--code CODE` (the id + SKU of the item an applied create in the journal made: the session's
    own receipt) or `--id ID --sku SKU`. PASS only when the id answered, its SKU equals the expected one, and every asked fact holds
    (--hidden yes|no, --count N). Prints booleans only (never the name, price, SKU or count), plus readAt: the time this read finished."""
    by_code = args.code is not None
    if by_code == (args.id is not None or args.sku is not None) or not by_code and (args.id is None or args.sku is None):
        raise Stop({"result": "item", "problem": "code-or-id-and-sku"})
    if by_code and not re.fullmatch(r"[A-Za-z0-9-]{1,32}", args.code):
        raise Stop({"result": "item", "problem": "bad-code"})
    if not by_code and (not ITEM_ID.fullmatch(args.id or "") or not SKU.fullmatch(args.sku or "")):
        raise Stop({"result": "item", "problem": "bad-id-or-sku"})
    want_count = None
    if args.count is not None:
        want_count = syncmod._stock_text(args.count)
        if want_count is None:
            raise Stop({"result": "item", "problem": "bad-count"})
    clover, state = _setup(args.host)
    draft_code = getattr(args, "draft", None)
    if draft_code is not None and (not by_code or not re.fullmatch(r"[A-Za-z0-9-]{1,32}", draft_code)):
        raise Stop({"result": "item", "problem": "draft-needs-code"})
    item_id, sku = (_receipt_item(clover, state, args.code, draft_code, want_count) if by_code
                    else (args.id or "", args.sku or ""))
    if draft_code is not None:
        want_count = None          # --count was the waiting draft's new count (checked above); the till still has the old one
    if not ITEM_ID.fullmatch(item_id) or not SKU.fullmatch(sku):
        raise Stop({"result": "item", "problem": "bad-id-or-sku"})
    token = _token(clover)
    client = _client(clover, token, transport, sleep, monotonic)
    out = {"result": "failed", "readOnly": True, "environment": clover.environment, "merchantId": clover.merchant_id}
    if args.code is not None:
        out["receipt"] = "create"
    if draft_code is not None:
        out["draft"] = "bound"
    try:
        raw = client.get_item(item_id)
    except cl.CloverError as exc:
        out["read"] = "not-found" if isinstance(exc, cl.CloverNotFound) else next(w for kind, w in FAILURES if isinstance(exc, kind))
        return out, 1
    try:
        got = mapper.parse_item(raw)
    except mapper.MapError:
        out["read"] = "unreadable"
        return out, 1
    out["read"], out["readAt"] = "2xx", cache._iso(clock())
    checks = {"idMatches": got.id == item_id, "skuMatches": got.sku == sku, "hidden": got.hidden}
    if args.hidden is not None:
        checks["hiddenMatches"] = got.hidden is (args.hidden == "yes")
    if want_count is not None:
        checks["countMatches"] = got.stock is not None and syncmod._stock_text(got.stock) == want_count
    out.update(checks)
    asked = [v for k, v in checks.items() if k != "hidden"]
    out["result"] = "pass" if all(asked) else "differs"
    return out, 0 if out["result"] == "pass" else 1


def link_suggest(args):
    """HASS-LINK: exact-name matches from the cache and the local products only (no token, no network, no website word). Saves one draft
    for Mike's `link all <code>` and a private list in <state>/clover/reports/link-suggest.md; prints counts and the code, never a name."""
    from hass import editor
    from hass.clover import links, reports
    clover, state = _setup(args.host)
    snapshot, _ = cache.read(state, cache.identity_of(clover))
    if snapshot is None:
        raise Stop({"result": "no-cache"})
    code, pairs, clashes, site_only, till_only = links.draft(state, snapshot, *reports.read_inputs(state, editor._load(str(state))[2]))
    return {"result": "ok", "code": code, "matches": len(pairs), "sameName": len(clashes), "siteOnly": len(site_only), "tillOnly": len(till_only),
            "asOf": cache._iso(snapshot.fetched_at)}, 0


def _batch_rows(args):
    """(kind, rows without the struck ones) of the private --file, photos still as paths."""
    from hass.clover import reports
    try:
        doc = json.loads(reports._read_regular(Path(args.file)))
        strike = {int(n) for n in args.strike.split(",")} if args.strike else set()
        return doc["kind"], [dict(r) for n, r in enumerate(doc["rows"], 1) if n not in strike]
    except (OSError, ValueError, TypeError, KeyError, cache.CacheUnsafe):
        raise Stop({"result": "refused", "problem": "file"}) from None


def _batch_input(args):
    """(kind, rows with each photo as its sha256, {sha256: data URI for the page}) from the private --file {"kind", "rows"}."""
    import base64
    import hashlib
    (kind, rows), photos = _batch_rows(args), {}
    try:
        for row in rows:
            if "photo" in row:
                data = Path(row["photo"]).read_bytes()
                row["photo"] = hashlib.sha256(data).hexdigest()
                photos[row["photo"]] = f"data:image/{'png' if data[:4] == bytes.fromhex('89504e47') else 'jpeg'};base64,{base64.b64encode(data).decode()}"
        return kind, rows, photos
    except (OSError, ValueError, TypeError):
        raise Stop({"result": "refused", "problem": "file"}) from None


def _batch_queue(args, state, batch):
    """The changes `next till change` offers, in this order, instead of those from before. Nothing is offered or read from the till here."""
    from hass.clover import reports
    try:
        lists = [{"kind": p["kind"], "rows": p["rows"]} for p in json.loads(reports._read_regular(Path(args.file)))["lists"]]
        for part in lists:   # a barcode needs its photo next to it, and a new item its price: those are asked in another way
            if part["kind"] not in ("A", "C", "N", "G", "K") or not all(
                    isinstance(r, dict) and not {"photo", "code", "reads"} & set(r) and isinstance(r.get("name"), str) and (part["kind"] == "K" or isinstance(r.get("id"), str) and
                    any(batch.GIVEN.get(f, f) in r for f in batch.FIELDS[part["kind"]])) for r in part["rows"]):
                raise ValueError("row")
    except (OSError, ValueError, TypeError, KeyError, cache.CacheUnsafe):
        raise Stop({"result": "refused", "problem": "file"}) from None
    path = Path(state) / batch.PREPARED
    path.parent.mkdir(mode=0o700, exist_ok=True)
    part = path.with_suffix(".part")
    with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w") as fh:
        json.dump({"lists": lists}, fh)
    os.replace(part, path)
    return {"result": "queued", "rows": sum(len(p["rows"]) for p in lists)}


def _batch_page(args, name, text):
    out = Path(args.out).resolve()
    if not out.is_dir() or out == REPO_ROOT or REPO_ROOT in out.parents:
        raise Stop({"result": "refused", "problem": "out"})
    part = out / f".{name}.part"
    with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w") as fh:
        fh.write(text)
    os.replace(part, out / name)
    return name


def batch_cmd(args, transport=None, sleep=time.sleep, monotonic=time.monotonic):
    """The operator's side of a list; only the owner's `yes CODE` in his chat, through the attended sender, can change the till."""
    import tempfile
    from dataclasses import replace
    from hass import conversation, host
    from hass.clover import admission, batch, drafts, dryrun
    from hass.clover.chat import BundleEngine
    clover, state = _setup(args.host)
    if args.action == "show":
        made = batch.result(BundleEngine(state, clover, None, mike=("", "")), args.code or "")
        if made is None:
            raise Stop({"result": "refused", "problem": "no-such-list"})
        tally = {}
        for o in made["outcome"]:
            tally[o["status"]] = tally.get(o["status"], 0) + 1
        page = _batch_page(args, f"till-list-{args.code}.html", batch.page(made, args.code, made["outcome"], "What happened, row by row."))
        out = {"result": "ok", "journal": made["journal"], "stopped": made.get("stopped"), "rows": tally, "page": page}
        if args.file and (rows := batch.barcodes(made, _batch_rows(args)[1])):   # new items: their barcodes as the next list, ready for `offer`
            out["barcodes"] = _batch_page(args, f"till-list-{args.code}-barcodes.json", json.dumps({"kind": "A", "rows": rows}, indent=1))
        return out, 0
    if args.action == "queue":
        return _batch_queue(args, state, batch), 0
    kind, asked, photos = _batch_input(args)
    try:
        if args.action == "rehearse":
            snapshot, _ = cache.read(state, cache.identity_of(clover))
            if snapshot is None:
                raise Stop({"result": "no-cache"})
            known = {n for i in snapshot.items for n in i.categories}   # the cache has no category ids, and only the names in use
            named = {r["category"] for r in asked if kind == "G" and isinstance(r, dict) and isinstance(r.get("category"), str)}
            unseen = sorted(n for n in named if mapper.norm_name(n) not in {mapper.norm_name(k) for k in known})
            till = batch.CachedTill(snapshot.items, unseen)
            made = batch.build(kind, asked, mapper.parse_items(till.list_items())[0], clover.max_price_cents, mapper.parse_categories(till.list_categories()), clover.max_stock)
            with tempfile.TemporaryDirectory() as tmp:
                engine = dryrun.DryRunEngine(tmp, replace(clover, daily_write_cap=max(clover.daily_write_cap, batch.MAX_ROWS), list_rows=batch.MAX_ROWS),
                                             lambda token: dryrun.DryRunWriteClient(till), read_loader=lambda path: None,
                                             mike=("rehearsal", "rehearsal"))
                code, _ = batch.offer(engine, made, sender="rehearsal", chat="rehearsal")
                engine.handle("yes " + code, sender="rehearsal", chat="rehearsal")
                ran = batch.result(engine, code)
            as_of = cache._iso(snapshot.fetched_at)
            page = _batch_page(args, f"till-list-rehearsal-{code}.html", batch.page(
                made, None, ran["outcome"], f"Rehearsal with the till as read at {as_of}. Nothing was sent, and this page can't be approved.", photos))
            return {"result": "rehearsed", "rows": len(made["rows"]), "wouldSend": sum(o["status"] == "practiced" for o in ran["outcome"]),
                    "dailyCap": clover.daily_write_cap, "asOf": as_of, "page": page, **({"categoriesNotSeen": unseen} if kind == "G" else {})}, 0
        try:
            people = conversation.load_settings(str(state))
        except conversation.ConfigError:
            raise Stop({"result": "refused", "problem": "owner"}) from None
        keys = people["gKeys"] if args.owner == "g" and people.get("gOwner") is True else () if args.owner == "g" else \
            people.get("chatKeys", {}).get(people["ownerChat"], people["ownerKeys"])
        if len(keys) != 1:
            raise Stop({"result": "refused", "problem": "owner"})   # a yes counts only from the exact address the list was made for
        owner = min(keys), people["gChat"] if args.owner == "g" else people["ownerChat"]
        engine = BundleEngine(state, clover, None, mike=owner, attended=True)
        engine.journal.control_paths = admission.control_paths(host.load_host(args.host).get("release"))
        till = _client(clover, _token(clover), transport, sleep, monotonic)
        made = batch.build(kind, asked, mapper.parse_items(till.list_items())[0], clover.max_price_cents,
                           mapper.parse_categories(till.list_categories()) if kind in ("G", "K") else (), clover.max_stock)
        code, _ = batch.offer(engine, made, sender=owner[0], chat=owner[1])
    except cl.CloverError as exc:
        return {"result": "failed", "read": _status_class(exc)}, 1
    except drafts.DraftRefused as exc:
        raise Stop({"result": "refused", "problem": voice.plain(str(exc))}) from None
    page = _batch_page(args, f"till-list-{code}.html", batch.page(made, code, (), "Check every row before you say yes.", photos))
    return {"result": "offered", "code": code, "rows": len(made["rows"]), "page": page}, 0


def session_cmd(args, clock=time.time):
    """CL2a-1/CL2a-2: the attended till session (hass/clover/admission.py, hass/clover/sender.py). run: the foreground
    supervisor and its one sender (the only way a session opens). stop / close: the running supervisor kills its sender
    first, then STOP (stop) or FENCE + closed row (close), read back; exit 1 = closure fault. status: session state, STOP
    and FENCE (present/absent/unknown)."""
    from hass import host
    from hass.clover import admission, sender
    from hass.clover.journal import Journal
    clover, state = _setup(args.host)
    journal = Journal(state, clover)
    journal.control_paths = admission.control_paths(host.load_host(args.host).get("release"))
    if args.action == "stop":
        asked = sender.remote(journal, "stop")          # the running supervisor kills its sender before anything else
        out = admission.assert_stop(journal)            # and the persistent STOP, also when no supervisor answers
        out["sender"] = "none" if asked is None else asked.get("sender", "unknown")
        if asked is not None and asked.get("result") != "ok":
            out["result"] = "closure-fault"
        return out, 0 if out["result"] == "ok" else 1
    if args.action == "close":
        asked = sender.remote(journal, "close")
        out = admission.close_session(journal, clock)
        out["sender"] = "none" if asked is None else asked.get("sender", "unknown")
        if asked is not None and asked.get("result") != "ok":
            out["result"] = "closure-fault"
        return out, 0 if out["result"] == "ok" else 1   # FENCE and the closed row read back, not assumed
    if args.action == "open":  # compatibility: the unarmed process always refuses
        out = admission.open_session(journal, clover, args.minutes, clock)
        return out, 0 if out["result"] == "ok" else 1 if out["result"] == "fault" else 2
    if args.action == "run":
        out = _run_sender(args, clover, state, journal, clock)
        return out, 0 if out["result"] == "ok" else 2 if out["result"] == "refused" else 1
    return admission.status(journal, clock), 0


def sender_engine(state, clover, factory, clock, host=None):
    """#701 RETURN 2: the sender runs the SAME engine class as the production chat (hass/host.py -> BundleEngine), so a
    linked count's website word is left out of the till read-back exactly as on the chat side and its normal undo stays.
    BundleEngine has no website write: the website word still goes out only through the chat edge's site path.
    `host`: the path of host.json, read again at each yes for how many changes one yes may cover. A window can outlast that setting."""
    from hass.clover.chat import BundleEngine
    engine = BundleEngine(state, clover, factory, mike=("", ""), clock=lambda: clock(), attended=True)
    if host is not None:
        engine.rows_now = lambda: _setup(host)[0].list_rows
    return engine


def _run_sender(args, clover, state, journal, clock):
    """CL2a-2: the attended foreground supervisor + its one sender (hass/clover/sender.py). Type `stop` or `close` (or
    Ctrl-C = stop); `session stop|close` from another terminal and the session end do the same."""
    from hass.clover import admission, dryrun, sender
    if type(args.minutes) is not int or not 1 <= args.minutes <= admission.MAX_SESSION_MINUTES:
        return {"result": "refused", "reason": "minutes"}

    def child(report):
        factory = dryrun.make_client_factory(clover, credential.load_token, dry_run=False)
        engine = sender_engine(state, clover, factory, clock, args.host)
        engine.journal.control_paths = journal.control_paths
        return sender.serve(engine.journal, engine, clover, args.minutes, clock, report)

    sup = sender.Supervisor(journal, args.minutes, child, clock, stdin=sys.stdin,
                            on_event=lambda e: print(json.dumps(e, sort_keys=True), flush=True))
    return sup.run()


def main(argv=None, *, transport=None, sleep=time.sleep, monotonic=time.monotonic, clock=_now):
    ap = argparse.ArgumentParser(prog="hass/clover/cli.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "sync", "status"):
        p = sub.add_parser(name)
        p.add_argument("--host", required=True)
        if name == "sync":
            p.add_argument("--force", action="store_true")
    p = sub.add_parser("report")
    p.add_argument("kind", nargs="?", choices=("stock", "mismatch", "pos"))
    p.add_argument("--all", action="store_true")
    p.add_argument("--host", required=True)
    p.add_argument("--out")
    p = sub.add_parser("sales")
    p.add_argument("action", choices=("sync", "status"))
    p.add_argument("--since")
    p.add_argument("--host", required=True)
    p = sub.add_parser("link")
    p.add_argument("action", choices=("suggest", "review"))
    p.add_argument("--file")
    p.add_argument("--confirm")
    p.add_argument("--undo")
    p.add_argument("--host", required=True)
    p = sub.add_parser("batch")
    p.add_argument("action", choices=("rehearse", "offer", "show", "queue"))
    p.add_argument("--file", default="")
    p.add_argument("--strike")
    p.add_argument("--code")
    p.add_argument("--owner", choices=("mike", "g"), default="mike")
    p.add_argument("--out", required=True)
    p.add_argument("--host", required=True)
    p = sub.add_parser("item")
    p.add_argument("--code")
    p.add_argument("--id")
    p.add_argument("--sku")
    p.add_argument("--hidden", choices=("yes", "no"))
    p.add_argument("--count")
    p.add_argument("--draft")
    p.add_argument("--host", required=True)
    p = sub.add_parser("session")
    p.add_argument("action", choices=("run", "open", "close", "stop", "status"))
    p.add_argument("--minutes", type=int, default=60)
    p.add_argument("--host", required=True)
    args = ap.parse_args(argv)
    os.umask(0o077)
    try:
        if args.cmd == "check":
            out, code = check(args, transport, sleep, monotonic)
        elif args.cmd == "sync":
            out, code = sync(args, transport, sleep, monotonic, clock)
        elif args.cmd == "report":
            out, code = report(args, clock)
        elif args.cmd == "sales":
            out, code = sales_cmd(args, transport, sleep, monotonic, clock)
        elif args.cmd == "link":
            out, code = link_review(args) if args.action == "review" else link_suggest(args)
        elif args.cmd == "batch":
            out, code = batch_cmd(args, transport, sleep, monotonic)
        elif args.cmd == "item":
            out, code = item(args, transport, sleep, monotonic, clock)
        elif args.cmd == "session":
            out, code = session_cmd(args)
        else:
            out, code = status(args)
    except Stop as stop:
        out, code = stop.out, stop.code
    except Exception as exc:  # noqa: BLE001 - the class name only: a foreign message could carry a path or a value
        out, code = {"result": "error", "error": type(exc).__name__}, 1
    print(json.dumps(out, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
