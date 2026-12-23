"""Fixture-qualified till engine. No chat wiring or site apply; ambiguous intents are never replayed."""
import json
import re
import secrets
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from hass.clover import admission, batch, drafts as d
from hass.clover.client import CloverError, CloverNotFound, SessionEnded
from hass.clover.credential import load_token, load_write_token
from hass.clover.journal import Journal
from hass.clover.mapper import norm_name, parse_item, format_quantity

REFUSED = "I can read the till but I can't change it yet."
NOT_OWNER = "I only change the till for the owner, in his own chat. Nothing was changed."
IMAGE = re.compile(r"[0-9a-f]{64}")


def _read_only_check():
    raise SessionEnded("the shared key needs an attended TESTITEM admission")


def _preview_only():
    raise SessionEnded("a till preview cannot send a change")


def _stored(draft, image_sha256=None, session=None):
    """The journal's draft text. The routine's listing photo (sha256 hex) is part of it, so G's yes binds that picture too.
    In an attended session the issuing session's id is part of it too: its code is good only in that session."""
    stored = draft.to_dict()
    if image_sha256 is not None:
        if not isinstance(image_sha256, str) or not IMAGE.fullmatch(image_sha256) or draft.kind != "create_item":
            raise d.DraftRefused("That picture can't be tied to this till change, so nothing was prepared.")
        stored["image_sha256"] = image_sha256
    if session is not None:
        stored["session"] = session["id"]
    return json.dumps(stored)


class CreateUnverified(Exception):
    """The create went out but its receipt does not name a NEW item with the drafted SKU: no dependent write is sent."""


class _Moved(SessionEnded):
    """The last look, before any byte of the write, did not find the item as approved. Its message is the owner's answer."""


CHANGED = "The till changed; ask for a fresh draft and approve its new code."


def _compared_values(entry, raw):
    item = parse_item(raw)
    if entry.get("kind") == "take_off" and not item.removal_flags_known:
        return {}  # no full readback on take-off or undo, never journal the mapper's display defaults as observed
    values = {"price": item.price_cents, "stock": None if item.stock is None else format_quantity(item.stock),
              "sku": item.sku, "hidden": item.hidden, "name": item.name, "available": item.available,
              "autoManage": item.auto_manage}
    if entry.get("kind") == "create_item" and entry["after"].get("priceType") == "PER_UNIT":
        values.update(priceType=raw.get("priceType"), unitName=raw.get("unitName"))
    if entry.get("kind") == "set_cost":   # no answer from the till about the cost is None, never 0
        values["cost"] = item.cost_cents
    if entry.get("kind") == "set_unit":   # the till's own word for it, never the mapper's default; a unit left on an item sold each means nothing
        values.update(priceType=raw.get("priceType"), unitName=item.unit_name)
    return values


