"""HASS-LINK: the private link table and Mike's one-yes link draft (docs/hass/CLOVER.md section 2, "The link").

Cache and local products only: no token, no network, no editor call, so a link or unlink never sets a website word. Only an EXACT name
(mapper.norm_name) on exactly one unlinked active site product and exactly one unlinked till item is suggested; two-sided clashes and
one-sided items are listed and never linked. Files are private (folder 0700, files 0600, atomic replace).
"""
import fcntl
import hashlib
import json
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from hass.clover import cache, reports
from hass.clover.mapper import norm_name

DRAFT = "link-draft.json"
RECEIPTS = "link-reviews.json"   # what each applied list changed, row by row: the undo and the crash recovery
NOTES = "link-notes.json"   # {product id: {"why", "cloverId"?, "note"?}}: why an active product has no link of its own


def _ident(item, group):
    """A till item's label inside its same-name group: its SKU only if nonempty and no other item has that SKU (or id), else its item id."""
    sku = (item.sku or "").strip().lower()
    return item.sku.strip() if sku and not any(sku in ((o.sku or "").strip().lower(), o.id.lower()) for o in group if o is not item) else item.id


def _labels(products, items):
    """One label per member of a same-name group (site products, then till items), distinct over the whole group: a site product's id, a
    till item's SKU-or-id; any label equal to another's (either side) becomes "site <id>" / "till <item id>"."""
    raw = [(p["id"], f"site {p['id']}") for p in products] + [(_ident(i, items), f"till {i.id}") for i in items]
    out = [pre if sum(r.lower() == o.lower() for o, _ in raw) > 1 else r for r, pre in raw]
    if len({o.lower() for o in out}) < len(out):   # a plain label that equals a prefixed one: prefix them all
        out = [pre for _, pre in raw]
    assert len(set(out)) == len(out), out
    return out


def holders(items, links):
    """{product id: till item id} for every link that resolves to an item, resolved as mapper.match resolves them: products in id order,
    the stored cloverId first, else the one till item with the link's SKU, and an item already held by an earlier link is never held
    twice. A product whose link is missing from the result holds nothing (its item is gone, or another product's link got there first)."""
    by_id, by_sku, held, out = {i.id for i in items}, {}, set(), {}
    for i in items:
        if i.sku:
            by_sku.setdefault(i.sku.casefold(), []).append(i.id)
    for pid in sorted(links):
        v = links[pid]
        if not isinstance(v, dict):
            continue
        same = by_sku.get(str(v.get("sku", "")).casefold(), [])
        if v.get("cloverId") in by_id and v["cloverId"] not in held:
            held.add(v["cloverId"]); out[pid] = v["cloverId"]
        elif len(same) == 1 and same[0] not in held:
            held.add(same[0]); out[pid] = same[0]
    return out


def reserved(items, links):
    """Till item ids that existing links already hold (see holders), so a recreated till item (new id, same SKU) stays held by its old
    link and is never offered or linked again."""
    return set(holders(items, links).values())


def _checked(content, links):
    """Refuse a malformed catalog or link table by one fixed name, before anything is read further or written (no value is echoed)."""
    products = content.get("products") if isinstance(content, dict) else None
    if not isinstance(links, dict) or not isinstance(products, list) or not all(
            isinstance(p, dict) and isinstance(p.get("id"), str) and isinstance(p.get("name"), str) for p in products):
        raise ValueError("link inputs")
    return products


def suggest(snapshot, content, links):
    """(pairs {product id: link}, clashes, site_only, till_only): the last three list EVERY item left over, never linked. A name on both
    sides with more than one item on either side is a clash and lists all its site products and till items. A name shared by several
    items carries a label unique in its whole group (see _labels); a name with one item stays plain. A malformed catalog or link table
    raises ValueError("link inputs"), so draft() and apply() write nothing."""
    products = _checked(content, links)
    taken = reserved(snapshot.items, links)
    site, till = {}, {}
    for p in products:
        if p.get("status") == "active" and p["id"] not in links:
            site.setdefault(norm_name(p["name"]), []).append(p)
    for i in snapshot.items:
        if i.id not in taken:
            till.setdefault(norm_name(i.name), []).append(i)
    pairs, rows = {}, ([], [], [])   # rows: clashes, site only, till only
    for name in sorted(site.keys() | till.keys()):
        ps, items = site.get(name, []), till.get(name, [])
        if len(ps) == 1 == len(items):
            pairs[ps[0]["id"]] = {"cloverId": items[0].id, **({"sku": items[0].sku} if items[0].sku else {})}
            continue
        ids = _labels(ps, items)
        rows[0 if ps and items else 1 if ps else 2].extend(
            f"{n} ({i})" if len(ids) > 1 else n for n, i in zip([p["name"] for p in ps] + [i.name for i in items], ids))
    return (pairs, *rows)


