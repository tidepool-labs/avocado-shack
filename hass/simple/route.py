"""AGE-2036: the simple, AI-first owner-chat path (host.json "brain": "simple").

G, 2026-12-08: "we should instead focus on just delivering to the LLM and then it knows generally the things that we try to
do and it could just go ahead and get it done" ... "a standard set of operating rules, frameworks, designs, templates,
skills, procedures, etc., so we could have consistent changes each time".

How one owner message is handled (``take``):
 1. RAILS FIRST, in code, unchanged. Exact words never reach the model, and the classic code answers them the same way
    every time: yes/no/cancel (with or without a code), stop/resume, undo, status, help, till codes, unknown codes.
    Duplicates, other people, edits and echoes are settled before this point.
 2. Photos are fetched, checked and stored exactly as the classic photo path does.
 3. ONE brain call (hass/simple/brain.py) gets the text, every photo, the open request, a shop summary and the
    playbooks, and answers with one action.
 4. Code checks the fields against the playbook's schema (hass/simple/playbooks.py), and the playbook's executor
    (hass/simple/executors.py) turns them into editor ops. Those ops go through the same editor.prepare, live content
    gate, preview card, exact `yes <code>`, undo and daily caps as every other change. Cost and quantity are kept in the
    private intake record only.
 5. A failed or unusable brain call returns None: the message then goes the classic way, so nothing is lost.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timedelta

from hass import house_style, live_policy, media, photo_polish, weekly
from hass.content_model import active_specials, load_content, shop_today
from hass.simple import brain as brain_mod, executors, letters, playbooks as pb_mod, private

STATE = "CREATE TABLE IF NOT EXISTS simple_requests (chat TEXT PRIMARY KEY, state_json TEXT NOT NULL, updated_at TEXT NOT NULL)"
KEEP_MINUTES = 60   # an open request older than this is forgotten (as the classic open request)
MAX_TURNS = 8       # recent owner/Hass lines the model sees
MAX_PHOTOS = 4
TILL_OFF = "The till isn't connected here, so nothing was changed on it."
REPLACE_PHOTO = "That photo is already on the website. Please send a different photo for the new item."
_LISTING_FACTS = ("price", "unit", "cost", "qty", "supplier", "till_too")
_DISPLAY_VIEWS = ("front", "shelf_front", "loose")
DRAFTED = ("proposed", "needs-details", "question", "simple-reply", "shelf-question")


def enabled(conv) -> bool:
    return getattr(conv, "brain_mode", "classic") == "simple" and getattr(conv, "simple_brain", None) is not None


def rail_words(conv, msg, command) -> bool:
    """True when the classic code must answer this message exactly (never the model)."""
    from hass.conversation import parse_keyword, parse_unknown_code
    if msg.attachments > 0:
        return False
    text = msg.text.replace("\ufffc", "").strip()
    if command is not None and command[0] in ("post", "listing") and command[1] and len(command[1].split()) >= 2 and not (
            conv._listing_names_something(command[1]) if command[0] == "listing" else conv._post_names_something(command[1])):
        command = None  # a sentence ("post a notice: ...") is not the post/listing command: the classic path drops it too
    if not text or command is not None or parse_keyword(text) is not None or parse_unknown_code(text) is not None:
        return True
    till = getattr(conv, "till", None)
    try:
        return bool(till is not None and till.first(text, conv._asker, msg.chat))
    except Exception:  # noqa: BLE001 - an unreadable till journal: the classic path decides, as before
        return True


# -- the open request: one small private row per chat ------------------------------------------------------------------
def _load(conv, chat, now) -> dict:
    conv.db.execute(STATE)
    row = conv.db.execute("SELECT state_json, updated_at FROM simple_requests WHERE chat = ?", (chat,)).fetchone()
    if row is None:
        return {}
    try:
        state = json.loads(row[0])
        if now - datetime.fromisoformat(row[1]) > timedelta(minutes=KEEP_MINUTES):
            return {}
    except (ValueError, TypeError):
        return {}
    card = state.get("card")
    if card and conv._by_code(card, ("proposed",)) is None:  # approved, cancelled or expired: the request is finished
        state = {"turns": state.get("turns", [])}
    return state


def _save(conv, chat, state, now) -> None:
    conv.db.execute(STATE)
    conv.db.execute("INSERT OR REPLACE INTO simple_requests(chat, state_json, updated_at) VALUES (?, ?, ?)",
                    (chat, json.dumps(state, ensure_ascii=False, sort_keys=True), now.isoformat()))


def forget(conv, chat) -> None:
    """The owner said no/cancel: the open request (question or card) is dropped with it."""
    try:
        conv.db.execute(STATE)
        conv.db.execute("DELETE FROM simple_requests WHERE chat = ?", (chat,))
    except Exception:  # noqa: BLE001,S110 - the classic cancel still runs
        pass


def _drop_new_item(conv, chat, now):
    """AGE-4148 (12-14 live): a bare no while a new item is still being asked about (no card yet) drops that item and
    says so. Before, the classic path answered it with an older draft's timeout notice. Anything the classic no can
    target (a waiting or detail-waiting draft, its own open question, the shelf question) stays with the classic path."""
    state = _load(conv, chat, now)
    if state.get("playbook") != "add_product" or not state.get("question") or state.get("card"):
        return None
    if any(conv._mine(r) and conv._expiry(r) > now for r in conv._drafts("state IN ('proposed', 'needs-details')")):
        return None
    if conv._open_question(now) is not None or conv._shelf_ask(now) is not None:
        return None
    forget(conv, chat)
    conv._reply(ITEM_DROPPED)
    return "cancelled"


# -- photos: fetched, checked and stored as the classic photo path does -----------------------------------------------
def _store_photos(conv, msg, now, last_try, *, maximum=media.MAX_PHOTOS_PER_MESSAGE):
    from hass import conversation as cmod
    count = msg.attachments
    if not 1 <= count <= maximum:
        conv._reply(media.REPLIES["many"])
        return "attachment-many"
    try:
        fetch = getattr(conv.photos, "fetch_for_inbox", conv.photos.fetch)
        photos = fetch(msg.provider_id, count)
        if not isinstance(photos, list) or len(photos) != count or not all(isinstance(p, (bytes, bytearray)) for p in photos):
            raise ValueError("fetch")
    except media.Refused as exc:
        return conv._photos_refused([(getattr(exc, "position", 1), exc)], count)
    except Exception:  # noqa: BLE001 - never read without the photo: retried via the inbox, one reply on the last try
        if not last_try:
            raise cmod.AttachmentPending("fetch") from None
        conv._reply(cmod.FETCH_FAILED)
        return "attachment-failed"
    refused = []
    for position, data in enumerate(photos, 1):
        try:
            media.check_photo(data)
        except media.Refused as exc:
            refused.append((position, exc))
    if refused:
        return conv._photos_refused(refused, count)
    at = msg.received_at or now.isoformat()
    try:
        stored = media.store_originals(conv.settings["mediaRoot"], photos, received_at=at, source="owner-chat") if count > 1 else \
            [media.store_original(conv.settings["mediaRoot"], photos[0], received_at=at, source="owner-chat")]
    except media.BatchRefused as exc:
        return conv._photos_refused([(exc.position, exc)], count)
    except media.Refused as exc:
        return conv._photos_refused([(1, exc)], count)
    return stored


# -- AGE-2408: the house-style picture is made before a card that puts a photo on the site -----------------------------
_POLISH = {}  # sha -> (worker thread, monotonic deadline) for the house-style pictures this process started


def _budget():
    """Seconds one styled picture may take: the image call (photo_polish.TIMEOUT_S), then the fidelity gate that runs
    after it (photo_polish.GATE_S: match + OCR), plus 5 s for the store. RETURN 1 (#784): the gate is not in TIMEOUT_S."""
    return photo_polish.TIMEOUT_S + photo_polish.GATE_S + 5


def _polish_start(conv, shas, *, new_item=False, replacement=False, single=False):
    """Start the house-style picture (photo_polish) for each photo that has none settled yet; never waits, never raises."""
    if not photo_polish.enabled(conv.settings):
        return
    for sha in shas:
        worker = photo_polish.start(conv.settings["mediaRoot"], sha, log=conv.log, transport=conv.polish_transport,
                                    new_item=new_item, replacement=replacement, single=single)
        if worker is not None:
            _POLISH[sha] = (worker, time.monotonic() + _budget())


def _polish_wait(conv, ops, *, single=False):
    """Before a card that installs a photo is prepared, wait (bounded by the polish timeout) for that photo's
    house-style picture, so photos.install publishes it instead of settling the fallback while it is still running.
    A photo stored before the switch was on (a change-photo card for an older photo) is started here."""
    if not photo_polish.enabled(conv.settings):
        return
    shas = {op["args"]["photo"]: op.get("op") for op in ops
            if isinstance(op.get("args"), dict) and isinstance(op["args"].get("photo"), str)}
    for sha, op in shas.items():
        new_item, replacement = op == "product.add", op == "product.set_photo"
        # An answer to the price question may arrive while the first edit
        # is still in flight. Give this turn its retry if that edit failed.
        if (new_item or replacement) and sha in _POLISH:
            prior, until = _POLISH.pop(sha)
            prior.join(max(0.0, until - time.monotonic()))
            if prior.is_alive():
                _POLISH[sha] = (prior, until)
                continue
        _polish_start(conv, [sha], new_item=new_item, replacement=replacement, single=single)
    for sha in shas:
        worker, deadline = _POLISH.pop(sha, (None, time.monotonic() + _budget()))
        if worker is not None:
            worker.join(max(0.0, deadline - time.monotonic()))
            if shas[sha] == "product.add" and not worker.is_alive():
                _retry_colour(conv, sha, deadline)
        while sha in photo_polish._running and time.monotonic() < deadline:  # started by another path of this process
            time.sleep(0.25)


def _retry_colour(conv, sha, deadline):
    """Try an unrelit cutout once if the first edit changed the colour and there is still time.
    Reserve at least half an image call plus the entire gate and store allowance. Never extend the turn."""
    remaining = int(deadline - time.monotonic()) - photo_polish.GATE_S - 5
    if remaining < max(1, photo_polish.TIMEOUT_S // 2):
        return
    root = conv.settings["mediaRoot"]
    try:
        first = photo_polish.decision(root, sha, attempt=0)
        if not (first and first.get("code") == "colour" and first.get("verdict") is True
                and photo_polish.latest(root, sha) == 0):
            return
    except (OSError, media.Refused):
        return  # unable to read the stored decision, use the usual fallback
    retry = photo_polish.start(root, sha, log=conv.log, transport=conv.polish_transport, new_item=True,
                               timeout=min(remaining, photo_polish.TIMEOUT_S))
    if retry is not None:
        retry.join(max(0.0, deadline - time.monotonic()))


def _web(conv, sha):
    try:
        from pathlib import Path
        data = Path(media.web_copy(conv.settings["mediaRoot"], sha)["path"]).read_bytes()
        return data if len(data) <= 8 * 1024 * 1024 else None
    except Exception:  # noqa: BLE001 - the model then sees fewer photos; the numbering below stays honest
        return None


# -- what the model sees -----------------------------------------------------------------------------------------------
NOT_SEEN = {"picture": "customers see it only once it has a picture", "shelf": "the shop page does not list it",
            "unknown": "its picture cannot be read now; do not say whether customers see it"}


def shop(conv, now) -> tuple:
    """(summary for the model, Content). Only public website facts plus product ids; no cost, stock counts or contacts."""
    from hass import editor as editor_mod, sitegen
    root = editor_mod._load(str(conv.sdir))[2]
    content = load_content(root / "hass" / "content")
    today = shop_today(now)
    products, unseen = [], sitegen.off_shelf(content.products, root)
    for p in content.products:
        if p.get("status") not in ("active", "hidden") or not isinstance(p.get("name"), str):
            continue
        row = {"id": p["id"], "name": p["name"]}
        if p.get("brand") and p["brand"] != executors.PLACEHOLDER:
            row["brand"] = p["brand"]
        if p.get("status") == "hidden":
            row["hidden"] = True
        elif why := unseen.get(p["id"]):
            row["website_unknown" if why == "unknown" else "not_on_website"] = NOT_SEEN[why]
        if p.get("available"):
            row["available"] = p["available"]
        if p.get("sellingPrice"):
            row["price"] = p["sellingPrice"]
        products.append(row)
    store = content.store
    faq = [e.get("question") for e in ((store.get("pageFaq") or {}).get("entries") or []) if isinstance(e, dict)]
    summary = {"today": today.isoformat(), "weekday": today.strftime("%A"), "hours": store.get("hours"),
               "notice": store.get("notice"), "banner": store.get("banner"), "faq": faq,
               "specials": [{"id": s.get("id"), "title": s.get("title"), "deal": s.get("deal"), "end": s.get("end")}
                            for s in active_specials(store, today)],
               "products": products}
    return summary, content


def _waiting(conv, chat, now) -> list:
    rows = conv._drafts("state = 'proposed' AND chat = ?", chat)
    return [{"code": r["code"], "summary": r["summary"]} for r in rows if conv._expiry(r) > now][-4:]


REMOVAL_QUESTION = "Do you mean taking it off the website or the till? Either change can be undone."
REMOVE_ITEM = re.compile(r"(?:please )?(?:delete|remove) (?:the )?(.{1,80}?)(?: please)?[.!]?", re.I)
CHOOSE_WHERE = re.compile(r"(?:(?:from|off|on) )?(?:the )?(website|site|till|clover|register|pos|inventory)(?: please)?[.!]?", re.I)
REMOVE_DESTINATION = re.compile(r"\b(?:from|off|on|in) (?:the )?(website|site|till|clover|register|pos|inventory)\b", re.I)
# "Off the till" names a place, "off the site till Friday" a time. "From Clover" names a place, "clover honey" food.
TILL_PLACE = (r"\b(?:(?:the|my|our|your|this) (?:tills?|inventory)|"
              r"(?:from|off|on|in|at|out of) (?:(?:the|my|our) )?(?:clover|inventory)|registers?|pos|point of sale)\b")
TILL_DESTINATION_WORD = re.compile(TILL_PLACE, re.I)
# "Keep them on the till" and "not the till" say that the till stays. "Don't keep them on the till" doesn't.
TILL_STAYS = re.compile(r"(\b(?:don['\u2019]?t|do not|never|no longer|stop) )?\b(?:(?:keep|keeping|leave|leaving)"
                        r"(?: (?!(?:but|and|then|website|site|off|from|remove|delete|take|pull|drop|nothing|none|no|not)\b)[\w'\u2019-]+){0,6}?"
                        r"|not(?: (?:from|off|on|in|at))?) " + TILL_PLACE, re.I)


def _removal_question(conv, text, action, products, now, state):
    """A bare product removal may need one choice. Never turn a model question into an operation."""
    name = action["playbook"]
    if name not in ("remove_product", "till_remove") and not (name is None and (
            action["say"] == brain_mod.EVIDENCE_ASK or re.search(r"\b(till|clover|register)\b", action["say"], re.I))):
        return None
    text = " ".join(text.split())
    if name == "remove_product" and action["action"] == "playbook":
        product = next((p for p in products if p["id"] == action["fields"].get("product")), None)
        destination = text
        if product:
            # Exclude one literal product name such as "Clover honey". A second "Clover" can still name the till.
            label = re.escape(" ".join(product["name"].split()))
            destination = re.sub(rf"(?<!\w){label}(?!\w)", "", destination, count=1, flags=re.I)
        rest = TILL_STAYS.sub(lambda m: m[0] if m[1] else "", destination)
        if re.search(r"\b(?:website|site|listing)\b", rest, re.I):
            destination = rest
        if TILL_DESTINATION_WORD.search(destination):
            return REMOVAL_QUESTION if re.search(r"\b(?:website|site)\b", destination, re.I) else "Should I take it off the till?"
    choice = CHOOSE_WHERE.fullmatch(text) if state.get("question") == REMOVAL_QUESTION else None
    if choice and action["action"] == "playbook" and (_last(state) or "").endswith(REMOVAL_QUESTION):
        # A place alone can resolve the preceding question, never change the target or make removal permanent.
        previous = next((t["owner"] for t in reversed(state["turns"]) if "owner" in t), "")
        text = " ".join(previous.split())
    else:
        choice = None
    request = REMOVE_ITEM.fullmatch(text)
    if not request:
        return None
    if REMOVE_DESTINATION.search(request[1]) or re.search(r"\blisting\b", request[1], re.I):
        return None
    from hass.clover import reads
    from hass.clover.mapper import norm_name
    target = norm_name(request[1])
    fields = action["fields"]
    if choice and choice[1].lower() not in ("website", "site"):
        if (name == "till_remove" and fields.get("kind") == "take_off" and isinstance(fields.get("item"), str)
                and norm_name(fields["item"]) == target):
            return None
        return "Which item should I take off the till?"
    # An exact website hide can keep its normal preview when there's no competing till match.
    hits = [p["id"] for p in products if norm_name(p["name"]) == target]
    if name != "remove_product" or action["action"] != "playbook" or hits != [fields.get("product")]:
        return "Which product should I take off the website?" if choice else REMOVAL_QUESTION
    if choice:
        return None
    till = getattr(conv, "till", None)
    snapshot, reachable = till._snapshot() if till is not None else (None, False)
    if snapshot is None or reads.freshness(snapshot, now, reachable)[0] != "fresh" or reads.exact(target, snapshot):
        return REMOVAL_QUESTION
    return None


def _spend(conv, now) -> bool:
    """H22 for the simple path: one model call is counted in the daily usage before it is made; False at the cap."""
    from hass import conversation as cmod
    cap = conv.settings.get("interpreterDailyCap")
    if cap is None:
        return True
    day, calls = conv._calls(now)
    if calls >= cap:
        return False
    conv.db.execute(cmod.USAGE)
    conv.db.execute("INSERT INTO usage VALUES (?, 1) ON CONFLICT(day) DO UPDATE SET calls = calls + 1", (day,))
    return True


# Match a whole request to see the same card. Leave corrections, prices and codes on their usual paths.
_CARD = r"(?:(?:an image|a picture) of )?(?:(?:the|my|that|a) )?(?:(?:listing|product|preview|website) card|card|preview)"
_RESEND = re.compile(
    rf"(?:i (?:never|didn['’]?t) (?:saw|got|see|get) {_CARD}[.,! ]+)?"
    r"(?:(?:can|could|would) (?:you|u) )?(?:please )?"
    rf"(?:(?:re-?send|show|send) (?:me )?{_CARD}|re-?send it|(?:send|show)(?: me)?(?: (?:it|{_CARD}))? again)"
    r"(?: please)?[.!?]*", re.I)

# Only redisplay or retry this request's already checked facts. A number, a
# correction, a product name or an approval stays with its usual handler.
_TRY_PICTURE = re.compile(
    r"(?:(?:can|could|would) (?:you|u) )?(?:(?:please|pls|just|try and|try to) )*"
    r"(?:(?:do (?:your|ur) best|retry|try (?:it|again)|use (?:it|them)|go with (?:it|them))|"
    r"(?:show|send|give|use|make)(?: me)?(?: a| the| my)?(?: preview| render| rendering| card)?"
    r"(?: (?:with|using|of|from))?(?: (?:these|those|the|my|our|same|existing|original|current|old))*"
    r" (?:ones|pictures?|photos?|pics?|images?|shots?)(?: here| (?:i|we|you)(?:['’]ve)? (?:already )?(?:sent|have|got|provided))?|"
    r"show(?: me)? (?:what )?(?:(?:the|a) )?(?:preview|render(?:ing)?|card|it)(?: looks? lik[e]?)?)"
    r"(?: (?:with (?:the |these )?(?:pictures|photos)(?: here)?|please|pls|again))?[.!?]*", re.I)


def _try_picture(text):
    words = " ".join(text.split()).rstrip(" 🙏👍🙂😊🤞\ufe0f🏻🏼🏽🏾🏿")
    words = re.sub(r"\b(?:preveiw|previw|prevew|preiew)\b", "preview", words, flags=re.I)
    words = re.sub(r"\b(?:exisiting|exisitng|existng|exsting)\b", "existing", words, flags=re.I)
    words = re.sub(r"\b(?:phtos|phots|fotos|pictuers|pix)\b", "photos", words, flags=re.I)
    return bool(_TRY_PICTURE.fullmatch(words) or _RESEND.fullmatch(words))


def _resend_listing(conv, state, now, *, missing_only=False):
    """Show only this owner's single waiting listing. Keep the code, private record and original cutoff."""
    if state.get("playbook") != "add_product" or not state.get("card"):
        return None
    row = conv._by_code(state["card"], ("proposed",))
    if row is None or conv._expiry(row) <= now:
        return None
    if missing_only:
        # The failed render tells an owner to type '?'. A queued card (even while the
        # delivery receipt is pending), a text-only chat and ordinary help stay on help.
        if row["chat"] not in conv._owner_chats or not conv._live_listing(row):
            return None
        conv.db.execute(conv.LISTING_PREVIEW)
        if not conv.db.execute("SELECT 1 FROM listing_preview WHERE row_id = ? AND draft_hash = ? AND outbox_id IS NULL",
                               (row["row_id"], row["draft_hash"])).fetchone():
            return None
        if (busy := conv._writer_busy(now)) is not None:
            return conv._busy_reply(busy)
    if conv._paused():
        conv._reply("Changes are paused. Say 'resume changes' before asking for the card again.")
        return "paused"
    if state.get("question") or len(_waiting(conv, row["chat"], now)) != 1:
        conv._reply("I'm not sure which preview you mean. Say 'status' to see what's waiting.")
        return "question"
    draft = conv._again_original(row)
    ctx = {"photos": state.get("photos") or [], "supporting": state.get("supporting_photos"), "batch": state.get("batch") or []}
    fields, missing, bad = pb_mod.check(conv.simple_brain.playbooks["add_product"], state.get("fields"), ctx)
    plan = executors.product_add(fields, ctx) if not missing and not bad else None
    if not draft or not plan or plan["ops"] != draft["ops"]:
        conv._reply("I couldn't verify that preview. Nothing changed. Please ask for a fresh listing.")
        return "not-drafted"
    conv._intake_listing = plan["listing"]
    try:
        if not missing_only and fields.get("photo_view") in _DISPLAY_VIEWS and photo_polish.enabled(conv.settings):
            # The local house render can succeed during a service outage.
            # Retry on request. Only a better, verified asset gets a new
            # preview and receipt. Never silently change the frozen draft.
            root, sha = conv.settings["mediaRoot"], plan["listing"]["photo"]
            try:
                pinned = photo_polish.decision(root, sha, attempt=draft.get("photo_attempts", {}).get(sha, 0))
            except (OSError, media.Refused):
                pinned = None
            # Charge the daily cap only when a call is left; a picture that finished meanwhile is still offered.
            if photo_polish.retryable(pinned) and (not photo_polish.can_retry(root, sha) or _spend(conv, now)):
                _polish_wait(conv, plan["ops"], single=fields["photo_view"] == "shelf_front")
                candidate = _prepare(conv, plan["ops"]).get("draft")
                if (candidate and candidate.get("assets") != draft.get("assets")
                        and all(candidate.get(k) == draft.get(k) for k in ("ops", "records", "environment", "base"))):
                    conv._audit("refused", row, "replaced")
                    row = conv._propose(candidate, row["sender"], now, row=row, keep_expiry=True)
                    revision = state.get("listing_revisions", {}).get(row["code"])
                    if revision and revision[0] == draft["draft_hash"]:
                        revision[0] = row["draft_hash"]
                    _save(conv, row["chat"], state, now)
                    draft = candidate
        conv._proposal_reply(row, draft)
    finally:
        conv._intake_listing = None
    return "proposed"


# -- one message -------------------------------------------------------------------------------------------------------
def _fresh_product(state, stored, text):
    """A fresh item starts its own question, including when its price arrives a turn later."""
    waiting = state.get("card") and state.get("playbook") == "add_product"
    if not stored or not (waiting or state.get("prior_photos")):
        return False
    if (any(row["sha256"] in state.get("photos", []) for row in stored) or _CARD_CODE.search(text) or brain_mod.only_asks(text)
            or re.search(r"\b(?:replace|instead|use this (?:photo|front|picture))\b", text, re.I)):
        return False
    if re.match(r"(?:a )?new (?:item|product)\b", text, re.I):
        return True  # keep several views of the same new item together
    # A reverse view while waiting for a price still belongs with the most recent front.
    if not text:
        return bool(waiting or not state.get("question"))
    return bool(_typed_listing_numbers(text, {}) or _purchase_facts(text)
                or re.search(r"\b(?:sell|each|dollars?|bucks?)\b|\$\d", text, re.I))


def _listed_product(action, products):
    """Only an active catalog id or an unambiguous label can identify an existing listing."""
    fields = action["fields"]
    active = [p for p in products if p.get("status") == "active"]
    if action["playbook"] in ("change_price", "change_photo"):
        return next((p for p in active if p["id"] == fields.get("product")), None)
    if action["playbook"] != "add_product":
        return None
    name, brand = (brain_mod.words(fields.get(k)) for k in ("name", "brand"))
    matches = [p for p in active if (not brand or brand == brain_mod.words(p.get("brand")))
               and name in (brain_mod.words(p["name"]), brain_mod.words(p.get("brand")) + brain_mod.words(p["name"]))]
    return matches[0] if len(matches) == 1 else None


_DROP_TWO = re.compile(r"(?:please )?(?:disregard|drop|ignore|forget) (?:(?:those|the|my) )?last "
                       r"(?:two|2) (?:pictures|photos)(?: please)?[.!]?", re.I)


def _drop_two(conv, chat, state, now):
    """Drop only the most recent photo requests, never infer approval or delete original media."""
    history = state.get("photo_history", [])
    if not history:
        if (not state.get("card") and state.get("playbook") in (None, "add_product")
                and len(state.get("photos", [])) == 2 and state.get("batch") == state["photos"]):
            _save(conv, chat, {}, now)
            conv._reply("OK, I dropped those two photos.")
            return "cancelled"
        conv._reply("I have no new photos to drop. I left your cards unchanged.")
        return "simple-reply"
    earlier = history[0]["before"]
    targets = []
    # Validate the original and every proposed replacement before changing any row.
    if state.get("card") and not any(item.get("code") == state["card"] for item in history):
        conv._reply("I couldn't verify those photos. I left the cards unchanged.")
        return "simple-reply"
    for item in [{"code": earlier.get("card")}, *history]:
        if not item.get("code"):
            continue
        row = conv._by_code(item["code"], ("proposed",))
        reference = state if "photos" in item else earlier
        if not row or conv._expiry(row) <= now or _card_purchase(conv, reference, row, discard=True) is None:
            conv._reply("I couldn't verify those photos. I left the cards unchanged.")
            return "simple-reply"
        if "photos" in item:
            draft = conv._again_original(row)
            if (not draft or len(draft["ops"]) != 1 or draft["ops"][0]["op"] != "product.add"
                    or draft["ops"][0]["args"].get("photo") not in item["photos"]
                    or row["code"] == earlier.get("card") or row in targets):
                conv._reply("I couldn't verify those photos. I left the cards unchanged.")
                return "simple-reply"
            targets.append(row)
    for row in targets:
        conv._move(row, "rejected", reason="owner")
        conv._audit("refused", row, "said-no")
    _save(conv, chat, earlier, now)
    count = sum(len(item["photos"]) for item in history)
    line = "OK, I dropped those two photos." if count == 2 else "OK, I dropped the new photo."
    conv._reply(line + (" Your earlier card is still waiting." if earlier.get("card") else ""))
    return "cancelled"


def _weekly_offer(conv, msg, now, text, state):
    """Bind the price before any model call, including a last-day reply to an incomplete offer."""
    today = shop_today(now)
    if state.get("special_waiting") and weekly.day(text, today):
        text = state["special_waiting"] + " through " + text
    fields = weekly.read(text, today)
    if match := weekly.REMOVE.fullmatch(text):
        _, content = shop(conv, now)
        matches = [sp for sp in content.store.get("specials", []) if sp["title"].casefold() == match[1].casefold()]
        fields = ({"action": "remove", "special": matches[0]["id"]} if len(matches) == 1
                  else "Which deal? Please use its full title, or clear expired deals first.")
    if fields is None:
        return None
    if conv._paused():
        conv._reply("Changes are paused. Say 'resume changes' before asking for a preview.")
        return "paused"
    if isinstance(fields, str):
        conv._reply(fields)
        return "question"
    if fields.get("end"):
        from hass import deal_guard
        if problem := deal_guard.problem(conv, fields, now):
            conv._reply(problem)
            return "question"
    if fields["action"] == "add" and not fields.get("end"):
        _save(conv, msg.chat, {**state, "special_waiting": text.rstrip(".! ")}, now)
        conv._reply(weekly.ASK_END)
        return "question"
    _, content = shop(conv, now)
    action = {"action": "playbook", "playbook": "special", "fields": fields, "say": "", "evidence": text}
    # No photo or private listing context can become evidence for a new offer.
    request = {"photos": [], "turns": [{"owner": text}]}
    if fields.get("title") and state.get("playbook") == "special" and state.get("fields", {}).get("title") == fields["title"]:
        request.update(playbook="special", card=state.get("card"))
    return _act(conv, msg, now, action, request, content, originals=[])


def take(conv, msg, now, command, last_try=False):
    """The simple disposition, or None for classic (rail words, or no usable answer to words without photos)."""
    from hass import conversation as cmod
    if not enabled(conv) or not conv._is_owner(msg) or msg.from_me or msg.kind != "new":
        return None
    text = msg.text.replace("\ufffc", "").strip()
    resend = not msg.attachments and _try_picture(text)
    # "show it again" is parsed as show <invalid code>. Bare show and show CODE stay commands.
    if rail_words(conv, msg, None if resend and command and command[0] == "show" else command):
        if text == "?" and conv.settings.get("liveSite"):
            return _resend_listing(conv, _load(conv, msg.chat, now), now, missing_only=True)
        from hass.conversation import parse_keyword
        kw = parse_keyword(text) if msg.attachments <= 0 else None
        if kw is not None and kw[0] == "reject":
            if kw[1] is None and (dropped := _drop_new_item(conv, msg.chat, now)) is not None:
                return dropped
            forget(conv, msg.chat)
        return None
    if (busy := conv._writer_busy(now)) is not None:
        return conv._busy_reply(busy)
    if len(text) > cmod.MAX_OWNER_TEXT:
        conv._reply(cmod.TOO_LONG)
        return "too-long"
    if cmod.HOSTILE_RE.search(text):
        conv._reply(cmod.HOSTILE_REPLY)
        return "unsupported"
    state = _load(conv, msg.chat, now)
    if (letter := letters.take(conv, msg, now, text, state, last_try)) is not None:
        return letter
    state.pop("letter_batch", None)
    state.pop("letter_photos", None)
    if not msg.attachments and (offer := _weekly_offer(conv, msg, now, text, state)) is not None:
        return offer
    state.pop("special_waiting", None)
    if not msg.attachments and _DROP_TWO.fullmatch(" ".join(text.split())):
        return _drop_two(conv, msg.chat, state, now)
    if (not msg.attachments and state.get("card") and state.get("playbook") == "add_product"
            and not state.get("question") and not _CARD_CODE.search(text) and re.search(r"\bof these\b", text, re.I)
            and "cost" in (_typed_listing_numbers(text, {}) or {})):
        conv._reply("Are those figures for the waiting card or a new product?")
        return "question"
    retry = resend and _retake_open(state) and state["question"] not in (PHOTO_CHECK, PRICE_CHECK, CAPTION_CHECK)
    if resend:
        if _waiting_for_photo(state):
            _say(conv, state, REPLACE_PHOTO, again=ASK_AGAIN)
            return "question"
        result = _resend_listing(conv, state, now)
        if result is not None or command and not retry:
            return result
        if retry and conv._paused():
            conv._reply("Changes are paused. Say 'resume changes' before asking for the card again.")
            return "paused"
    if not _spend(conv, now):  # H22: every model call is counted (and refused at the cap) before it is made
        conv._reply(cmod.DAILY_LIMIT)
        return "daily-limit"
    photos = list(state.get("photos") or [])
    if msg.attachments and (_waiting_for_photo(state) or _listing_photos(state) or _retake_open(state)):
        photos = []  # a leftover reverse side (or the photo the house style refused) must never take the new one's position
    stored = []
    if msg.attachments > 0:
        stored = _store_photos(conv, msg, now, last_try)
        if isinstance(stored, str):
            return stored
        if _fresh_product(state, stored, text):
            # Park previous photo references for later edits by code. Neither the images nor the
            # other item's words, fields or waiting code are evidence for the new purchase.
            earlier = [*state.get("prior_photos", []), *photos]
            # Bounded, local-only history. Never send earlier purchases to the model.
            previous = {k: v for k, v in state.items() if k != "photo_history"}
            state = {"prior_photos": earlier[-(MAX_PHOTOS - 1):],
                     "photo_history": [*state.get("photo_history", [])[-1:], {"before": previous}],
                     "listing_revisions": state.get("listing_revisions", {})}
            photos = []
        photos = list(dict.fromkeys([*photos, *(row["sha256"] for row in stored)]))[-MAX_PHOTOS:]
    summary, content = shop(conv, now)
    # RETURN 3: the model's photo N must be the Nth image it SAW. A photo whose web copy cannot be read is left out of the
    # numbering and of the request (never shifted onto a neighbour's number).
    shown = [(sha, img) for sha, img in ((sha, _web(conv, sha)) for sha in photos) if img]
    photos = [sha for sha, _ in shown]
    if stored and not any(row["sha256"] in photos for row in stored):
        # A readable photo from an earlier turn cannot stand in for this message's attachments.
        conv._reply("I couldn't read a photo from this message. Nothing changed. Please send a screenshot with the same details.")
        return "attachment-failed"
    if stored and (history := state.pop("photo_history", None)) and state.get("prior_photos"):
        # Include the back of the current item even if it arrived separately. Keep only
        # whole requests in the last two photos. A different, unrelated attachment resets this.
        history[-1]["photos"] = photos
        while sum(len(item["photos"]) for item in history) > 2:
            history.pop(0)
        state["photo_history"] = history
    payload = {"message": {"text": text, "new_photos": msg.attachments}, "photos": [f"photo {i}" for i in range(1, len(photos) + 1)],
               "open_request": {"playbook": state.get("playbook"), "fields": state.get("fields"), "waiting_card": state.get("card"),
                                "last_question": state.get("question"), "recent": state.get("turns", [])[-MAX_TURNS:],
                                "other_waiting_changes": [] if state.get("prior_photos") else _waiting(conv, msg.chat, now)},
               "shop": summary}
    stage = getattr(conv, "stage", None) or (lambda *a: None)
    stage("brain-start", msg.provider_id)
    try:
        if retry and photos == state.get("photos"):
            # An explicit re-render of a validated, unpublishable listing. The
            # owner has not requested any edits. Never ask a model to invent one.
            action = {"action": "playbook", "playbook": "add_product", "fields": state["fields"], "say": ""}
        else:
            retry = False
            action = conv.simple_brain(payload, [img for _, img in shown], again=lambda: _spend(conv, now))
    except Exception:  # noqa: BLE001 - a broken brain is the classic path, never a lost message
        action = None
    finally:
        stage("brain-end", msg.provider_id)
    if action is None:
        conv._problem("error", "simple-brain", excerpt=str(getattr(conv.simple_brain, "last_error", ""))[:40])
        kept = _kept_photos(state) and photos
        if not stored and not kept:
            return None  # words only, with no kept photo request: the classic path answers them
        # AGE-4148 (12-13 live, model rate-limited): never the classic per-photo questions with codes. The photos and his
        # words stay in the open request, so his next message reaches the model with them. An answer sent while the
        # model is still busy (his price) is kept with them too, so he never has to repeat it.
        if stored:
            ask = KEPT_PHOTOS if msg.attachments > 1 else KEPT_PHOTO
        else:
            ask = KEPT_ANSWER_PHOTOS if len(photos) > 1 else KEPT_ANSWER_PHOTO
        state = {**state, "photos": photos, "question": ask,
                 "turns": [*state.get("turns", []), {"owner": text or f"[{msg.attachments} photo(s)]"}][-MAX_TURNS:]}
        if stored:
            state["batch"] = [sha for sha in dict.fromkeys(row["sha256"] for row in stored) if sha in photos]
        _say(conv, state, ask)
        state["turns"] = [*state["turns"], {"hass": ask}][-MAX_TURNS:]
        _save(conv, msg.chat, state, now)
        return "question"
    if action.get("playbook") == "newsletter" and stored and not text:
        pages = [row["sha256"] for row in stored]
        if len(set(pages)) != len(pages):
            conv._reply("I received a page twice. Please send the complete newsletter in order.")
        else:
            _save(conv, msg.chat, {**state, "letter_photos": pages}, now)
            conv._reply("Are these newsletter pages? Reply “Newsletter” to preview their words on the website.")
        return "question"
    if not retry:
        action = _evidenced(conv, now, action, payload, [img for _, img in shown], state, text, msg.attachments)
    originals = [row["sha256"] for row in stored]
    if (originals and action["action"] == "playbook" and action["playbook"] == "add_product"
            and not _selected_photo_matches(text, originals, photos, action["fields"].get("photo"))):
        conv._reply("I couldn't match that photo number. Please send just the photo to use, with its selling price.")
        return "question"
    if not msg.attachments and (question := _removal_question(conv, text, action, summary["products"], now, state)):
        action = {"action": "ask_owner", "playbook": None, "fields": {}, "say": question, "evidence": None}
    prior = conv.db.execute("SELECT COALESCE(MAX(id), 0) FROM outbox").fetchone()[0]
    state = {**state, "photos": photos, "turns": [*state.get("turns", []), {"owner": text or f"[{msg.attachments} photo(s)]"}][-MAX_TURNS:]}
    earlier_batch = state.get("batch") or []
    if originals:
        state["batch"] = [sha for sha in dict.fromkeys(originals) if sha in photos]  # AGE-4148: this message's photos
    had_card = bool(state.get("card"))
    disposition = _act(conv, msg, now, action, state, content, originals=originals, earlier_batch=earlier_batch)
    said = [r[0] for r in conv.db.execute("SELECT text FROM outbox WHERE id > ? AND chat = ? ORDER BY id", (prior, msg.chat))]
    state = _load(conv, msg.chat, now) if disposition == "proposed" else state
    if disposition == "proposed" and state.get("prior_photos") and state.get("playbook") == "add_product":
        # The new item now has a code. Restore the shared numbering for an explicit edit of either card.
        selected = state["photos"][state["fields"]["photo"] - 1]
        if state.get("photo_history") and selected in state["photo_history"][-1]["photos"]:
            state["photo_history"][-1]["code"] = state["card"]
        state["photos"] = [*state.pop("prior_photos"), *state["photos"]][-MAX_PHOTOS:]
        state["fields"]["photo"] = state["photos"].index(selected) + 1
    elif (disposition == "proposed" and not had_card and state.get("playbook") == "add_product"
          and len(photos) == 2 and state.get("batch") == photos == state.get("photos")):
        # The first item can already have two views. Bind its code once, never on a resend
        # or when restoring an older pair after a discard.
        state["photo_history"] = [{"before": {}, "photos": photos, "code": state["card"]}]
    if said:
        state["turns"] = [*state.get("turns", []), {"hass": " ".join(said)[:300]}][-MAX_TURNS:]
    _save(conv, msg.chat, state, now)
    return disposition


PHOTO_TURN = re.compile(r"\[\d+ photo\(s\)\]")


def _evidenced(conv, now, action, payload, images, state, text, attachments):
    """Brief 12 check 6: a change action whose evidence is not in the owner's own words is sent back to the model once
    with the reason; a second miss (or no second call) becomes one short question, so nothing is drafted from words he
    never wrote (a label, a product text, the model's own idea)."""
    owner = [t["owner"] for t in state.get("turns", []) if "owner" in t and not PHOTO_TURN.fullmatch(t["owner"])] + ([text] if text else [])
    photos_only = attachments > 0 and not text
    books = conv.simple_brain.playbooks
    card_of = state.get("playbook") if state.get("card") else None  # a drafted card (its own evidence was checked)

    def problem_of(act):
        if (state.get("prior_photos") and act["action"] in ("ask_owner", "reply")
                and re.search(r"\b(?:waiting|pending|other card)\b", act["say"], re.I)
                and _typed_listing_numbers(text, {})):
            return ("The sale is for the new photo only. Use add_product, or change_price with the existing "
                    "catalog id if already listed. No previous card is a choice.")
        pb = books.get(act.get("playbook")) if isinstance(act, dict) and act.get("playbook") else None
        # an edit or re-show of the waiting card of the SAME playbook needs his words, not the playbook's cue words again
        cues = pb.cues if pb is not None and pb.name != card_of else None
        return brain_mod.evidence_problem(act, owner, photos_only, cues, current_text=text)
    problem = problem_of(action)
    if problem is None:
        return action
    conv._problem("error", "simple-evidence", excerpt=problem[:40])
    again = None
    if _spend(conv, now):
        try:
            again = conv.simple_brain({**payload, "refused": f"Your last answer was refused: {problem}. Answer again."},
                                      images, again=lambda: False)
        except Exception:  # noqa: BLE001 - a broken second call is the safe question below
            again = None
    if again is not None and problem_of(again) is None:
        return again
    return {"action": "ask_owner", "playbook": None, "fields": {}, "say": brain_mod.EVIDENCE_ASK, "evidence": None}


def _listing_words(text):
    """Normalize only unambiguous phone spellings before the existing finance and privacy checks."""
    text = re.sub(r"^new item\b[ ,.!:-]*(?=\$|\d|(?:bought|boght|sell|paid|got)\b)", "", text, flags=re.I | re.M)
    text = re.sub(r"(?<![\w.$])(\d{1,6}(?:\.\d{1,2})?) +bucks?\b(?=[.! ,]*$)", r"$\1", text, flags=re.I | re.M)
    text = re.sub(r"(?<![\w.$])(\d{1,6}(?:\.\d{1,2})?)\$(?![\w$])", r"$\1", text)
    text = re.sub(r"\beahc\b", "each", text, flags=re.I)
    text = re.sub(r"\bboght\b", "bought", text, flags=re.I)
    text = re.sub(r"\b(bought|purchased|got)\s+(\d+)(?:\s+units?)?\s*(?:@|\b(at|for)\b)\s*(?=\$?\d)",
                  r"\1 \2 at ", text, flags=re.I)
    return re.sub(r"(\$\d+(?:\.\d{1,2})?)\s+per(?=\s*(?:$|[.,!]))", r"\1 each", text, flags=re.I)


def _typed_listing_numbers(text, clean):
    """Recover an explicit sale and keep parsed purchase facts private. None means a private mismatch."""
    from hass.skills import item_intake

    rest, typed = item_intake.caption_answers(_listing_words(text), require_consistent=True)
    if typed is None:
        return {}  # leave missing fields blank; check_listing refuses a model's choice between two figures
    price = typed.get("price")
    unit = {"item": "each", "pound": "lb"}.get(typed.get("sold_by", "item"))
    qty = typed.get("qty")
    if (not price or not unit or typed.get("price_unit") or clean.get("unit") not in (None, unit)
            or clean.get("price") not in (None, price)
            or price == typed.get("cost") or (qty is not None and price == f"{qty}.00")
            or (item_intake.unresolved_finance(rest)
                and (private.BUYING.search(rest) or item_intake.unresolved_finance(_without_labels(rest, _SELECTED_PHOTO))))):
        return {}
    purchase = {key: typed[key] for key in ("cost", "qty") if key in typed}
    # The existing simple pending record stores quantity as each, not as a weight.
    if (qty is not None and typed.get("qty_unit") not in (None, "each")
            or any(clean.get(key) not in (None, value) for key, value in purchase.items())):
        return None
    return {"price": price, "unit": unit, **purchase}


def _purchase_facts(text):
    """An explicit purchase can precede either the sale or the photos."""
    from hass.skills import item_intake
    rest, typed = item_intake.caption_answers(_listing_words(text), require_consistent=True)
    if (not typed or "cost" not in typed or typed.get("qty_unit") not in (None, "each")
            or private.BUYING.search(rest) or item_intake.unresolved_finance(rest)):
        return {}
    return {k: typed[k] for k in ("cost", "qty") if k in typed}


def _waiting_for_photo(state):
    return state.get("playbook") == "add_product" and state.get("question") == REPLACE_PHOTO and not state.get("card")


def _retake_open(state):
    """AGE-4148: a new item waiting for a photo the house style can use; his figures and the label details are kept."""
    return bool(state.get("retake")) and state.get("playbook") == "add_product" and not state.get("card")


def _retake_facts(state, clean, bad, said):
    """AGE-4148 RETURN 1: what he said before the retake (price, unit, what he paid, how many, supplier) goes onto the
    card made after it, whatever the new action leaves out. The new action may repeat a kept fact; it changes one only
    when his own words this turn say the new figure. None: a disagreement, so he is asked (never the model's version)."""
    if set(bad).intersection(_LISTING_FACTS):
        return None
    kept = {k: v for k, v in (state.get("fields") or {}).items() if k in _LISTING_FACTS and v is not None}
    typed = _typed_listing_numbers(said, {}) or {}
    for key, value in clean.items():
        if key in kept and value is not None and value != kept[key]:
            if typed.get(key) != value:
                return None
            kept[key] = value
    return kept


def _replacement_card(conv, state, clean, ctx, now):
    """An explicit new picture for the sole pending product can reuse that card's figures.
    A different item, a different card, or a bare batch of photos cannot inherit them."""
    code = state.get("card")
    if (not code or state.get("question") or state.get("playbook") != "add_product"
            or not re.fullmatch(r"(?:please )?(?:use|try) this (?:front|photo|picture|one)(?: instead)?[.!]?",
                                ctx["said"], re.I)
            or not clean.get("photo") or clean.get("photo_view") not in _DISPLAY_VIEWS
            or ctx["photos"][clean["photo"] - 1] not in ctx["batch"]
            or len(_waiting(conv, conv._chat(), now)) != 1):
        return False
    row = conv._by_code(code, ("proposed",))
    if not row or conv._expiry(row) <= now or not conv._mine(row):
        return False
    draft = conv._again_original(row)
    prior = state.get("fields") or {}
    bound = _card_purchase(conv, state, row)
    if not bound or not draft or len(draft["ops"]) != 1 or draft["ops"][0]["op"] != "product.add":
        return False
    basis = " per lb" if prior.get("unit") == "lb" else " each"
    return bool(clean.get("name") and not clean.get("till_too")
                and draft["ops"][0]["args"].get("sellingPrice") == prior.get("price", "") + basis
                and all(prior.get(k) == v for k, v in bound[1].items())
                and all(clean.get(k) == prior.get(k) for k in ("name", "brand", "category")))


def _retake(conv, state, pb, clean, listing, *, new_photos):
    """AGE-4148: the house style cannot use the listing's photo. The request keeps everything he said (price, purchase
    details) and what the label gave, so his next photo becomes the card without asking again."""
    from hass.skills import intake_simple
    said = state["turns"][-1]["owner"]
    if _try_picture(said) or re.search(r"\b(?:no|do (?:your|ur) best|just (?:use|post) (?:it|them))\b", said, re.I):
        state["declined_retake"] = True
    state.update(playbook=pb.name, fields=clean, retake=True)
    root, sha = conv.settings["mediaRoot"], listing["photo"]
    ask, problem = False, "I couldn't clean up the photo."
    if photo_polish.enabled(conv.settings):
        try:
            attempt = photo_polish.latest(root, sha)
            got = photo_polish.decision(root, sha, attempt=attempt) or {}
            ask = attempt > 0 and got.get("verdict") is True and got.get("code") in ("style", "match", "colour")
            problem = {"match": "The cleaned picture didn't match the product closely enough.",
                       "colour": "The cleanup changed the product's colour.",
                       "style": "The cleaned picture didn't fit the shop's photo style."}.get(
                           got.get("code"), "Photo cleanup isn't available right now.")
        except Exception:  # noqa: BLE001 - a store problem is never the owner's photo problem
            problem = "I couldn't read the stored picture right now."
    # Two fast edits can finish on the initial photo turn. Give the owner
    # the safe preview first, even if both of those edits were rejected.
    if ask and not (new_photos or state.get("asked_retake") or state.get("declined_retake")):
        state["asked_retake"] = True
        conv._problem("could-not-do", "photo-retake")
        answer = problem + " Could you send another front photo?"
    else:
        # No raw or rejected pixels, approval, cost or stock in a fallback preview.
        public = {k: listing["intake"].get(k) for k in ("price", "sold_by")}
        answer = (problem + " I kept your photo. Say “try again” for another look.\n"
                  + intake_simple.preview({**listing, "intake": public}) + "\nThis text preview can't be posted.")
        conv._problem("could-not-do", "photo-preview")
    state["question"] = answer
    _say(conv, state, answer, long_ok=True)
    return "question"


def _kept_photos(state):
    """AGE-4148: photos kept while the model was busy, still waiting for it to read them (no card yet)."""
    return bool(state.get("photos")) and state.get("question") in KEPT and not state.get("card")


def _listing_photos(state):
    """Originals still under discussion for a new listing, never an existing product's photo edit."""
    return state.get("question_photos") if state.get("playbook") in (None, "add_product") and not state.get("card") else None


_PAIR_ANSWER = re.compile(
    r"(?:(?:yes|no)[, ]+)?(?:(?:they(?:['’]re| are)|these are|it(?:['’]s| is)|both (?:photos|pictures) (?:show|are(?: of)?)) )?"
    r"(?:(?:the )?front and back|(?:(?:the )?front and back of )?(?:one|(?:the )?same) (?:item|product)|"
    r"(?P<many>(?:two|2)(?: different| separate)?|different|separate) (?:items|products)(?:,? not one)?)"
    r"(?:[.,:;-] +(?P<detail>.+))?[.!]*", re.I)
_PAIR_PHOTO = r"(?:photo|picture|image) #?([12]|one|two)"
_SIDES = re.compile(rf"{_PAIR_PHOTO} is the (front|back),? (?:and )?{_PAIR_PHOTO} is the (front|back)[.!]*", re.I)


def _pair_choice(text, fields, choosing):
    """Distinguish an unresolved grouping from a confirmed split that still needs a selection."""
    number = {"1": 1, "one": 1, "2": 2, "two": 2, "3": 3, "three": 3, "4": 4, "four": 4}
    text = " ".join(text.lower().split())
    selected = fields.get("photo")
    split_confirmed = choosing
    if choosing:
        # Only after a confirmed split. The chosen number must still match
        # the photo read by the model, with a fresh sale for that product.
        ordinal = re.match(r"^(?:the )?(first|second|third|fourth)(?: (?:one|photo|picture|image))?\b", text)
        if ordinal:
            rest = text[ordinal.end():]
            if re.search(r"\b(?:first|second|third|fourth)\b", rest):
                return "ask", None
            index = ("first", "second", "third", "fourth").index(ordinal[1]) + 1
            text = f"photo {index}{rest}"
    if named := re.fullmatch(r"(?:just|only) (?:the )?([\w' -]+?)(?: for now)?, (.+)", text):
        # The owner can name one item instead of numbering it. Only that item's new sale applies.
        if (selected and re.search(r"\b" + re.escape(named[1]) + r"\b", fields.get("name", ""), re.I)
                and not _SELECTED_PHOTO.search(named[2])):
            return "split", named[2]
        return "ask", None
    if not choosing:
        if sides := _SIDES.fullmatch(text):
            first, second = number[sides[1]], number[sides[3]]
            if first == second or sides[2] == sides[4] or selected != (first if sides[2] == "front" else second):
                return "group", None
            return "same", None
        pair = _PAIR_ANSWER.fullmatch(text)
        if pair:
            choosing = split_confirmed = bool(pair["many"])
            text = pair["detail"] or ""
            if not choosing and not text:
                return "same", None
        elif re.fullmatch(r"(?:yes[, ]+)?one(?: card)? (?:for )?each[.!]*", text):
            return "ask", None
        elif _SELECTED_PHOTO.match(text) or re.match(r"^(?:[12]|one|two)[:,] ", text):
            choosing = True  # a numbered choice still needs its own price
        else:
            # The model's question can be worded freely. Only the owner's explicit choice resolves the pair.
            return "group", None
    if choosing and re.match(r"^(?:[1-4]|one|two|three|four)[:,] ", text):
        text = "photo " + text  # the requested number, separate from the sale that follows it
    choice = _SELECTED_PHOTO.match(text)
    if not choice or not selected or selected != number.get(choice[1].lstrip("# ")):
        return ("ask" if split_confirmed else "group"), None
    rest = text[choice.end():].lstrip(" ,.;:!-")
    if choosing and not _SELECTED_PHOTO.search(rest):
        if not split_confirmed and not rest:
            return "group", None  # an image number alone does not say whether the two sides belong together
        return "split", rest
    if rest:
        return ("ask" if split_confirmed else "group"), None
    return "same", None


def _photo_answer(state, msg, ctx, listing_photos, fields):
    """Return the caption for this exact photo selection or the question that must precede any draft."""
    if state.get("question") == PHOTO_CHECK and not msg.attachments:
        return ctx["said"], None
    choosing = state.get("question") == PICK_ITEM
    if listing_photos and msg.attachments == len(ctx["photos"]) == 1:
        return ctx["said"], None
    replacement = (_waiting_for_photo(state) and msg.attachments == len(ctx["photos"]) == 1
                   and re.fullmatch(r"(?:use this (?:photo|picture|one)(?: instead)?[.!]?)?",
                                    msg.text.replace("\ufffc", "").strip(), re.I))
    correction = (ctx["photos"] and state.get("playbook") == "change_photo" and not state.get("card")
                  and not msg.attachments and ctx["photos"] == state.get("question_photos")
                  and brain_mod.NEW_PRODUCT_ANSWER.fullmatch(" ".join(ctx["said"].split())))
    pair = None
    if choosing or (listing_photos and len(listing_photos) == 2 and not msg.attachments):
        if ctx["photos"] != listing_photos:
            return None, PAIR_MISSING
        pair, fresh = _pair_choice(ctx["said"], fields, choosing)
        if pair == "group":
            return None, PAIR_CHECK
        if pair == "ask":
            return None, PICK_ITEM
        if pair == "split":
            state["question"] = PICK_ITEM
            return fresh, None
    if replacement or correction or pair:
        caption = (state.get("pair_caption", "") if pair else
                   next((t["owner"] for t in reversed(state["turns"][:-1]) if "owner" in t), ""))
        if pair and not _selected_photo_matches(caption, listing_photos, ctx["photos"], fields.get("photo")):
            return None, PAIR_CHECK
        return caption, None
    return None, None


def _photo_numbers(caption, prior, clean, *, split=False):
    """Re-read the owner's figures. Never resolve a disagreement by choosing the model's version."""
    typed = _typed_listing_numbers(caption, {})
    if split and not typed and re.fullmatch(r"\$\s*\d{1,6}(?:\.\d{1,2})?[.!]?", caption):
        from hass.skills import item_intake
        # A complete dollar answer for one selected item uses the executor's usual 'each' basis.
        typed = {"price": item_intake._parse_money(caption), "unit": "each"}
    if not typed or prior.get("till_too") or clean.get("till_too"):
        return None
    if supplier := prior.get("supplier") or clean.get("supplier"):
        if supplier.casefold() not in caption.casefold():
            return None
        typed["supplier"] = supplier
    if any(row.get(k) not in (None, typed.get(k)) for row in (prior, clean) for k in _LISTING_FACTS if k != "till_too"):
        return None
    return typed


def _selected_facts(state, ctx, clean, bad, photos):
    """A name or copy edit cannot restore amounts from the mixed batch. A price edit replaces just the sale."""
    from hass.skills import intake_simple, item_intake

    if ctx["photos"] != photos or clean.get("till_too") or set(bad).intersection((*_LISTING_FACTS, "photo")):
        return None
    facts = {k: v for k, v in (state.get("fields") or {}).items() if k in _LISTING_FACTS}
    if edit := intake_simple.PRICE_EDIT.fullmatch(" ".join(_listing_words(ctx["said"]).split())):
        facts["price"] = item_intake._parse_money(edit["amount"])
        if edit["unit"]:
            facts["unit"] = "lb" if re.search(r"lb|pound", edit["unit"], re.I) else "each"
    if not facts.get("price") or any(clean.get(k) not in (None, facts.get(k)) for k in _LISTING_FACTS if k != "till_too"):
        return None
    return facts


def _check_panels(conv, state, clean, ctx, *, new_batch):
    """Printed words may contradict a proposed front or expose an uncertain
    variant. Never copy them to the listing or interpret them as instructions."""
    if not photo_polish.enabled(conv.settings) or clean.get("photo_view") not in _DISPLAY_VIEWS or not clean.get("photo"):
        return False
    photos = ctx["photos"]
    chosen = photos[clean["photo"] - 1]
    cuts = {"GRATED", "SHREDDED", "SLICED", "SHAVED", "DICED", "CUBED", "MINCED"}
    marks = state.setdefault("panel_marks", {})
    for sha in photos:
        if sha not in marks and (web := _web(conv, sha)):
            marks[sha] = sorted(photo_polish.package_marks(web) & (cuts | photo_polish.PANEL_WORDS))
    display = set(marks.get(chosen, ()))
    if photo_polish.nutrition_panel(display):
        clean["photo_view"] = "back"
        return False
    if new_batch and len(photos) == 2 and photos == ctx["batch"] and not state.get("card"):
        other = next(s for s in photos if s != chosen)
        if (set(marks.get(other, ())) & cuts) - display:
            # One reverse label names a cut the putative front does not
            # corroborate. A shared brand alone cannot settle the choice.
            state.update(question_photos=photos, pair_caption=ctx["said"], playbook="add_product",
                         fields={}, question=PAIR_CHECK)
            _say(conv, state, PAIR_CHECK)
            return True
    return False


def _front_missing(conv, state, clean, ctx):
    """Only a positively identified front (or unpackaged item) may become a listing picture."""
    if not ctx["photos"]:
        return False
    view, number = clean.get("photo_view"), clean.get("photo")
    if view == "different":
        if len(ctx["photos"]) > 1:
            state["question_photos"] = ctx["photos"]
            question = PICK_ITEM
        else:
            question = "Which item in this photo should I list first?"
        state.update(playbook="add_product", fields={}, question=question)
        _say(conv, state, question)
        return True
    waiting = state.get("needs_front")
    if number and view in _DISPLAY_VIEWS and (not waiting or ctx["photos"][number - 1] not in waiting):
        if waiting:
            # The reverse views are detail sources for this same item.
            ctx["batch"] = state["batch"] = ctx["photos"]
        return False
    if not number and not view and not waiting:
        return False  # missing/invalid photo number follows the existing selection question
    answer = FRONT_WAIT if waiting else FRONT_NEEDED
    # No number is carried forward as the display choice. Revalidate the new
    # front on the next turn and retain the owner's figures independently.
    prior = state.get("fields") or {} if state.get("playbook") == "add_product" and not state.get("card") else {}
    saved = {k: v for k, v in {**prior, **clean}.items() if k not in ("photo", "image_alt", "photo_view")}
    saved.update({k: prior[k] for k in _LISTING_FACTS if k in prior})
    saved.update(_purchase_facts(ctx["said"]))
    saved.update(_typed_listing_numbers(ctx["said"], {}) or {})
    state.update(playbook="add_product", question=answer, fields=saved, needs_front=ctx["photos"])
    _say(conv, state, answer)
    return True


def _act(conv, msg, now, action, state, content, *, originals, earlier_batch=()):
    books = conv.simple_brain.playbooks
    listing_photos = _listing_photos(state)
    pb = books.get(action["playbook"]) if action["playbook"] else None
    ctx = {"content": content, "photos": state["photos"], "today": shop_today(now),
           "product_ids": {p["id"] for p in content.products},
           "special_ids": {s.get("id") for s in (content.store.get("specials") or []) if isinstance(s, dict)},
           # AGE-2237: his own words this turn (a till delete needs his word "permanently", never the model's)
           "said": next((t["owner"] for t in reversed(state.get("turns", [])) if "owner" in t), "")}
    clean, missing, bad = pb_mod.check(pb, action["fields"], ctx) if pb else ({}, [], [])
    retry_caption = None
    if state.get("prior_photos"):
        words = ctx["said"]
        if not originals and _kept_photos(state) and ctx["photos"] == state.get("batch") and _try_picture(words):
            # An outage can span several retries. Only the last substantive owner message in
            # this isolated request can supply the sale, even if the model omits the purchase.
            words = next((t["owner"] for t in reversed(state["turns"][:-1])
                          if "owner" in t and not _try_picture(t["owner"])), "")
        sale = _typed_listing_numbers(words, {})
        if sale and words != ctx["said"]:
            retry_caption = words
        if (sale or PHOTO_TURN.fullmatch(ctx["said"])) and (listed := _listed_product(action, content.products)):
            from hass import editor as editor_mod, sitegen
            why = sitegen.off_shelf(content.products, editor_mod._load(str(conv.sdir))[2]).get(listed["id"])
            if why == "picture":
                conv._reply(f'{listed["name"]} has no picture yet, so the website does not show it. '
                            f'Send its photo with the words "new photo for {listed["name"]}" and I\'ll make a preview.')
            elif why == "shelf":
                conv._reply(f'The website does not list {listed["name"]} right now. I can help with its till price or stock.')
            elif why:
                conv._reply(f'I can\'t tell right now whether the website shows {listed["name"]}. I can help with its till price or stock.')
            else:
                conv._reply(f'{listed["name"]} is already on the site. I can help with its till price or stock.')
            return "simple-reply"
        if sale and action["action"] == "playbook":
            prior = state.get("fields") or {}
            # No private detail or price can move from the previous card. A conflicting model answer
            # must not replace the product identified in the previous photo-only turn.
            if (not pb or pb.name != "add_product" or bad or clean.get("till_too")
                    or any(clean.get(k) not in (None, sale.get(k, prior.get(k))) for k in _LISTING_FACTS if k != "till_too")
                    or any(prior.get(k) and prior[k] != clean.get(k) for k in ("name", "photo"))):
                conv._reply("I couldn't match those details to the new photo. Please confirm its selling price.")
                return "question"
    caption = clarify = None
    proposing = action["action"] == "playbook" and pb is not None
    if msg.attachments or (proposing and pb.name != "add_product"):
        state.pop("selected_photo", None)
        state.pop("supporting_photos", None)
    ctx["supporting"], ctx["batch"] = state.get("supporting_photos"), state.get("batch") or []
    selected = state.get("selected_photo") if state.get("card") and state.get("playbook") == "add_product" else None
    if listing_photos and not proposing and not msg.attachments and brain_mod.only_asks(ctx["said"]):
        # An information request neither answers the photo question nor changes the pending figures.
        _say(conv, state, action["say"], long_ok=True)
        return "simple-reply" if action["action"] == "reply" else "question"
    # A model question or reply must not lose an explicit split or reopen the mixed batch.
    if (pb and pb.name == "add_product") or (not proposing and listing_photos):
        caption, clarify = _photo_answer(state, msg, ctx, listing_photos, clean if proposing else {})
        if retry_caption and not clarify:
            caption = retry_caption
    if clarify != PAIR_CHECK:
        state.pop("pair_caption", None)
    state.pop("question_photos", None)
    bound = [selected] if selected else listing_photos
    if bound and len(bound) == 1 and not msg.attachments and pb and pb.name == "add_product":
        if selected and not proposing:
            _say(conv, state, action["say"], long_ok=True)
            return "simple-reply" if action["action"] == "reply" else "question"
        prior = _selected_facts(state, ctx, clean, bad, bound)
        if prior is not None:
            clean, missing, bad = pb_mod.check(pb, {**clean, **prior}, ctx)
        if selected and (prior is None or missing or bad):
            _say(conv, state, "I couldn't verify that edit. The card is unchanged. Please confirm the details for this item.")
            return "question"
        if prior is None:
            clarify = PHOTO_CHECK
    # AGE-4148 RETURN 2: his answer to a retake's check question is held to his kept figures by _retake_facts below
    retake_check = _retake_open(state) and state.get("question") == PHOTO_CHECK and not msg.attachments
    if proposing and caption is not None and not retake_check:
        prior = state.get("fields", {}) if _waiting_for_photo(state) else {}
        split = state.get("question") == PICK_ITEM and not msg.attachments
        typed = _photo_numbers(caption, prior, clean, split=split) if not set(bad).intersection(_LISTING_FACTS) else None
        if typed:
            clean, missing, bad = pb_mod.check(pb, {**clean, **typed}, ctx)
        if not typed or bad:
            clarify = PICK_ITEM if split else PHOTO_CHECK
        if (listing_photos and (split or len(listing_photos) == 2) and not msg.attachments and clean.get("photo")
                and clarify != PICK_ITEM):
            # Both sides informed this answer. A later price/name question must keep the chosen display photo.
            chosen = ctx["photos"][clean["photo"] - 1]
            # AGE-4148: the other side of ONE product stays on this draft; a split's other product never does
            state["supporting_photos"] = ctx["supporting"] = [] if split else [s for s in ctx["photos"] if s != chosen]
            state["photos"] = ctx["photos"] = [chosen]
            state["selected_photo"] = chosen
            clean["photo"] = 1
    if (proposing and pb.name == "add_product" and clarify is None
            and (_retake_open(state) or state.get("needs_front")
                 or originals and _replacement_card(conv, state, clean, ctx, now))):
        kept = _retake_facts(state, clean, bad, ctx["said"])  # AGE-4148 RETURN 1: the card keeps what he said before
        if kept is None:
            clarify = PHOTO_CHECK
        elif kept:
            clean, missing, bad = pb_mod.check(pb, {**clean, **kept}, ctx)
    if clarify:
        if clarify in (PICK_ITEM, PAIR_CHECK):
            state["question_photos"] = listing_photos
        elif clarify == PAIR_MISSING:
            state["photos"] = []
        keep = {k: v for k, v in clean.items() if k not in _LISTING_FACTS} if clarify == PHOTO_CHECK else {}
        if clarify == PHOTO_CHECK and _retake_open(state):
            # AGE-4148 RETURN 2: only the model disagreed; what he said before the retake stays for his answer
            keep.update((k, v) for k, v in (state.get("fields") or {}).items() if k in _LISTING_FACTS)
        state.update(playbook="add_product", fields=keep, question=clarify)
        _say(conv, state, clarify, again=ASK_AGAIN)
        return "question"
    if action["action"] == "reply":
        _say(conv, state, action["say"], long_ok=True)
        return "simple-reply"
    if pb and pb.name == "add_product":
        prior = state.get("fields") or {} if state.get("playbook") == pb.name and not state.get("card") else {}
        extra_view = False
        # A separate, uncaptioned reverse view can arrive while the owner is
        # answering the price question. Join only the exact earlier batch
        # when the same product and its already identified front remain.
        if (originals and not bad and state.get("question") and not listing_photos and not _retake_open(state)
                and not msg.text.replace("\ufffc", "").strip() and prior.get("name")
                and prior.get("photo_view") in _DISPLAY_VIEWS and clean.get("photo_view") in _DISPLAY_VIEWS
                and clean.get("photo") and clean["photo"] == prior.get("photo") and clean["photo"] <= len(earlier_batch)
                and ctx["photos"] == [*earlier_batch, *ctx["batch"]]
                and all(clean.get(k) == prior.get(k) for k in ("name", "brand", "category"))):
            ctx["batch"] = state["batch"] = ctx["photos"]
            extra_view = True
        if not (state.get("card") or listing_photos or state.get("question") in (PICK_ITEM, PAIR_CHECK)):
            for k, v in _purchase_facts(ctx["said"]).items():
                if k not in clean and k not in bad:
                    clean[k] = v
            if not ctx["photos"] and not bad and (sale := _typed_listing_numbers(ctx["said"], clean)):
                # The owner can give a price before the first photo, even
                # when the model asks for that photo without copying the sale.
                clean, missing, bad = pb_mod.check(pb, {**clean, **sale}, ctx)
        # A price answer for an unchanged batch cannot move the verified
        # front to a different panel if the model numbers them differently.
        if (not originals and not bad and not listing_photos and ctx["photos"] == ctx["batch"]
                and prior.get("photo_view") in _DISPLAY_VIEWS and prior.get("photo")
                and clean.get("photo_view") != "different" and not _SELECTED_PHOTO.search(ctx["said"])
                and _typed_listing_numbers(ctx["said"], clean)):
            clean.update(photo=prior["photo"], photo_view=prior["photo_view"])
            if prior.get("image_alt"):
                clean["image_alt"] = prior["image_alt"]
            clean, missing, bad = pb_mod.check(pb, clean, ctx)
        if _check_panels(conv, state, clean, ctx, new_batch=bool(originals)):
            return "question"
        if _front_missing(conv, state, clean, ctx):
            return "question"
        if clean.get("photo") and clean.get("photo_view") in _DISPLAY_VIEWS:
            if state.pop("needs_front", False):
                clean, missing, bad = pb_mod.check(pb, {**prior, **clean}, ctx)
            if not (state.get("card") or listing_photos or state.get("question") in (PICK_ITEM, PAIR_CHECK)):
                # Owner figures survive a price-first turn or another photo.
                # A conflicting model answer still goes to the existing checks.
                facts = {k: prior[k] for k in _LISTING_FACTS if k in prior and k not in clean}
                typed = _typed_listing_numbers(ctx["said"], clean)
                if typed:
                    facts.update(typed)
                if facts and not bad:
                    clean, missing, bad = pb_mod.check(pb, {**clean, **facts}, ctx)
            if (not proposing or missing) and not clean.get("price"):
                _polish_start(conv, [ctx["photos"][clean["photo"] - 1]], new_item=True, single=clean["photo_view"] == "shelf_front")
    if action["action"] == "ask_owner" or pb is None:
        if (pb and pb.name == "add_product" and not state.get("card") and not listing_photos
                and not clean.get("till_too") and not state.get("needs_front")):
            # A generated acknowledgement can echo purchase figures. Ask
            # only for the missing public fact, without quoting the owner.
            private_facts = any(k in clean or k in prior for k in ("cost", "qty", "supplier"))
            if not ctx["photos"] and (private_facts or clean.get("price")):
                action = {**action, "say": pb_mod.question(pb, ["photo"])}
            elif extra_view and missing == ["price"] and re.search(r"\b(price|sell|charge)\b", state["question"], re.I):
                action = {**action, "say": "I kept this view with the same item."}
            elif private_facts and not clean.get("price") and clean.get("photo_view") in _DISPLAY_VIEWS:
                action = {**action, "say": "What price should it sell for?"}
        pending = state.get("playbook")
        if not (pending and pending not in brain_mod.READ_ONLY and brain_mod.only_asks(ctx["said"])):
            if pb is not None:
                state.update(playbook=pb.name, fields={**(state.get("fields") or {}), **clean} if pending == pb.name else clean)
            if not pending and not state.get("card"):
                edit = pb and pb.name == "change_photo" and msg.attachments == 1 and originals == ctx["photos"]
                # AGE-4148: a model that read two photos as one product (add_product with its chosen photo) asks no pair question
                pair = (msg.attachments == 2 and (pb is None or (pb.name == "add_product" and not clean.get("photo")))
                        and not brain_mod.only_asks(ctx["said"]))
                if edit or pair:
                    state["question_photos"] = originals
                    if pair:
                        state["pair_caption"] = ctx["said"]
            state["question"] = action["say"]
        _say(conv, state, action["say"], again=ASK_AGAIN, long_ok=True)
        return "question"
    # A model-supplied price still needs the same private purchase facts as a recovered price.
    if (pb.name == "add_product" and missing in ([], ["price"]) and not bad and not clean.get("till_too")
            and msg.attachments == len(ctx["photos"]) == 1 and not (state.get("playbook") or state.get("card"))
            and brain_mod.evidence_problem(action, [ctx["said"]]) is None):
        typed = _typed_listing_numbers(ctx["said"], clean)
        if typed:
            verified, missing_again, bad_again = pb_mod.check(pb, {**clean, **typed}, ctx)
            if not (missing_again or bad_again):
                clean, missing = verified, []
            elif not missing_again:
                typed = None  # the sale checks out, but an added private field cannot be stored as supplied
        if typed is None:
            ask = "Can you confirm what you paid and how many you bought? Nothing changed."
            state.update(playbook=pb.name, fields={k: v for k, v in clean.items() if k not in ("cost", "qty")}, question=ask)
            _say(conv, state, ask)
            return "question"
    if missing:
        ask = pb_mod.question(pb, missing) or action["say"] or "Could you tell me a bit more?"
        if listing_photos and pb.name == "add_product" and len(ctx["photos"]) == 1 and clean.get("price") and clean.get("photo"):
            state["question_photos"] = ctx["photos"]
        state.update(playbook=pb.name, fields=clean, question=ask)
        _say(conv, state, ask, again=ASK_AGAIN)
        return "question"
    plan = executors.EXECUTORS[pb.executor](clean, ctx)
    asked = state.pop("question", None)
    if "reply" in plan:
        _say(conv, state, plan["reply"], long_ok=True)
        return "simple-reply"
    if "command" in plan:
        verb, code = plan["command"]
        for k in ("playbook", "fields", "card"):
            state.pop(k, None)
        return conv._command(msg, now, verb, code)
    if "till" in plan or "till_read" in plan:
        return _till(conv, msg, now, plan, state)
    return _draft(conv, msg, now, pb, plan, clean, state, action["say"], asked, content.products, caption=caption)


# AGE-2149 (G 12-08: the same sentence answered two different questions): a reply identical to Hass's last one in this
# chat says so first, so two owner messages never get the exact same text back.
SAID_AGAIN = "I checked again and it's the same: "
ASK_AGAIN = "Sorry, I still need this: "
SAME_CARD = "Here is that card again, with the same code:"
SAME_CARD_ONCE_MORE = "Same card once more, still waiting for your yes:"  # RETURN 1: a re-show right after a re-show


def _last(state):
    return next((t["hass"] for t in reversed(state.get("turns", [])) if "hass" in t), None)


def _same(a, b) -> bool:
    from hass import voice
    a, b = " ".join(voice.plain(a).split()), " ".join(voice.plain(b).split())  # as sent: the owner-word marks removed
    return a == b or (len(a) > 250 and a[:250] == b[:250])  # the kept turn is cut at 300 characters


def _say(conv, state, text, again=SAID_AGAIN, **kw):
    last = _last(state)
    if last is not None and _same(text, last):
        text = again + text
    conv._reply(text, **kw)


def _till(conv, msg, now, plan, state):
    from hass import editor as editor_mod
    from hass.simple import till_look
    till = getattr(conv, "till", None)
    if till is None:
        _say(conv, state, TILL_OFF)
        return "till-read" if "till_read" in plan else "till-write-refused"
    if "till_read" in plan:  # AGE-2149: his words AND the website product's brand + name, matched word by word
        _say(conv, state, till_look.answer(till, plan["till_read"], plan.get("item"), plan.get("also") or [], now), long_ok=True)
        return "till-read"
    intent = till.parse(plan["till"])
    if intent is None:
        _say(conv, state, TILL_OFF)
        return "till-read"
    _say(conv, state, till.answer(intent, now, sender=conv._asker, chat=msg.chat, worktree=lambda: editor_mod._load(str(conv.sdir))[2]),
         long_ok=True)
    return {"write": "till-write-refused", "till": "till-draft"}.get(intent[0], "till-read")


CHECK_LABEL = ("The new picture is styled from your photo. Please check the label on it matches your product, "
               "and that no part is missing, before you say yes.\n")


def _check_note(conv, plan, draft):
    """AGE-2408 (G: A): a change-photo card whose styled picture the label check could not confirm says so first (a new
    product's listing card says it in its own Picture line)."""
    if "listing" in plan or conv.settings.get(photo_polish.OWNER_CHECK_SETTING) is not True:
        return ""
    for op in plan.get("ops", []):
        sha = (op.get("args") or {}).get("photo") if op.get("op") == "product.set_photo" else None
        try:
            attempt = draft.get("photo_attempts", {}).get(sha, 0)
            if isinstance(sha, str) and photo_polish.polished(conv.settings["mediaRoot"], sha, attempt=attempt) is None \
                    and photo_polish.to_check(conv.settings["mediaRoot"], sha, attempt=attempt) is not None:
                return CHECK_LABEL
        except Exception:  # noqa: BLE001 - no note is the card as before
            continue
    return ""


def _prepare(conv, ops):
    return conv.editor.prepare(ops, skills=()) if hasattr(conv.editor, "gate") else conv.editor.prepare(ops)


def _drop_claims(plan, draft):
    """A new product's description sentence that trips the live content gate is dropped (rail in code, the model's words
    are never trusted for claims). Returns the new plan, or None when nothing could be dropped."""
    from hass import product_claims
    reasons = live_policy.check(draft)
    if not reasons or not any(r.startswith("protected sentences") for r in reasons):
        return None
    args = plan["ops"][0]["args"]
    product = {"category": args.get("category")}
    kept = [s for s in re.split(r"(?<=[.!?])\s+", args["description"]) if s and not product_claims.protected(s, product)[1]]
    if not kept or " ".join(kept) == args["description"]:
        return None
    new = json.loads(json.dumps(plan))
    new["ops"][0]["args"]["description"] = " ".join(kept)
    new["listing"]["description"] = " ".join(kept)
    return new


def _repair_description(conv, now, plan, draft, owner_words):
    """Keep the checked listing and picture fixed. Only a new description may cross this boundary."""
    listing = plan["listing"]
    rewrite = getattr(conv.simple_brain, "rewrite_description", None)
    if not callable(rewrite) or not _spend(conv, now):
        return None
    try:
        text = pb_mod.plain(rewrite(listing["name"], listing["description"]), 300)
    except Exception:  # noqa: BLE001 - never quote the runner's response or error in chat
        return None
    if house_style.check_description(text, owner_text=owner_words)["hard_failures"]:
        return None
    if _listing_leak({**listing, "description": text}, owner_words):
        return None
    changed = json.loads(json.dumps(plan))
    changed["ops"][0]["args"]["description"] = changed["listing"]["description"] = text
    prepared = _prepare(conv, changed["ops"])
    if prepared.get("result") != "ok":
        return None
    candidate = prepared["draft"]
    if (any(candidate.get(key) != draft.get(key) for key in ("assets", "base", "environment", "photo_attempts"))
            or live_policy.check(candidate)):
        return None
    return changed, candidate


NUMBER_WORDS = {**private.ONES, "twenty": private.TENS["twenty"]}
PRICE_CHECK = "Just to check, so nothing private goes on the website: what price should it sell for?"
CAPTION_CHECK = "I read conflicting amounts. Please confirm one selling price and unit, plus any purchase details."
PHOTO_CHECK = "Please confirm the selling price and purchase details for this photo. Nothing changed."
PAIR_CHECK = "Are these two views of one product? Say 'one product', or give the photo number and selling price for one item."
PICK_ITEM = "Which item should I list first? Give its photo number, selling price and any purchase details."
PAIR_MISSING = "I can't read both photos now. Please resend the photos with the price."
KEPT_PHOTOS = "I couldn't look at the photos just now, so nothing changed yet. I kept them: send the selling price and I'll try again."
KEPT_PHOTO = "I couldn't look at the photo just now, so nothing changed yet. I kept it: send the selling price and I'll try again."
KEPT_ANSWER_PHOTOS = ("I still couldn't look at the photos, so nothing changed yet. I kept them and your answer: say 'try again' "
                      "in a few minutes.")
KEPT_ANSWER_PHOTO = ("I still couldn't look at the photo, so nothing changed yet. I kept it and your answer: say 'try again' "
                     "in a few minutes.")
KEPT = (KEPT_PHOTOS, KEPT_PHOTO, KEPT_ANSWER_PHOTOS, KEPT_ANSWER_PHOTO)
PRIVATE_LEAK = ("I couldn't write that listing without what you paid, how many you have or who you buy from showing, so nothing "
                "changed. Please send it again.")
# AGE-4148 (12-14 live): a new item whose photo the house style cannot use (G 12-09: ask for a retake, never a raw-photo
# card). The retake is asked once; asked again it says what is kept and the one way on, never the same sentence twice.
FRONT_NEEDED = "Could you send the front of the package showing the brand and product name?"
FRONT_WAIT = "I saved the details. The front of the package is still missing."
ITEM_DROPPED = "Okay, I've dropped that new item, so nothing changed."


_NUMBER = rf"(?:\d+|(?:{'|'.join(private.TENS)})(?:[- ](?:{'|'.join(private.ONES)}))?|{'|'.join(NUMBER_WORDS)})"
_PHOTO_INDEX = rf"(?:# *)?{_NUMBER}\b(?!\.\d| +(?:each|apiece|bucks?|dollars?|per (?:lb|pound))\b)"
_PHOTO = r"(?:photo|image|picture|shot)"
_SELECTED_PHOTO = re.compile(rf"(?:^|\b(?:use|choose|pick|start with) +){_PHOTO} *(?:(?:number|no\.?) *)?({_PHOTO_INDEX})", re.I)
_PHOTO_REFERENCE = re.compile(
    rf"\b{_PHOTO}s? *(?:(?:numbers?|no\.?) *)?{_PHOTO_INDEX}(?: *(?:and|&|/|,(?: +and)?) *{_PHOTO_INDEX})*", re.I)
_COUNT = re.compile(rf"\b(?<![$.]){_NUMBER} +(?:{_PHOTO}|side|item|product)s?\b", re.I)
_SIZE = re.compile(rf"(?<![\w$.]){_NUMBER}(?:\.\d+)?(?= *-?(?:{private.SIZE_AFTER.pattern}| *qts?\b))", re.I)


def _selected_photo_matches(text, originals, photos, selected):
    """An owner numbers the original attachments. The model indexes only readable images."""
    from hass.skills import item_intake
    for match in _SELECTED_PHOTO.finditer(" ".join(text.split())):
        index = item_intake._whole(match[1].lower().lstrip("# "))
        if (not index or index > len(originals) or type(selected) is not int or not 1 <= selected <= len(photos)
                or originals[index - 1] != photos[selected - 1]):
            return False
    return True


def _without_labels(words, references):
    text = re.sub(r"\$ +(?=\d)", "$", " ".join(words.split()))
    return _SIZE.sub(" size ", references.sub(" photo ", text))


def _amounts(words) -> set:
    """Read whole amounts once per turn. Photo references and sizes don't support a sale. Privacy sees the original."""
    out = set()
    for turn in words.splitlines():
        if re.search(r"\bcents?\b", turn, re.I):
            continue  # only a complete money answer can support dollars and cents, never its parts
        evidence = _COUNT.sub(" photo ", _without_labels(turn, _PHOTO_REFERENCE))
        out |= private.numbers(evidence, lone_one=True)
    return out


def _purchase_amount(price, evidence):
    """Check the owner's buying and stock clauses even if the model left all private fields blank."""
    from hass.skills import item_intake
    for _, _, part in item_intake.caption_spans(evidence):
        for clause in private.clauses(part):
            cue = private.BUYING.search(clause) or re.search(r"\b(?:qty|quantity)\b", clause, re.I)
            if not cue:
                continue
            # A count can precede "in stock". A sale before "from Acme Wholesale" is still a sale.
            suffix = re.fullmatch(r"(?:in )?stock|left|on hand|cases?|boxes", cue[0], re.I)
            if price in private.numbers(clause if suffix else clause[cue.end():], lone_one=True):
                return True
    return False


def _explicit_sale(text, price, basis, parsed, rest):
    """After a price question accept a single complete answer, never an amount picked from prose."""
    from hass.skills import intake_simple, item_intake

    if parsed.get("price") == price and not rest.strip():
        return True
    text = " ".join(text.lower().split()).rstrip(".!")
    if edit := intake_simple.PRICE_EDIT.fullmatch(text):
        amount, unit = item_intake._parse_money(edit["amount"]), edit["unit"]
    else:
        # Short replies such as "4", "4 each" or "four" need no currency sign.
        bare = re.fullmatch(r"(.+?)(?:\s+(each|apiece|(?:per|a) (?:pound|lb)))?", text)
        if not bare:
            return False
        words = item_intake._word_number(bare[1]) if re.fullmatch(r"[a-z]+(?:[- ][a-z]+)?", bare[1]) else None
        if words is None and not re.fullmatch(r"\d{1,6}(?:\.\d{1,2})?", bare[1]):
            return False
        amount, unit = (f"{words}.00" if words is not None else item_intake._parse_money(bare[1])), bare[2]
    return amount == price and (not unit or ("pound" if unit.endswith(("lb", "pound")) else "item") == basis)


def _listing_leak(listing, owner_words):
    intake = listing["intake"]
    public = " ".join(str(listing.get(k) or "") for k in ("name", "maker", "description", "image_alt"))
    return private.leak(public, owner_words, intake.get("price"), intake.get("cost"), intake.get("qty"), intake.get("supplier_private"))


def check_listing(listing, owner_words, confirmed=False, latest=""):
    """RETURN 1 (code boundary, never only the prompt) for a model-filled listing. Returns None when it may be drafted, else
    (reply, keep_asking):
    - the selling price is one the owner wrote: when the classic caption parser reads a sale price in his LATEST message
      ("sell at 4", "$4"), the model's price must be that one; in any case the amount must be in his words ("4", "four");
    - a price equal to what he paid or to his count is asked back once (it may be the private number in the wrong place);
    - no public text (name, brand, description, picture words) carries the cost, the count, the supplier or money words."""
    from hass.skills import item_intake
    owner_words, latest = _listing_words(owner_words), _listing_words(latest)
    got = listing["intake"]
    price, cost, qty = got.get("price"), got.get("cost"), got.get("qty")
    try:
        rest, parsed = item_intake.caption_answers(latest, require_consistent=True) if latest else ("", {})
    except Exception:  # noqa: BLE001 - an unreadable answer cannot confirm a sale
        return PRICE_CHECK, True
    if parsed is None:
        return CAPTION_CHECK, True
    if (parsed.get("price") not in (None, price) or parsed.get("sold_by") not in (None, got.get("sold_by"))
            or parsed.get("price_unit")
            or (re.search(r"\b(?:or|either|maybe|about|around|between)\b", rest, re.I)
                and private.numbers(rest, lone_one=True))):
        return PRICE_CHECK, True
    # A question about the price needs an actual answer this turn. Neither a photo count nor
    # a number from a buying clause is a sale, even when the model omitted cost and quantity.
    evidence = latest if confirmed else owner_words
    if confirmed or (parsed.get("price") != price and price not in _amounts(evidence)):
        # An unambiguous complete answer such as "price is a dollar" can contain no digits or number words.
        if not _explicit_sale(latest, price, got.get("sold_by"), parsed, rest):
            return PRICE_CHECK, True
    if price == parsed.get("cost") or _purchase_amount(price, evidence):
        return PRICE_CHECK, True
    if not confirmed and (price == cost or (qty is not None and price == f"{qty}.00")):
        return PRICE_CHECK, True
    if _listing_leak(listing, owner_words):  # RETURN 1: from his words too, not only the model's labels
        return PRIVATE_LEAK, False
    return None


def _same_card(conv, old, plan):
    """AGE-2149 (Brief 12: the preview code is the request's key): the same change asked again ("send me the card") is the
    SAME waiting card shown again with its own code, never a second card. (row, draft) or None."""
    if "listing" in plan or old is None or json.loads(old["ops_json"] or "[]") != json.loads(json.dumps(plan["ops"])):
        return None
    try:
        draft = (conv.editor.show(old["change_id"]) or {}).get("draft")
    except Exception:  # noqa: BLE001 - an unreadable draft: a fresh card is drafted as before
        return None
    return (old, draft) if draft else None


def _listing_args(old):
    try:
        return next(o["args"] for o in json.loads(old["ops_json"] or "[]") if o.get("op") == "product.add")
    except (StopIteration, ValueError, TypeError, KeyError, AttributeError):
        return {}


def _other_item(old, plan) -> bool:
    """AGE-2239 (suite ph-second-item-own-card): a new listing is a DIFFERENT product from the waiting card when its photo
    is not the card's photo and the two names share no word; it then gets its own card and the waiting one stays."""
    was = _listing_args(old)
    new = plan["ops"][0]["args"]
    if was.get("photo") == new.get("photo"):
        return False
    names = [{w for w in re.findall(r"[a-z]{3,}", str(a.get("name") or "").lower())} for a in (was, new)]
    return bool(names[0] and names[1]) and not names[0] & names[1]


_CARD_CODE = re.compile(r"\b(?:card|preview) #?([a-f0-9]{4,12})\b", re.I)


def _listing_revision(row, record):
    """The editor hash covers the public proposal only. Keep a reference, never a second copy of the purchase."""
    private_hash = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest() if record is not None else None
    return [row["draft_hash"], private_hash]


def _card_purchase(conv, state, row, *, discard=False, description=False):
    """The public revision and its private record must both match this owner's waiting card."""
    code = row["code"]
    pending = None
    if conv.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='intake_pending'").fetchone():
        pending = conv.db.execute("SELECT record_json FROM intake_pending WHERE code = ?", (code,)).fetchone()
    try:
        rec = json.loads(pending[0]) if pending else None
        if pending and not isinstance(rec, dict):
            return None
        saved = state.get("listing_revisions", {}).get(code)
        expected = _listing_revision(row, rec)
        fixed = {}
        # A description edit can carry forward the same availability, never set it.
        # Keep older discard-only references ineligible for any edit.
        if ((discard or description) and isinstance(saved, list) and len(saved) == 3
                and saved[2] in ("yes", "no", "limited")):
            fixed["availability"] = saved[2]
            expected.append(saved[2])
        if saved != expected and not (discard and saved == [*expected, "discard-only"]):
            return None
        facts = rec["answers"] if rec else {}
        return rec, {"cost": facts.get("cost"), "qty": facts.get("qty"), "supplier": (rec or {}).get("supplier"), **fixed}
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None


def _listing_edit(conv, now, state, words, target, pb, clean, plan, *, description=False):
    """Match the correction to one of this owner's waiting listings. Never edit the other or add a third."""
    from hass.skills import intake_simple, item_intake

    code = target[1].lower() if target else state.get("card")
    if target:
        if words[:target.start()].lower() not in ("", "for ", "for the "):
            return None
        words = words[target.end():].lstrip(" ,:-")
    edit = intake_simple.PRICE_EDIT.fullmatch(words)
    row = conv._by_code(code, ("proposed",)) if code else None
    if not row or conv._expiry(row) <= now or clean.get("till_too") or (clean.get("availability") and not description):
        return None
    draft = conv._again_original(row)
    if not draft or len(draft["ops"]) != 1 or draft["ops"][0]["op"] != "product.add":
        return None
    args = draft["ops"][0]["args"]
    proposed = plan["ops"][0]["args"]
    if description:
        # A rewrite can omit optional fields. Keep the verified maker and alt text in that case.
        for field, key in (("brand", "brand"), ("image_alt", "imageAlt")):
            if field not in clean and proposed[key] != args.get(key):
                clean = {**clean, field: args.get(key)}
    elif edit:
        basis = str(args.get("sellingPrice")).partition(" ")[2]
        if edit["unit"]:
            basis = "per lb" if re.search(r"lb|pound", edit["unit"], re.I) else "each"
        if (item_intake._parse_money(edit["amount"]) != clean["price"]
                or {**args, "sellingPrice": clean["price"] + " " + basis} != proposed):
            return None
    elif re.fullmatch(r"call it " + re.escape(clean["name"]) + r"[.!]?", words, re.I):
        renamed = {**args, "name": clean["name"]}
        if args.get("imageAlt") == args.get("name"):
            renamed["imageAlt"] = clean["name"]
        if proposed != renamed:
            return None
    else:
        return None
    # Look up only the verified owner card. The current conversation fields can be for the other product.
    if (bound := _card_purchase(conv, state, row, description=description)) is None:
        return None
    rec, purchase = bound
    if any(clean.get(k) not in (None, purchase.get(k)) for k in ("cost", "qty", "supplier", "availability")):
        return None
    clean, missing, bad = pb_mod.check(pb, {**clean, **purchase}, state)
    if missing or bad:
        return None
    # AGE-4148: that card's own supporting photos (kept in its private record), never this request's other photos
    card_ctx = {**state, "supporting": (rec or {}).get("supporting_photos") or []}
    plan = executors.product_add(clean, card_ctx)
    if description:
        revised = {**args, "description": clean["description"]}
        if plan["ops"] != [{"op": "product.add", "args": revised}]:
            return None
    return {**state, "playbook": pb.name, "card": code}, clean, plan, words


def _draft(conv, msg, now, pb, plan, clean, state, say, asked, products, *, caption=None):
    """The executor's ops through the ordinary editor.prepare, then the ordinary proposal: draft row, preview card, exact
    yes code. A changed listing description needs fresh approval. Resends and price or name edits keep their code."""
    from hass import conversation as cmod
    from hass.ops import catalog, photos as photos_mod
    from hass.skills import item_intake
    if "listing" in plan:
        if clean.get("photo_view") not in _DISPLAY_VIEWS:
            _say(conv, state, FRONT_NEEDED)
            return "question"
        owner = ["" if PHOTO_TURN.fullmatch(t["owner"]) else t["owner"] for t in state.get("turns", []) if "owner" in t]
        if owner:
            words = " ".join(owner[-1].split())
            target = _CARD_CODE.search(words)
            waiting = []
            if not msg.attachments and state.get("card") and state.get("playbook") == pb.name:
                waiting = [r for r in conv._drafts("state = 'proposed' AND chat = ?", msg.chat)
                           if '"product.add"' in (r["ops_json"] or "") and conv._mine(r) and conv._expiry(r) > now]
            prior = state.get("fields") or {}
            if (not target and len(waiting) > 1 and asked == pb.fields["price"]["ask"] and not prior.get("price")
                    and prior.get("photo") and prior.get("name")):
                # A new photo can be waiting for its own sale while an earlier preview is still open.
                # Require the same item and picture as the question and a fresh price from this answer.
                state["question"] = asked  # keep the question open if either the identity or the price check fails
                if (any(prior.get(k) != clean.get(k) for k in ("photo", "name", "cost", "qty", "supplier"))
                        or clean.get("till_too") or not all(_other_item(r, plan) for r in waiting)):
                    conv._reply("I couldn't match that price to the new photo. Please confirm its selling price.")
                    return "question"
                state = {**state, "card": None}
                state.pop("question")
                asked = PRICE_CHECK
            elif target or any(r["code"] != state["card"] for r in waiting):
                change = None if msg.attachments else _listing_edit(conv, now, state, words, target, pb, clean, plan)
                if not change:
                    conv._reply("I couldn't match that edit. Nothing changed. Say 'status' for the codes, "
                                "then tell me the card code and its new price or name.")
                    return "question"
                state, clean, plan, caption = change
            elif waiting and _listing_args(waiting[0]).get("description") != clean["description"]:
                change = _listing_edit(conv, now, state, words, None, pb, clean, plan, description=True)
                if not change:
                    conv._reply("I couldn't verify that edit. Your earlier preview is unchanged.")
                    return "not-drafted"
                state, clean, plan, caption = change
        # Keep the original owner evidence for this one open request even
        # after repeated photo retries push it out of the model's last turns.
        evidence = state.get("listing_evidence", []) if _retake_open(state) else []
        if (stop := check_listing(plan["listing"], "\n".join([*evidence, *owner]), confirmed=asked in (PRICE_CHECK, CAPTION_CHECK, PHOTO_CHECK),
                                  latest=caption or (owner[-1] if owner else ""))) is not None:
            reply, keep = stop
            conv._reply(reply)
            if keep:
                disputed = ("price", "unit", "cost", "qty") if reply == CAPTION_CHECK else ("price",)
                state.update(playbook=pb.name, fields={k: v for k, v in clean.items() if k not in disputed}, question=reply)
            return "question" if keep else "not-drafted"
        sha = plan["listing"]["photo"]
        if conv._photo_on_product(sha, products=products):
            # The rejected picture may have supplied the wrong name, brand and copy. Keep the owner's figures.
            state.update(playbook=pb.name, fields={k: v for k, v in clean.items() if k in _LISTING_FACTS}, question=REPLACE_PHOTO,
                         photos=[s for s in state["photos"] if s != sha])
            _say(conv, state, REPLACE_PHOTO, again=ASK_AGAIN)
            return "question"
    elif private.change_leak(plan["ops"], "\n".join(t["owner"] for t in state.get("turns", []) if "owner" in t)):
        conv._reply(PRIVATE_LEAK)  # a count or supplier from his words in a description, notice, FAQ or page: fail closed
        return "not-drafted"
    old = conv._by_code(state["card"], ("proposed",)) if state.get("card") and state.get("playbook") == pb.name else None
    if old is not None and conv._expiry(old) <= now:
        old = None  # the intake can outlast the approval; never re-show or refresh an expired code
    if (same := _same_card(conv, old, plan)) is not None:
        from hass import voice
        # never the same text as the reply before it: the first re-show and a re-show right after a re-show differ
        last = voice.plain(_last(state) or "")
        conv._proposal_reply(same[0], same[1], prefix=(SAME_CARD_ONCE_MORE if last.startswith(SAME_CARD) else SAME_CARD) + "\n")
        _save(conv, msg.chat, state, now)
        return "proposed"
    _polish_wait(conv, plan["ops"], single=clean.get("photo_view") == "shelf_front")
    out = _prepare(conv, plan["ops"])
    if out.get("result") == "ok" and "listing" in plan and (fixed := _drop_claims(plan, out["draft"])) is not None:
        plan, out = fixed, _prepare(conv, fixed["ops"])
        clean = {**clean, "description": fixed["listing"]["description"]}  # resends must rebuild the same card
    if out.get("result") == "needs-details":
        conv._reply(out.get("question") or "Could you tell me a bit more?")
        state.update(playbook=pb.name, fields=clean, question=out.get("question"))
        return "question"
    if out.get("result") == "refused" and out.get("reason") == catalog.NOT_CHECKED_TODAY:
        return conv._ask_shelf(msg, now, {"ops": plan["ops"]}, [])  # the shelf question first, as on the classic path
    if out.get("result") != "ok":
        if "listing" in plan and cmod._reason(out) in photos_mod.RETAKE.values():
            state.setdefault("listing_evidence", owner)
            return _retake(conv, state, pb, clean, plan["listing"], new_photos=bool(msg.attachments))
        conv._reply(conv._plain(cmod._reason(out)))
        return "not-drafted"
    draft = out["draft"]
    listing = plan.get("listing")
    if old is not None and listing and _other_item(old, plan):
        old = None  # another product: its own card; the waiting card keeps its code and stays in "other waiting changes"
    if listing and conv.settings.get("houseRender") is True and not live_policy.check(draft):
        # A protected or private draft must never be turned into an approvable one by a rewrite.
        words = _listing_words("\n".join([*evidence, *owner]))
        if house_style.check_description(listing["description"], owner_text=words)["hard_failures"]:
            repaired = _repair_description(conv, now, plan, draft, words)
            if repaired is None:
                if old is not None:
                    conv._reply("I couldn't fit that description on the card. Your earlier preview is unchanged.")
                    return "not-drafted"
                answer = "I kept the photo and price. I couldn't fit the description on the card. Say “try again” for a fresh preview."
                state.update(playbook=pb.name, fields={k: v for k, v in clean.items() if k != "description"},
                             question=answer, card=None)
                state.pop("retake", None)
                _say(conv, state, answer, long_ok=True)
                return "question"
            plan, draft = repaired
            listing = plan["listing"]
            clean = {**clean, "description": listing["description"]}
    conv._intake_listing = listing
    try:
        if old is not None and listing and _listing_args(old).get("description") == listing["description"]:
            conv._audit("refused", old, "replaced")
            row = conv._propose(draft, msg.sender, now, row=old)  # same code, fresh hash, base and expiry
        else:
            row = conv._propose(draft, msg.sender, now, like=old)
            if old is not None:
                conv._audit("refused", old, "replaced")
                conv._move(old, "rejected", reason="revised", replaced_by=row["code"])
                for item in state.get("photo_history", []):
                    if item.get("code") == old["code"]:
                        item["code"] = row["code"]
        conv._last_draft_code = row["code"]
        got = listing["intake"] if listing else {}
        rec = None
        if listing and (any(got.get(k) is not None for k in ("cost", "qty", "supplier_private"))
                        or listing.get("supporting_photos")):
            intake = {k: got.get(k) for k in ("price", "cost", "qty", "sold_by") if got.get(k) is not None}
            if "qty" in intake:
                intake["qty_unit"] = "each"
            rec = item_intake.record(row["code"], listing["name"], listing.get("maker"), listing["shelf"], None, listing["photo"], intake, now)
            if got.get("supplier_private"):
                rec["supplier"] = got["supplier_private"]  # RETURN 2: private, saved with the record when this card is applied
            if listing.get("supporting_photos"):
                rec["supporting_photos"] = listing["supporting_photos"]  # AGE-4148: the same product's other photos
            item_intake.keep_pending(conv.db, row["code"], rec, now)  # private: saved only when this card is applied
        conv._proposal_reply(row, draft, prefix=_check_note(conv, plan, draft) + ((say + "\n") if say and not listing else ""))
    finally:
        conv._intake_listing = None
    state.update(playbook=pb.name, fields=clean, card=row["code"])
    for key in ("retake", "asked_retake", "declined_retake", "needs_front", "listing_evidence"):
        state.pop(key, None)
    if listing:
        # Same four-card limit as the conversation. These references are never sent to the model.
        peers = [item["code"] for item in _waiting(conv, msg.chat, now) if item["code"] != row["code"]][-3:]
        refs = {k: v for k, v in state.get("listing_revisions", {}).items() if k in peers}
        if not clean.get("till_too"):
            refs[row["code"]] = _listing_revision(row, rec)
            if clean.get("availability"):
                # These cards still cannot supply figures for a price, name or photo change.
                refs[row["code"]].append(clean["availability"])
        state["listing_revisions"] = refs
    _save(conv, msg.chat, state, now)
    return "proposed"