class ApplyEngine:
    rows_now = None   # the attended sender's own look at the current `listRows` (cli.sender_engine): it runs longer than a setting may last

    def __init__(self, state, config, client_factory, *, mike, g=None, g_is_owner=False, clock=time.time, attended=False):
        self.config, self.factory, self.clock = config, client_factory, clock
        self.owners = {mike} | ({g} if g_is_owner and g else set())  # explicit (sender, private chat) pairs
        self.journal = Journal(state, config)
        # C-FIX: the host's live engine writes only inside an attended session, one admission per yes (hass/clover/admission.py)
        self.session = admission.SessionGate(self.journal, config, client_factory, clock) if attended else None

    def _client(self):
        if not self.config.writes_allowed:
            raise d.DraftRefused(REFUSED)
        if self.config.single_key_testitem:
            return self.factory(load_token(self.config.token_file), check=_read_only_check)
        return self.factory(load_write_token(self.config))

    def _preview_client(self, preview_session, *, undo=None):
        """Draft discovery needs live reads, not write authority, even if the configured read key is over-scoped."""
        if self.session is not None and preview_session is None:
            raise d.DraftRefused(admission.ENDED)
        client = self.factory(load_token(self.config.token_file), check=_preview_only)

        def before():
            try:
                with self.journal.locked() as db:
                    sess = self._preview_gate(db, undo, preview_session)
                    # Repeat lock-free markers after the slower settings and budget checks;
                    # the operator does not wait for this journal lock to assert a veto.
                    if sess is not None and not admission.preview_still_open(self.journal, sess, self.clock):
                        raise d.DraftRefused(admission.ENDED)
            except d.DraftRefused as exc:
                raise SessionEnded(str(exc)) from None

        return client._guard_reads(before) if self.session is not None else client

    def _preview_start(self, sender, chat, *, undo=None):
        if (sender, chat) not in self.owners or ";+;" in chat:
            raise d.DraftRefused(NOT_OWNER)
        with self.journal.locked() as db:
            sess = self._gate(db, undo)
        return sess["id"] if sess else None

    def _preview_gate(self, db, undo, preview_session):
        sess = self._gate(db, undo)
        if preview_session is not None and (sess is None or sess["id"] != preview_session):
            raise d.DraftRefused("That till session changed while I was reading. Please ask again in the open session.")
        return sess

    def _day(self):
        return datetime.fromtimestamp(self.clock(), ZoneInfo("America/Los_Angeles")).date().isoformat()

    def offer(self, draft, *, sender, chat, image_sha256=None, preview_session=None):
        if (sender, chat) not in self.owners or draft.site_ops:
            raise d.DraftRefused("Owner-only till draft; site bundles require the existing site apply path.")
        return self._offer(draft, sender, chat, image_sha256, preview_session)

    def _offer(self, draft, sender, chat, image_sha256, preview_session=None):
        with self.journal.locked() as db:
            sess = self._preview_gate(db, draft.undo_of, preview_session)
            stored = _stored(draft, image_sha256, sess)
            if self.config.single_key_testitem:
                admission.check_testitem(db, json.loads(stored))
            now = self.clock()
            if draft.kind == "set_price" and not draft.undo_of and not draft.site_ops:
                # Re-show only the exact forward price preview, including its item base and session.
                row = db.execute("SELECT code FROM changes WHERE sender=? AND chat=? AND status='draft'"
                                 " AND expires>? AND draft=? ORDER BY expires,code LIMIT 1",
                                 (sender, chat, now, stored)).fetchone()
                if row is not None:
                    return row[0], draft.render(row[0])
            code = secrets.token_hex(4)
            db.execute("INSERT INTO changes VALUES(?,?,?,?,?,'draft',NULL,NULL)",
                       (code, stored, sender, chat, now + 600))
        return code, draft.render(code)

    def _gate(self, db, undo):
        """Returns the open attended session (None without one); its id goes into every draft offered in it. CL2a-2: the
        chat worker sees it from the journal (enough to draft and hand over); only the sender may send (admit)."""
        if not self.config.writes_allowed or (self.config.single_key_testitem and self.session is None):
            raise d.DraftRefused(REFUSED)
        sess = None
        if self.session is not None:
            sess = self.session.require_open(db) if self.session.holds() else self.session.visible(db)
        if db.execute("SELECT 1 FROM meta WHERE k='paused'").fetchone():
            raise d.DraftRefused("Till changes are paused.")
        if not undo:
            d._gate(self.config, self.journal.used(db, self._day()))  # includes uncertain/failed attempts, conservatively
        return sess

    def handle(self, text, *, sender, chat, edited=False, reaction=False, group=False, started=None):
        if (sender, chat) not in self.owners or edited or reaction or group:
            raise d.DraftRefused("Only an owner's original private message can approve a till change.")
        if self.session:   # 699-R2: before the lock and every journal read; a handed-over yes keeps the chat's instant
            started = self.session.started() if started is None else min(started, self.session.started())
        if self.session and not self.session.holds() and text != "stop changes":
            return self._hand_off(text, sender, chat, started)   # CL2a-2: only the foreground sender sends
        with self.journal.locked() as db:
            if text == "stop changes":
                db.execute("INSERT OR REPLACE INTO meta VALUES('paused','1')")
                return "Till changes are paused."
            row = db.execute("SELECT * FROM changes WHERE code=? AND sender=? AND chat=?", (text.removeprefix("yes "), sender, chat)).fetchone()
            if not text.startswith("yes ") or row is None or row["status"] != "draft" or row["expires"] <= self.clock():
                raise d.DraftRefused("That is not a current till approval code.")
            entry = json.loads(row["draft"])
            if entry["kind"] == batch.KIND:
                return batch.run(self, db, row["code"], row["draft"], started)
            self._gate(db, entry["undo_of"])
            admitted = self.session.admit(db, row["code"], row["draft"], started) if self.session else None
            client = admitted.client if admitted else self._client()
            db.execute("UPDATE changes SET status='intent',day=? WHERE code=?", (self._day(), row["code"]))
            draft = d.Draft(**{k: entry[k] for k in d.Draft.__dataclass_fields__})
            item_id = draft.item_id
            sent = 0
            before = None   # the till's item ids before a create: its receipt must name none of them

            def look():
                fresh = parse_item(client.get_item(item_id))
                if fresh.id != item_id or d.is_stale(draft, fresh) or not self._still_created_item(db, entry, fresh):
                    raise d.DraftRefused(CHANGED)

            def last_look():   # right before the write, with the connection up. One round trip stays open: Clover has no conditional write
                try:
                    look()
                except d.DraftRefused as refusal:
                    raise _Moved(str(refusal)) from None
                except Exception:  # noqa: BLE001 - no answer is no proof, and nothing was sent
                    raise _Moved("I couldn't read the till right before the change, so nothing was sent. Please ask again.") from None
            try:
                if item_id:
                    look()
                sku = entry["after"].get("sku")
                if sku and (draft.kind == "set_sku" or not item_id):
                    listed = client.list_items()
                    before = {i.get("id") for i in listed}
                    if self.config.single_key_testitem and any(norm_name(i.get("name") or "") == "testitem" for i in listed):
                        raise d.DraftRefused("TESTITEM already exists on the till. Nothing was changed; reconcile it first.")
                    if any(i.get("id") != item_id and any(
                            (i.get(field) or "").casefold() == sku.casefold() for field in ("sku", "code"))
                           for i in listed):
                        raise d.DraftRefused("That SKU is now taken; ask for a fresh draft.")
                if admitted:
                    admitted.spend()
                for request in draft.requests:
                    payload = json.loads(json.dumps(request["json"]).replace("{newItemId}", item_id or "{newItemId}"))
                    path = request["path"].replace("{newItemId}", item_id or "{newItemId}")   # a counted create's count
                    try:
                        result = client.write(request["method"], path, payload, last=last_look if entry["item_id"] else None)
                    except CloverError as exc:
                        if self.config.single_key_testitem and exc.status in (401, 403):
                            raise d.DraftRefused("Clover would not let me make the TESTITEM change. Don't send it again; the key may not be allowed to change the till.") from None
                        raise
                    finally:
                        sent += 1
                    if path == "/items":
                        item_id = None   # until verified, a dependent write has no target
                        item_id = self._verified_create(client, entry, result, before)
                if draft.kind == "delete_item":   # AGE-2237: proof is the single-item read finding nothing (or Clover's deleted flag)
                    return self._deleted(db, row["code"], entry, client)
                raw = client.get_item(item_id)
                if not entry["item_id"] and not self._new_item(raw, item_id, before):
                    return self._unproved_create(db, row["code"], entry, raw, before)   # C-FIX-S item 1: never trust the reply id
                status = "applied" if self._matches(entry, raw) else "failed"
                wrong_item = bool(entry["item_id"]) and raw.get("id") != entry["item_id"]
                result = None if wrong_item else self._result(entry, raw, mismatch=status == "failed")
                self.journal.settle(db, row["code"], status, result)
                return status
            except CreateUnverified:
                return self._read_back(db, row["code"], entry, client, None, before)   # by the drafted SKU; nothing more is sent
            except SessionEnded as ended:
                if sent <= 1:   # refused at the spend or before the first write's bytes: nothing reached the till
                    if admitted:
                        admitted.void()
                    self.journal.settle(db, row["code"], "failed")
                    raise d.DraftRefused(str(ended) if isinstance(ended, _Moved) else admission.ENDED) from None
                return self._read_back(db, row["code"], entry, client, item_id, before)
            except d.DraftRefused:
                if admitted:
                    admitted.void()
                self.journal.settle(db, row["code"], "failed")
                raise
            except Exception:
                if admitted:
                    return self._read_back(db, row["code"], entry, client, item_id, before)
                return "uncertain"  # leave intent durable; never resend even if the call succeeded

    def _hand_off(self, text, sender, chat, started):
        """CL2a-2: this process (the chat worker) cannot send. The same checks as a direct yes, then the yes goes to the one
        attended sender through the journal; its outcome comes back the same way (hass/clover/sender.py)."""
        from hass.clover import sender as snd
        with self.journal.locked() as db:
            code = text.removeprefix("yes ")
            row = db.execute("SELECT * FROM changes WHERE code=? AND sender=? AND chat=?", (code, sender, chat)).fetchone()
            if not text.startswith("yes ") or row is None or row["status"] != "draft" or row["expires"] <= self.clock():
                raise d.DraftRefused("That is not a current till approval code.")
            self._gate(db, json.loads(row["draft"])["undo_of"])
            snd.hand_off(self.journal, db, text, sender, chat, code, started)
        return snd.wait_result(self.journal, code, started)

    def _read_back(self, db, code, entry, client, item_id, before=None):
        """C-FIX: an uncertain admitted change is read back once (reads are not gated) and NEVER resent: applied only when the
        till shows exactly the approved item, else uncertain with what was read (the item id, when exactly one was found).
        #691 RETURN 2 item 1: for a create, an item found by the drafted SKU counts only if its id was NOT in the pre-write
        listing (`before`). Any other find - a pre-existing id, or no listing at all - settles uncertain with NO result, so it is
        never applied and never an undo/reverse target; what was read goes to a separate diagnostic meta row only."""
        if entry.get("kind") == "delete_item":
            return self._deleted(db, code, entry, client)
        try:
            found = [client.get_item(item_id)] if item_id else client.find_by_sku(entry["after"].get("sku") or "")
        except Exception:  # noqa: BLE001 - the till can't be read now: stays uncertain, nothing resent
            found = []
        raw = found[0] if len(found) == 1 else None
        if raw is not None and not entry["item_id"] and not self._new_item(raw, item_id, before):
            return self._unproved_create(db, code, entry, raw, before)
        if raw is not None and self._matches(entry, raw):
            self.journal.settle(db, code, "applied", self._result(entry, raw))
            return "applied"
        self.journal.settle(db, code, "uncertain", None if raw is None else self._result(entry, raw, mismatch=True))
        return "uncertain"

    def _deleted(self, db, code, entry, client):
        """AGE-2237: a permanent delete is applied only when a single-item read (never the list call, which can lag) of
        exactly that id answers not-found, or answers the item with Clover's `deleted` flag set. Anything else - the item
        still there, or no answer - is uncertain: nothing is resent. The journal keeps the snapshot (`before`) either way."""
        try:
            raw = client.get_item(entry["item_id"])
            gone = raw.get("deleted") is True if isinstance(raw, dict) and raw.get("id") == entry["item_id"] else None
        except CloverNotFound:
            gone = True
        except Exception:  # noqa: BLE001 - the till can't be read now: uncertain, never resent
            gone = None
        status = "applied" if gone else "uncertain"
        self.journal.settle(db, code, status, {**entry, "result_item_id": entry["item_id"], "result_base": None,
                                               "read_back": "not-found" if gone else "still-there" if gone is False else "unread"})
        return status

    @staticmethod
    def _new_item(raw, verified, before):
        """C-FIX-S item 1 (#691 RETURN 3): a create's read is proof only for an id that was NOT on the till before the create
        (`before`, the pre-write listing) and only for exactly the verified receipt id; with no verified id nothing proves a
        create (699 RETURN item 4). Every create settlement - the final read, the uncertain read-back with or without an id -
        goes through this one check."""
        rid = raw.get("id") if isinstance(raw, dict) else None
        return (isinstance(rid, str) and bool(rid) and before is not None and rid not in before
                and verified is not None and rid == verified)   # 699 RETURN item 4: no verified receipt id = no proof

    def _unproved_create(self, db, code, entry, raw, before):
        """An unproved create settles uncertain with NO result: never applied, never an undo/reverse target. What was read
        goes to a separate diagnostic meta row only."""
        observed = {"item_id": raw.get("id") if isinstance(raw, dict) else None,
                    "preexisting": before is not None and isinstance(raw, dict) and raw.get("id") in before,
                    "read_back": {k: v for k, v in _compared_values(entry, raw).items() if k in entry["after"]}}
        db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("observed:" + code, json.dumps(observed)))
        self.journal.settle(db, code, "uncertain", None)
        return "uncertain"

    @staticmethod
    def _verified_create(client, entry, receipt, before):
        """#691 RETURN item 1: the create receipt's id is trusted for a dependent count/category write only when it names an item
        that was NOT on the till before (the pre-write listing) and a fresh read of exactly that id shows the drafted SKU."""
        new_id = receipt.get("id") if isinstance(receipt, dict) else None
        sku = entry["after"].get("sku")
        if not isinstance(new_id, str) or not new_id or before is None or new_id in before or not sku:
            raise CreateUnverified
        fresh = parse_item(client.get_item(new_id))
        if fresh.id != new_id or fresh.sku != sku:
            raise CreateUnverified
        return new_id

    @staticmethod
    def _still_created_item(db, entry, fresh):
        """A reverse of a create (undo_of = that create's change_id) applies only to the item its receipt journalled: the same
        result_item_id AND the same SKU, read live at the yes. Timestamps alone are not trusted to show a SKU change."""
        if not entry.get("undo_of"):
            return True
        made = db.execute("SELECT status, result FROM changes WHERE result IS NOT NULL AND json_extract(result,'$.kind')='create_item'"
                          " AND json_extract(result,'$.change_id')=?", (entry["undo_of"],)).fetchone()
        if made is None:
            return True   # not the reverse of a create: the ordinary stale check above is the guard
        if made[0] != "applied":
            return False  # #691 RETURN 2 item 1: an unproved (uncertain) create is never a reverse target
        made = json.loads(made[1])
        sku = made["after"].get("sku")
        return fresh.id == made.get("result_item_id") == entry["item_id"] and bool(sku) and fresh.sku == sku

    @staticmethod
    def _matches(entry, raw):
        if entry["item_id"] and raw.get("id") != entry["item_id"]:
            return False  # an existing-item change is bound to the approved item id
        values = _compared_values(entry, raw)
        categories = {e["id"] for e in raw.get("categories", {}).get("elements", [])}
        # A take-off writes only the changed flags, but promises the full state, including on undo.
        expected = {**d.TAKEN_OFF, **entry["after"]} if entry["kind"] == "take_off" else entry["after"]
        return all(values.get(k) == v for k, v in expected.items()) and all(
            r["json"]["elements"][0]["category"]["id"] in categories for r in entry["requests"] if r["path"] == "/category_items")

    @staticmethod
    def _result(entry, raw, *, mismatch=False):
        item = parse_item(raw)
        result = {**entry, "result_item_id": raw["id"], "result_base": d._base(item)}
        if mismatch:
            # Keep the approved `after` intact; record only the checked facts
            # from the existing read-back, never the full response.
            observed = {key: value for key, value in _compared_values(entry, raw).items() if key in entry["after"]}
            if any(r["path"] == "/category_items" for r in entry["requests"]):
                observed["categories"] = [e["id"] for e in raw.get("categories", {}).get("elements", [])
                                          if isinstance(e["id"], str)]
            result["read_back"] = observed
        return result

    def reconcile(self, code, *, sender, chat):
        """Durable approval hook: inspect under the journal lock, never resend an intent.

        Settled results need only an outbox outcome. An interrupted intent stays
        explicitly uncertain for attended reconciliation, even if no call ran.
        """
        with self.journal.locked() as db:
            row = db.execute("SELECT * FROM changes WHERE code=? AND sender=? AND chat=?", (code, sender, chat)).fetchone()
            if row is None or (sender, chat) not in self.owners:
                return "held", False
            status = row["status"]
            if status == "intent":
                self.journal.settle(db, code, "uncertain")
                status = "uncertain"
            return status, bool(json.loads(row["draft"]).get("site_ops"))

    def recover(self):
        with self.journal.locked() as db:
            client = self._client()
            for row in db.execute("SELECT * FROM changes WHERE status='intent'").fetchall():
                entry = json.loads(row["draft"])
                if entry.get("kind") == "delete_item":   # AGE-2237: settled by the single-item read, never resent
                    self._deleted(db, row["code"], entry, client)
                    continue
                # #691 RETURN 2 item 1: an interrupted create has no pre-write listing here, so a SKU find can't prove the item is
                # new; it stays uncertain with no result (never an undo target) for the attended check by hand.
                candidates = [client.get_item(entry["item_id"])] if entry["item_id"] else []
                raw = candidates[0] if len(candidates) == 1 else None
                applied = raw is not None and self._matches(entry, raw)
                self.journal.settle(db, row["code"], "applied" if applied else "uncertain", self._result(entry, raw) if applied else None)

    def settle_deletes(self):
        """AGE-2237 RETURN 2: a delete interrupted by STOP, close or a dead sender is left `uncertain` by the supervisor's
        reconcile (sender._reconcile). The next attended sender settles each such delete that was never read back with ONE
        single-item read (`_deleted`): applied when that id is gone, else uncertain with what was read. Nothing is resent.
        Returns the number of rows read."""
        with self.journal.locked() as db:
            rows = db.execute("SELECT code, draft FROM changes WHERE status='uncertain'"
                              " AND json_extract(draft,'$.kind')='delete_item'"
                              " AND (result IS NULL OR result='null' OR json_extract(result,'$.read_back')='unread')").fetchall()
            if not rows:
                return 0
            client = self._client()
            for row in rows:
                self._deleted(db, row["code"], json.loads(row["draft"]), client)
        return len(rows)

    def undo(self, code, *, sender, chat):
        if (sender, chat) not in self.owners or ";+;" in chat:
            raise d.DraftRefused("Owner only.")
        if (back := batch.undo(self, code, sender=sender, chat=chat)) is not None:
            return back
        with self.journal.locked() as db:
            row = db.execute("SELECT result FROM changes WHERE code=? AND status='applied' AND sender=? AND chat=?",
                             (code, sender, chat)).fetchone()
            if not row:
                raise d.DraftRefused("There is no till change here that I can undo.")
            sess = self._gate(db, code)
            entry = json.loads(row[0])
        preview_session = sess["id"] if sess else None
        current = None if entry["kind"] == "delete_item" else parse_item(self._preview_client(preview_session, undo=code).get_item(entry["result_item_id"]))
        draft = d.build_undo(entry, current, self.config)
        return self.offer(draft, sender=sender, chat=chat, preview_session=preview_session)