def _writable(path):
    cache._private_dir(path.parent, True)
    if path.exists() or path.is_symlink():
        st = path.lstat()
        if not path.is_file() or path.is_symlink() or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1:
            raise cache.CacheUnsafe("links")


def write(path, value):
    """Atomic private write of a JSON value or text; an existing destination that is not our private regular file is refused."""
    path = Path(path)
    _writable(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".link-")   # created 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(value if isinstance(value, str) else json.dumps(value, sort_keys=True))
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def table(state):
    return Path(state) / "clover" / "links.json"


def _fields(row, need, may=()):
    if not isinstance(row, dict) or not need <= row.keys() <= need | set(may) or not all(isinstance(v, str) and v.strip() for v in row.values()):
        raise ValueError("link review: shape")
    return row


def reviewed(doc, snapshot, content, links):
    """(pairs, notes) from a list a person checked: {"pairs": [{site, siteName, till, tillName}], "unlinked": [{site, siteName, why, till?,
    tillName?, note?}]}. Both names must still be the ones the reviewer saw, so a renamed or replaced item stops the whole list. A till
    item is held once; a product appears once. Any fault raises ValueError with a fixed reason and the caller writes nothing."""
    products = {p["id"]: p for p in _checked(content, links) if p.get("status") == "active"}
    till = {i.id: i for i in snapshot.items}
    if not isinstance(doc, dict) or doc.keys() != {"pairs", "unlinked"} or not all(isinstance(v, list) for v in doc.values()):
        raise ValueError("link review: shape")
    pairs, notes, held = {}, {}, {cid: pid for pid, cid in holders(snapshot.items, links).items()}
    for row, linked in [(r, True) for r in doc["pairs"]] + [(r, False) for r in doc["unlinked"]]:
        row = _fields(row, {"site", "siteName", "till", "tillName"}) if linked else _fields(
            row, {"site", "siteName", "why"} | ({"till", "tillName"} if isinstance(row, dict) and row.get("why") == "shared" else set()),
            ("till", "tillName", "note"))
        pid, cid = row["site"], row.get("till")
        if pid in pairs or pid in notes:
            raise ValueError("link review: product twice")
        if pid not in products or norm_name(products[pid]["name"]) != norm_name(row["siteName"]):
            raise ValueError("link review: site item changed")
        if cid is not None and (cid not in till or norm_name(till[cid].name) != norm_name(row.get("tillName", "")) or till[cid].hidden):
            raise ValueError("link review: till item changed")
        if not linked:
            if row["why"] not in reports.WHY:
                raise ValueError("link review: reason")
            if pid in links:
                raise ValueError("link review: already linked")
            notes[pid] = {"why": row["why"], **({"cloverId": cid} if cid else {}), **({"note": row["note"]} if "note" in row else {})}
            continue
        if held.setdefault(cid, pid) != pid:
            raise ValueError("link review: till item held twice")
        pairs[pid] = {"cloverId": cid, **({"sku": till[cid].sku} if till[cid].sku else {})}
        if pid in links and links[pid] != pairs[pid]:
            raise ValueError("link review: already linked")
    return pairs, notes


@contextmanager
def locked(state):
    """The one lock every link writer holds from its read to its last write: `link review`, `link all`, `link X to`, `unlink X`."""
    folder = Path(state) / "clover"
    cache._private_dir(folder, True)
    fd = os.open(folder / "links.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1:
            raise cache.CacheUnsafe("links")
        fcntl.flock(fd, fcntl.LOCK_EX)
        settle(state)
        yield
    finally:
        os.close(fd)


def _receipts(state):
    """{code: {"state": "started"|"done", "undoes"?: code, "links"|"notes": {product id: [before, after]}}}; None stands for no entry."""
    try:
        return json.loads(reports._read_regular(Path(state) / "clover" / RECEIPTS))
    except FileNotFoundError:
        return {}


def _files(state):
    return {"links": table(state), "notes": Path(state) / "clover" / NOTES}


def _present(state):
    return {"links": reports.read_links(state), "notes": reports.read_notes(state)}


def settle(state):
    """Under the lock: finish a change whose receipt was written but not closed (a crash or a failed write in between). Each row moves
    only from exactly its recorded before to its after, so running it again changes nothing and a newer value stays."""
    receipts = _receipts(state)
    for r in receipts.values():
        if r["state"] == "started":
            now = _present(state)
            for kind, path in _files(state).items():
                new = dict(now[kind])
                for pid, (before, after) in r[kind].items():
                    if new.get(pid) == before:
                        new.pop(pid, None) if after is None else new.update({pid: after})
                if new != now[kind]:
                    write(path, new)
            r["state"] = "done"
            write(Path(state) / "clover" / RECEIPTS, receipts)


def review(state, snapshot, content, doc=None, undo=None, confirm=None):
    """Counts and a confirm code; with that code, write exactly this list, or take back the applied list with the code ``undo``. Reads
    and writes under the lock. The code covers every row's before and after, all present links and reasons and how many lists were applied
    before, so any change in between asks for a new look and the same list applied again later gets a code, and an undo, of its own. A row that already is as wanted is not ours and undo leaves it; so is a row somebody changed after us."""
    with locked(state):
        now, receipts = _present(state), _receipts(state)
        if undo is None:
            pairs, notes = reviewed(doc, snapshot, content, now["links"])
            want = {"links": pairs, "notes": {**{p: None for p in pairs}, **notes}}
            change = {k: {p: [now[k].get(p), v] for p, v in want[k].items() if now[k].get(p) != v} for k in want}
        else:
            if undo not in receipts or any(r.get("undoes") == undo for r in receipts.values()):
                raise ValueError("link review: nothing to undo")
            change = {k: {p: [after, before] for p, (before, after) in receipts[undo][k].items() if now[k].get(p) == after} for k in now}
        code = hashlib.sha256(json.dumps([change, undo, now, len(receipts)], sort_keys=True).encode()).hexdigest()[:12]
        count = {"links": len(change["links"]), "reasons": len(change["notes"]), "confirm": code}
        if not any(change.values()):
            return {"result": "nothing", **count}
        if confirm != code:
            return {"result": "ready" if confirm is None else "stale", **count}
        for path in _files(state).values():
            _writable(path)                                    # refuse before the first write, not between two
        receipts[code] = {"state": "started", **({"undoes": undo} if undo else {}), **change}
        write(Path(state) / "clover" / RECEIPTS, receipts)
        settle(state)
        return {"result": "undone" if undo else "linked", **count}


def draft(state, snapshot, content, links):
    """Save the draft (code, the cache's as-of, every pair) and a private list for Mike to read; (code, *suggest())."""
    found = suggest(snapshot, content, links)
    as_of = snapshot.fetched_at.isoformat()
    code = hashlib.sha256(json.dumps([found[0], as_of], sort_keys=True).encode()).hexdigest()[:8]
    write(Path(state) / "clover" / DRAFT, {"code": code, "asOf": as_of, "pairs": found[0]})
    names = {p["id"]: p["name"] for p in content["products"]}
    sections = (("Will link: link all " + code, [f"{names[pid]} ({pid}) = {v['cloverId']}" for pid, v in found[0].items()]),
                ("Same name more than once (name the SKU: link X to SKU)", found[1]), ("On the site, not on the till", found[2]),
                ("On the till, not on the site", found[3]))
    write(Path(state) / "clover" / "reports" / "link-suggest.md", "\n".join(
        f"## {h} ({len(rows)})\n\n" + "".join(f"- {reports._safe(r)}\n" for r in rows) + "\n" for h, rows in sections))
    return (code, *found)


def apply(state, code, snapshot, content, links):
    """('ok', pairs written under this one yes), ('unknown', 0: no waiting draft has that code) or ('stale', 0: the cache changed since
    the draft, or a pair is no longer an exact unlinked match). Anything but 'ok' writes nothing."""
    try:
        d = json.loads(reports._read_regular(Path(state) / "clover" / DRAFT))
        known = d["code"] == code and bool(d["pairs"])
    except Exception:  # noqa: BLE001 - no or unreadable draft: nothing to apply
        known = False
    if not known:
        return "unknown", 0
    now = suggest(snapshot, content, links)[0]
    if d["asOf"] != snapshot.fetched_at.isoformat() or any(now.get(pid) != v for pid, v in d["pairs"].items()):
        return "stale", 0
    write(table(state), {**links, **d["pairs"]})
    (Path(state) / "clover" / DRAFT).unlink()
    return "ok", len(d["pairs"])
