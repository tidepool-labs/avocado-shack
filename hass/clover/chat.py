"""HASS-CLOVER-2: the owner's till questions in the chat, answered from the PRIVATE cache (never a model). A question about ONE item
reads that item again first when the cache is over 5 minutes old (one GET with the read key, through `live`; AGE-7674).

Three reads: "how many <item> do we have", "low stock", "is <item> in stock". Answers come from hass/clover/reads.py templates with the
voice rules there: plain words, the count as the till has it; older than 75 minutes says "as of <time>"; when the last pull failed it
starts "I can't reach the till right now"; nothing is quoted from a pull over 24 hours old. There are NO writes: any request to add or
change a till item, a count or a price gets WRITE_REPLY (writes come later, behind a separate approval and a write token).

The desk exists only when host.json has a `clover` block (hass/host.py make_worker). Without one, the conversation never calls it and
nothing changes. A question about something else (a hike, sign-ups, the website, drafts, ...) is not claimed: `parse` returns None and
the message goes on to the usual handling. "how many <x>" / "is <x> in stock" are claimed only when they use stock words or <x> names
a till item.
"""
import json, re  # noqa: E401
from dataclasses import replace
from decimal import Decimal

from hass import voice
from hass.clover import batch, cache, drafts as d, links as linkmod, reads, reports
from hass.clover.apply import NOT_OWNER, ApplyEngine
from hass.clover.client import CloverNotFound, SessionEnded
from hass.clover.config import from_settings
from hass.clover.mapper import (CATEGORIES, MapError, NotExact, ambiguous_reply, cents_from_text, format_money, norm_name, parse_item, parse_items,
                                parse_site_product, resolve_exact)

WRITE_REPLY = "I can read the till but I can't change it yet."
# HASS-CLOVER-4: the owner's till changes by fixed words (docs/hass/CLOVER.md section 5), tried only with a write engine attached.
TILL_WRITES = (("received", re.compile(r"(?:we )?received (?P<n>\d+(?:\.\d+)?) (?:of )?(?P<q>.+)", re.I)),
               ("price", re.compile(r"change (?:the )?price (?:of|for) (?P<q>.+?) to (?P<n>\$?[\d,]+(?:\.\d+)?)", re.I)),
               ("unit", re.compile(r"sell (?P<q>.+?) (?P<v>by the (?:pound|lb)|each)(?: (?:at|for) (?P<n>\$?[\d,]+(?:\.\d+)?))?", re.I)),
               ("set", re.compile(r"set (?!(?:the )?price\b)(?:the count of )?(?P<q>.+?) to (?P<n>\d+(?:\.\d+)?)", re.I)),
               ("sold_out", re.compile(r"(?P<q>.+?) (?:is |are )?(?:now )?sold out", re.I)),
               ("cost", re.compile(r"(?P<q>.+?) costs us (?P<n>\$?[\d,]+(?:\.\d+)?)(?: each| (?:per|a) (?:lb|pound))?", re.I)),
               ("new", re.compile(r"new (?:(?P<v>hidden) )?(?:till )?item ?: ?(?P<q>.+)", re.I)),
               ("hide", re.compile(r"(?P<v>hide|show) (?P<q>.+?) on the till", re.I)),
               ("category_name", re.compile(r"(?:rename|change the name of) (?:the )?category (?P<q>.+?) to (?P<n>.+) on the till", re.I)),   # before an item's
               ("rename", re.compile(r"(?:rename|change the name of) (?P<q>.+?) to (?P<n>.+) on the till", re.I)),   # AGE-7674: a list of one
               ("category", re.compile(r"put (?P<q>.+) in(?:to)? (?P<n>.+?) on the till", re.I)),   # the last "in": item names have one too
               ("label", re.compile(r"label (?P<q>.+) as (?P<n>.+?) on the till", re.I)),
               ("unlabel", re.compile(r"(?:take|remove) the label (?P<n>.+?) (?:off|from) (?P<q>.+) on the till", re.I)),
               ("choices", re.compile(r"add the choices (?P<n>.+?) to (?P<q>.+) on the till", re.I)),
               ("unchoices", re.compile(r"(?:take|remove) the choices (?P<n>.+?) (?:off|from) (?P<q>.+) on the till", re.I)),
               ("tax", re.compile(r"charge (?P<n>no )?(?:the )?(?:usual |sales )?tax on (?P<q>.+) on the till", re.I)))
# AGE-2237: take off = hidden + not for sale (undo puts it back); delete requires explicit permanence.
TILL_REMOVALS = (("delete", re.compile(r"(?:delete|remove) (?P<q>.+?) (?:from|off) the till (?:permanently|for good|forever)", re.I)),
                 ("delete", re.compile(r"permanently (?:delete|remove) (?P<q>.+?) (?:from|off) the till", re.I)),
                 ("take_off", re.compile(r"(?:take|remove) (?P<q>.+?) (?:off|from) the till", re.I)))
COUNTS = re.compile(r"\s*counts? on the till\s*:(.+)", re.I | re.S)   # AGE-7674: many in one message, also one per line
CODED, SITE_OPS = re.compile(r"(yes|no|undo) ([0-9a-f]{8})"), frozenset({"product.set_availability", "product.clear_availability"})
NEXT = re.compile(r"(?:show me )?(?:the )?next till change")   # AGE-7674: the prepared changes, one yes each
HOW = "I change the till only with a few fixed sentences, like " + voice.quote("set Sunshine olive oil to 7") + ". Say help to see them all."

TILL_DOWN, SITE_UNKNOWN = "I can't reach the till, so nothing was changed.", "I couldn't check the website for that item, so nothing was prepared."
NOT_DONE = {"failed": "I sent that to the till, but when I read it back it did not show the change. I stopped there; nothing else was changed.",
            "uncertain": "I couldn't tell whether the till took that change. I won't send it again; please check that item on the till."}
SITE_NOT_YET = "The till is updated; the website is not yet. Tell me again if the website still needs it."
# writeMode dry-run (DryRunEngine): the yes is recorded with the exact calls it would send; nothing reaches the till or the website.
PRACTICE = ("Practice only: nothing was sent to the till and the website was not changed. I recorded the {n} till call{s} "
            "this would make for {label}.")
SITE_MOVED = ("The website word for that item changed after you were shown this change, so I changed nothing on the till or the website and "
              "kept the newer word. Send the change again if it is still needed.")
HELP = "Till (each needs your yes and its code): " + "; ".join(map(voice.quote, (
    "received 12 Sunshine olive oil", "set Sunshine olive oil to 7", "Sunshine olive oil is sold out", "new item: Sunshine olive oil, 12.50, pantry",
    "new hidden item: Sunshine olive oil, 12.50, pantry", "change price of Sunshine olive oil to 14.00",
    "sell Navel oranges by the pound at 3.99", "sell Navel oranges each at 1.25", "Navel oranges costs us 0.60",
    "new counted till item: Sunshine olive oil, 12.50, stock 7",
    "hide Sunshine olive oil on the till", "show Sunshine olive oil on the till", "rename Sunshine olive oil to Sunshine olive oil 500 ml on the till",
    "put Sunshine olive oil in Pantry on the till", "rename category Snacks to Chips and nuts on the till",
    "label Sunshine olive oil as Local on the till", "take the label Local off Sunshine olive oil on the till",
    "add the choices Slicing to Country loaf on the till", "take the choices Slicing off Country loaf on the till",
    "charge no tax on Sunshine olive oil on the till", "charge tax on Blue mug on the till",
    "count on the till: Sunshine olive oil 7", "next till change",
    "take Sunshine olive oil off the till",
    "delete Sunshine olive oil from the till permanently", "undo <code>"))) + "." \
       + " Website links (owner only): " + "; ".join(map(voice.quote, ("link all <code>", "link Sunshine olive oil to <SKU>", "unlink Sunshine olive oil",
                                                                       "stock yes <code>", "stock no <code>"))) + "."
LINKS = re.compile(r"(?:link all (?P<all>\S+)|link (?P<x>.+) to (?P<sku>\S+)|unlink (?P<u>.+)|stock (?P<w>yes|no) (?P<c>\S+))")
LINK_NO = {"unknown": "I have no waiting link list with that code, so nothing was linked.",
           "stale": "The till or the website changed after that link list was made, so nothing was linked. The list has to be made again."}
STOCK_NO = "That stock code is not waiting for you, so nothing was changed."


class BundleEngine(ApplyEngine):
    """HASS-CLOVER-4: CLOVER-3's engine plus a website word riding on a count (to 0, or up from 0): never a till field, never read back."""

    def offer(self, draft, *, sender, chat, image_sha256=None, preview_session=None):
        if (sender, chat) not in self.owners or ";+;" in chat or any(o.get("op") not in SITE_OPS for o in draft.site_ops):
            raise d.DraftRefused(NOT_OWNER)
        if draft.kind == "set_hidden":   # wording only (not hashed): drafts.build_set_hidden states the 'before' backwards
            w = ("showing", "hidden")
            draft = replace(draft, lines=(draft.lines[0], f"  On the till: {w[draft.before['hidden']]} -> {w[draft.after['hidden']]}", *draft.lines[2:]))
        return self._offer(draft, sender, chat, image_sha256, preview_session)

    _matches = staticmethod(lambda entry, raw: ApplyEngine._matches({**entry, "after": {k: v for k, v in entry["after"].items() if k != "site"}}, raw))

    def undo(self, code, *, sender, chat, site=lambda item_id: None):
        if (sender, chat) not in self.owners or ";+;" in chat:
            raise d.DraftRefused(NOT_OWNER)
        if (back := batch.undo(self, code, sender=sender, chat=chat)) is not None:   # a list: the reverse list, its own code and yes
            return back
        with self.journal.locked() as db:   # CLOVER-3's undo, given the linked website product so its word goes back too
            row = db.execute("SELECT result FROM changes WHERE code=? AND status='applied' AND sender=? AND chat=?", (code, sender, chat)).fetchone()
            if not row:
                raise d.DraftRefused("That code is not a till change I made, so there is nothing to undo.")
            sess = self._gate(db, code)
            e = json.loads(row[0])
        preview_session = sess["id"] if sess else None
        current = None if e["kind"] == "delete_item" else parse_item(self._preview_client(preview_session, undo=code).get_item(e["result_item_id"]))
        try:
            draft = d.build_undo(e, current, self.config, site_product=site(e["result_item_id"]))
        except d.DraftRefused as exc:
            if e["kind"] == "set_stock" and e["before"].get("stock") is None:
                with self.journal.reading() as db:
                    made = db.execute(
                        "SELECT code FROM changes WHERE status='applied' AND sender=? AND chat=? AND json_extract(result,'$.kind')='create_item'"
                        " AND json_extract(result,'$.result_item_id')=?", (sender, chat, e["result_item_id"])).fetchone()
                if made:
                    raise d.DraftRefused(f"{exc} To take this new item off the register, say undo {made[0]}.") from None
            if e["kind"] != "create_item":
                raise
            draft = self._take_off(e, current)
        return self.offer(draft, sender=sender, chat=chat, preview_session=preview_session)

    def _take_off(self, entry, current):
        """The one-step reverse of a new item whose count (or name) changed after it was created: hide exactly the item this create
        journalled (its result_item_id AND its SKU, read live just now), never an item found by name. It is an undo (undo_of), so the
        daily cap never blocks it, and it still needs its own fresh coded yes; the yes re-reads the item and refuses if it moved again.
        The count stays and nothing is deleted. Anything that is not that exact, still-showing item is refused unchanged."""
        if current is None or current.id != entry.get("result_item_id") or not current.sku or current.sku != entry["after"].get("sku"):
            raise d.DraftRefused("I can't find the item that change added in the till any more, so I changed nothing. Check the till.")
        if entry["after"].get("hidden") is True:
            if current.hidden:
                raise d.DraftRefused(f"{voice.quote(current.name)} was added hidden, so it is not on the register and there is nothing to take off. "
                                     "Nothing is deleted and its count stays.")
            raise d.DraftRefused(f"{voice.quote(current.name)} was changed again after that, so I will not undo over the newer value.")
        if current.hidden:
            raise d.DraftRefused(f"{voice.quote(current.name)} is already hidden on the till. Nothing to change.")
        hide = d.build_set_hidden(current, True, self.config, undo_of=entry["change_id"])
        return replace(hide, lines=(f"Undo: take {d._label(current)} off the register?", *hide.lines[1:2],
                                    "  Its count stays as it is; nothing is deleted. Only this item, by its SKU."))


NEVER_READ = "I haven't been able to read the till yet, so I don't have a count to give you. Ask me again in a little while."
DOWN_NO_DATA = "I can't reach the till right now, so I don't have a count to give you."

OTHER = re.compile(r"\b(?:hikes?|hiking|walks?|trails?|sign(?:ed|ing)?[ -]?ups?|rsvps?|people|guests?|spots?|seats?|messages?|texts?|drafts?|"
                   r"changes?|photos?|pictures?|website|web site|site|pages?|makers?|notes?|codes?|days?|times?|hours?|minutes?)\b")
STOCKISH = re.compile(r"\b(?:do we have|have we got|we got|left|in stock|on hand|in the till|on the till|sold out)\b")
LOW = re.compile(r"(?:(?:what(?:'s| is| are) )?(?:the )?|(?:show|tell|give) (?:me )?(?:the )?|any |anything )?"
                 r"(?:low stock|low-stock|stock (?:is )?low|running low|low on stock)(?: items| list| report| in the till)?"
                 r"|what(?:'s| is) (?:low|running low|sold out)(?: in the till)?"
                 r"|what are we (?:low on|running low on|out of|sold out of)"
                 r"|are we (?:low|running low|out) (?:on|of) anything"
                 r"|(?:is )?anything (?:low|running low|sold out)")
HOW_MANY = re.compile(r"how (?:many|much) (?P<q>.+?)(?: (?:do we have(?: left)?|have we got(?: left)?|are there|are left|is left|left|in stock|"
                      r"on hand|in the till|on the till|we got|have we))?")
COUNT_OF = re.compile(r"(?:what(?:'s| is) (?:the )?)?(?:count|stock count|stock level|stock) (?:of|for|on) (?P<q>.+?)")
IN_STOCK = re.compile(r"(?:is|are) (?:there )?(?:any )?(?P<q>.+?) (?P<pred>in stock|sold out|left)(?: in the till| on the till)?"
                      r"|(?:do we have|have we got|we got) (?:any )?(?P<q2>.+?) (?:in stock|left)(?: in the till| on the till)?")
STOCK_LOOKUPS = ((HOW_MANY, "how_many"), (COUNT_OF, "how_many"), (IN_STOCK, "in_stock"))
PRICE_WRITE = re.compile(r"\b(?:change|set|update|raise|lower|increase|decrease|drop|cut|bump|adjust|edit|fix|mark (?:up|down))\b(?: \S+){0,4}? prices?\b"
                         r"|\bprices? (?:of|for|on) .+? (?:to|=) ?\$?\d|\bnew prices?\b")
TILL_WRITE = re.compile(r"\b(?:add|put|create|change|update|set|edit|rename|remove|delete|hide|unhide|take|mark|enter|ring up)\b.*"
                        r"\b(?:the till|clover|cash register|pos|point of sale)\b")
STOCK_WRITE = re.compile(r"^(?:we )?received \d|^sell .+ (?:by the (?:pound|lb)|each) (?:at|for) \$?\d|^new (?:hidden )?(?:till )?item ?:|\bgive .+ an? sku\b"
                         r"|\b(?:set|change|update|fix|adjust) (?:the )?(?:count|stock count|stock level|quantity|inventory)\b"
                         r"|\b(?:count|quantity|inventory) (?:of|for) .+ to \d")
SITE_WORDS = re.compile(r"\b(?:description|headline|website|web site|site|page|photo|picture|hikes?|makers?|notice|banner|specials?|post)\b")
VAGUE = frozenset({"is", "are", "was", "were", "it", "its", "that", "this", "they", "them", "does", "do", "did", "you", "we", "can", "will",
                   "would", "should", "much", "many", "more", "time", "long", "far", "cost", "costs", "price", "money"})


def _one_named(query, items):
    """AGE-2237 RETURN 1: the one till item a take-off or delete names, hidden or not (a hidden item can still be for sale):
    an exact SKU first, else the one item with exactly that name. Two with that name: NotExact listing their SKUs (never a
    pick); none: resolve_exact's own refusal with its suggestions."""
    q = norm_name(query)
    by_sku = [i for i in items if i.sku and i.sku.casefold() == q]
    named = by_sku if len(by_sku) == 1 else [i for i in items if norm_name(i.name) == q]
    if len(named) == 1:
        return named[0]
    if named:
        raise NotExact(ambiguous_reply(named), named[:5])
    return resolve_exact(query, items)


def _clean(text):
    t = (text or "").replace("\u2019", "'").replace("\u2018", "'").strip().lower()
    t = re.sub(r"\s+", " ", t)
    return re.sub(r"[\s?.!]+$", "", t)


def _first_write(text):
    if text.startswith(("new till item:", "new hidden till item:", "new counted till item:")):
        return "new"
    if any(pattern.fullmatch(text) for _, pattern in TILL_REMOVALS):
        return "removal"
    if text.endswith(" on the till") and text.startswith((
        "hide ", "show ", "rename ", "change the name of ", "put ", "label ", "take the label ",
        "remove the label ", "add the choices ", "take the choices ", "remove the choices ", "charge ",
    )):
        return "named"


def _scoped_read(text):
    """A stock read with an explicit till suffix; return the words before that suffix."""
    for suffix in (" in the till", " on the till"):
        if text.endswith(suffix):
            stem = text.removesuffix(suffix)
            if LOW.fullmatch(stem) or any(pattern.fullmatch(stem) for pattern, _ in STOCK_LOOKUPS):
                return stem


def first_words(text):
    """Only till syntax; the desk still checks sender and chat before claiming a code."""
    clean = _clean(text)
    return bool(_first_write(clean) or _scoped_read(clean) or CODED.fullmatch(clean) or NEXT.fullmatch(clean) or COUNTS.fullmatch(text or ""))


def _query(q):
    q = re.sub(r"^(?:the|any|some|our|of|of the) ", "", q.strip())
    return q.strip()


class TillDesk:
    """Reads the cache under `state` and, through `live`, one item of the till; holds no token (HASS-CLOVER-4 writes go through `engine` only)."""
    HELP, SITE_NOT_YET, SITE_MOVED = HELP, SITE_NOT_YET, SITE_MOVED

    def __init__(self, state, settings, read=cache.read, engine=None, live=None):
        self._live = live   # item id -> that one item as Clover has it now (hass/host.py); None: the saved copy only
        self.state, self.config, self._read, self.engine = state, from_settings(settings), read, engine   # engine: a BundleEngine, or None (read-only)
        self.identity = cache.identity_of(self.config)   # only this till's cache is read (RETURN t_54d7c993)

    def __repr__(self):
        return "TillDesk(read-only)"

    def first(self, text, sender, chat):
        """Explicit till words or a till change code belonging to this sender and chat."""
        t = _clean(text)
        if _scoped_read(t):
            return self.parse(text)
        if self.engine is None:
            return None
        write = _first_write(t)
        if write == "named":
            return self._till_write(text)
        if write == "new":
            return self.parse(text)
        if write == "removal":
            parsed = self.parse(text)
            if parsed and parsed[:2] in (("till", "take_off"), ("till", "delete")):
                return parsed
        if m := COUNTS.fullmatch(text or ""):
            return ("till", "counts", m[1].strip(), None)
        if NEXT.fullmatch(t):
            return ("till", "next", None, None)
        if m := CODED.fullmatch(t):
            with self.engine.journal.locked() as db:
                return (m[1], m[2]) if db.execute("SELECT 1 FROM changes WHERE code=? AND sender=? AND chat=?", (m[2], sender, chat)).fetchone() else None

    def saved(self, code, sender, chat):
        """(change id, the change it takes back or None, what, can it be put back?) of this owner's till change, or None when the till did not take it."""
        if (made := batch.result(self.engine, code)) is not None:
            done = [r for r, o in zip(made["rows"], made["outcome"]) if o["status"] == "done"]
            what = voice.quote(done[0]["name"]) if len(done) == 1 else made["label"]
            entry, can = made if done else None, bool(done) and f"undo {code}" in batch.report(made, code)
        with self.engine.journal.locked() as db:
            row = db.execute("SELECT result, status FROM changes WHERE code=? AND sender=? AND chat=?", (code, sender, chat)).fetchone()
        if made is None:
            entry = json.loads(row["result"]) if row and row["status"] == "applied" else None
            what, can = (voice.quote(entry["label"]), d.undoable(entry)) if entry else ("", False)
        return (entry["change_id"], entry["undo_of"], what, can) if row and entry else None

    def parse(self, text):
        """("low",), ("how_many", query), ("in_stock", query), ("sold_out", query), ("write",) or None (not a till message).

        "is <x> sold out" is ("sold_out", query), never ("in_stock", query): its yes/no is the opposite of "is <x> in stock"."""
        t = _clean(text)
        if not t or len(t) > 200 or len((text or "").strip().splitlines()) > 1:   # any line boundary (CR, VT, FF, NEL, U+2028...), not just LF
            return None
        if t.startswith("new counted till item:"):
            return ("till", "new_counted", text.strip().split(":", 1)[1].strip(), None) if self.engine is not None else ("write",)
        if self.engine is not None and (m := LINKS.fullmatch(t)) and (not m["sku"] or any(i.sku and i.sku.casefold() == m["sku"] for i in getattr(self._snapshot()[0], "items", ()))):
            # HASS-LINK: owners only (checked again in answer). `link X to Y` is claimed only when Y is exactly a till SKU: other talk of linking goes on as before
            return ("link", {"all": "all", "sku": "one", "u": "unlink", "c": m["w"]}[m.lastgroup], m["all"] or m["x"] or m["u"] or m["c"], m["sku"])
        read_words = _scoped_read(t) or t
        if LOW.fullmatch(read_words):
            return ("low",)
        for pattern, kind in STOCK_LOOKUPS:
            m = pattern.fullmatch(read_words)
            if m:
                q = _query(m.group("q") or "") if "q2" not in m.re.groupindex else _query(m.group("q") or m.group("q2") or "")
                if "pred" in m.re.groupindex and m.group("pred") == "sold out":
                    kind = "sold_out"
                return self._claim(t, kind, q)
        if self.engine is not None and (till := self._till_write(text)):
            return till
        if not SITE_WORDS.search(t) and (PRICE_WRITE.search(t) or TILL_WRITE.search(t) or STOCK_WRITE.search(t)):
            return ("write",)
        return None

    def _till_write(self, text):
        """("till", kind, query, value) for a fixed sentence; `X is sold out` and `X costs us 6.20` only when X is exactly a till item (else the site's words)."""
        o = re.sub(r"\s+", " ", (text or "").replace("\u2019", "'").strip()).rstrip(".!")
        for kind, pattern in TILL_WRITES + TILL_REMOVALS:
            if m := pattern.fullmatch(o):
                q = _query(m["q"].lower()) if kind != "new" else m["q"].strip()
                if kind in ("sold_out", "cost") and not ((snap := self._snapshot()[0]) is not None and reads.exact(q, snap)):
                    return None
                if kind == "unit":
                    return ("till", kind, q, (m["n"] or "") + (" each" if m["v"].lower() == "each" else " per lb"))
                return ("till", kind, q, m["v"].lower() if kind == "hide" else (m["v"] or "").lower() or None if kind == "new" else m.groupdict().get("n"))

    def _claim(self, text, kind, query):
        if not query:
            return None
        snapshot, _ = self._snapshot()
        if snapshot is not None and reads.exact(query, snapshot):
            return (kind, query)          # an exact till item name wins, even "Trail mix"
        if OTHER.search(text) or all(w in VAGUE for w in query.split()):
            return None
        if STOCKISH.search(text):
            return (kind, query)
        if set(query.split()) & VAGUE or any(len(w) < 3 for w in query.split()):
            return None                   # "how much is it": a 'did you mean' on short or vague words is not a till question
        return (kind, query) if snapshot is not None and reads.names_something(query, snapshot) else None

    def _snapshot(self):
        """(snapshot or None, reachable) for the configured till only. A cache of another environment or merchant, or one with no
        identity, is refused by cache.read as (None, True), so the answer is NEVER_READ ("I haven't been able to read the till yet")."""
        try:
            return self._read(self.state, self.identity)
        except Exception:  # noqa: BLE001 - an unreadable cache is "can't reach the till", never a crash of the conversation
            return None, False

    def one_now(self, item, snapshot, reachable, now):
        """(snapshot, reachable) for a question about this ONE item. When the saved copy is over 5 minutes old, the snapshot is that item
        alone as the till has it now (name and SKU too), so nothing else can be quoted as fresh. Till not answering: the saved copy as unreachable, so the reply says so and dates the count."""
        if self._live is None or reachable and abs(reads.age(snapshot, now)) <= reads.RECHECK:
            return snapshot, reachable
        try:
            got = parse_item(self._live(item.id))
            if got.id != item.id:
                raise ValueError("another item")
        except CloverNotFound:   # deleted in Clover since the last sync: never quote its old count
            return replace(snapshot, items=tuple(i for i in snapshot.items if i.id != item.id)), reachable
        except Exception:  # noqa: BLE001 - no answer, key or readable item: the saved copy answers, labelled
            return snapshot, False
        return reads.Snapshot((got,), now), True

    def report(self, now, worktree):
        """G-only caller; freshly computed headline, never a file's arbitrary text."""
        from hass.clover import reports
        snapshot, reachable = self._snapshot()
        if snapshot is None:
            return NEVER_READ if reachable else DOWN_NO_DATA
        state, label = reads.freshness(snapshot, now, reachable)
        if state == "too-old":
            return label
        try:
            content, links = reports.read_inputs(self.state, worktree)
            return reports.headline(snapshot, content, links, now, self.config.low_stock_threshold, reachable)
        except Exception:  # no names, prices, paths or input exceptions in the reply
            return "I couldn't compare the till with the website. Nothing changed."

    def answer(self, intent, now, *, sender=None, chat=None, worktree=None):
        """The reply text for a parsed intent at `now` (timezone-aware). Till names and SKUs are quoted (shown as the till has them).
        For counts `now` is when the owner sent them, as ISO text, or None when that is not known."""
        if intent[0] == "write":
            return WRITE_REPLY if self.engine is None else HOW
        if intent[0] == "link":
            return voice.till(self._link(intent[1:], sender, chat, worktree))
        if intent[0] in ("till", "no", "undo", "yes"):
            return voice.till(self._change(intent, sender, chat, worktree, now))
        snapshot, reachable = self._snapshot()
        if snapshot is None:
            return NEVER_READ if reachable else DOWN_NO_DATA
        if intent[0] == "low":
            return reads.low_stock(snapshot, now, self.config.low_stock_threshold, reachable, show=voice.quote)
        query, note = intent[1], ""
        if item := reads.one(query, snapshot):
            snapshot, reachable = self.one_now(item, snapshot, reachable, now)
            if note := reads.changed(query, item, snapshot, voice.quote):
                query = snapshot.items[0].name
        if intent[0] == "how_many":
            return note + reads.how_many(query, snapshot, now, reachable, show=voice.quote)
        return note + reads.in_stock(query, snapshot, now, reachable, show=voice.quote, sold_out=intent[0] == "sold_out")

    def _link(self, intent, sender, chat, worktree):
        """`link all <code>`, `link X to <SKU>`, `unlink X`, `stock yes|no <code>`: Mike only. Links never set a website word."""
        kind, a, b = intent
        if (sender, chat) not in self.engine.owners or ";+;" in chat:
            return NOT_OWNER
        if kind in ("yes", "no"):
            return self._stock(kind == "yes", a)
        try:
            with linkmod.locked(self.state):   # from the read to the write: another link writer waits
                return self._link_now(kind, a, b, worktree)
        except (OSError, ValueError, cache.CacheUnsafe):
            return "I couldn't read or save the links, so please check them before trying again."

    def _link_now(self, kind, a, b, worktree):
        try:
            snapshot, _ = self._snapshot()
            content, links = reports.read_inputs(self.state, worktree())
        except Exception:  # noqa: BLE001 - no worktree, or the website or the links cannot be read: nothing is linked
            return "I couldn't read the website items or the links, so nothing was changed."
        if snapshot is None:
            return NEVER_READ
        if kind == "all":
            status, n = linkmod.apply(self.state, a, snapshot, content, links)
            return f"Linked {n} website items to till items. No website word was changed." if status == "ok" else LINK_NO[status]
        pids = [p["id"] for p in content["products"] if p.get("status") == "active" and a in (p["id"].casefold(), norm_name(p["name"]))]
        if len(pids) != 1:
            return f"I couldn't find exactly one website item called {voice.quote(a)}, so nothing was changed."
        if kind == "unlink":
            if pids[0] not in links:
                return f"{voice.quote(a)} is not linked, so nothing was changed."
            linkmod.write(linkmod.table(self.state), {p: v for p, v in links.items() if p != pids[0]})
            return f"Unlinked {voice.quote(a)}. No website word was changed."
        items = [i for i in snapshot.items if i.sku and i.sku.casefold() == b.casefold()]
        if len(items) != 1 or pids[0] in links or items[0].id in linkmod.reserved(snapshot.items, links):
            return "That needs one website item and one till SKU, both not linked yet, so nothing was changed. Say unlink first to move a link."
        linkmod.write(linkmod.table(self.state), {**links, pids[0]: {"cloverId": items[0].id, "sku": items[0].sku}})
        return f"Linked {voice.quote(a)} to SKU {voice.quote(items[0].sku)}. No website word was changed."

    def _stock(self, yes, code):
        """The website stock words waiting for his yes (STOCK-SITE): one approve or decline call, only for a code that is open now."""
        from hass import stock_site   # lazy: it pulls in the editor and the live policy
        try:
            waiting = stock_site.StockSite(self.state, None, None).load()["sets"].get(code)
        except Exception:  # noqa: BLE001 - an unreadable stock file is never guessed at
            return "I couldn't read the website stock list, so nothing was changed."
        if not waiting or waiting["state"] != "open" or (yes and waiting["approved_by"]):
            return STOCK_NO
        if not (stock_site.approve if yes else stock_site.decline)(self.state, code, "owner"):
            return "I couldn't record that just now, so nothing was changed. Please try again in a minute."
        return "Okay, those website stock words will go up with the next till reads." if yes else "Okay, I've dropped those website stock words. Nothing was changed on the website."

    def _change(self, intent, sender, chat, worktree, now=None):
        if intent[0] == "yes":   # only while paused; the real yes is `approve`
            return f"Changes are paused, so I haven't changed the till. Say resume changes, then reply yes {intent[1]}."
        if intent[0] == "no":
            self.drop(intent[1], sender, chat)
            return "Okay, I've cancelled that. Nothing changed on the till."
        try:
            if self.engine is None:
                return WRITE_REPLY
            if intent[0] == "undo":
                return self.engine.undo(intent[1], sender=sender, chat=chat, site=lambda iid: self._site(iid, worktree))[1]
            if intent[1] == "counts":
                return batch.counts(self.engine, intent[2], now, sender=sender, chat=chat)[1]
            if intent[1] == "next":
                return batch.next_prepared(self.engine, self._prepared(), sender=sender, chat=chat)[1]
            if one := {"rename": batch.rename, "category_name": batch.rename_category, "label": batch.label, "unlabel": batch.unlabel, "choices": batch.choices, "unchoices": batch.unchoices, "tax": batch.tax, "category": batch.categorize}.get(intent[1]):
                return one(self.engine, *intent[2:], sender=sender, chat=chat)[1]
            preview_session = self.engine._preview_start(sender, chat)
            client = self.engine._preview_client(preview_session)
            return self.engine.offer(self._draft(client, intent[1], intent[2], intent[3], worktree),
                                     sender=sender, chat=chat, preview_session=preview_session)[1]
        except (MapError, SessionEnded) as exc:   # these errors are plain sentences for the owner
            return str(exc)
        except Exception:  # noqa: BLE001 - the till could not be read or the token is not usable: nothing is drafted
            return TILL_DOWN

    def _prepared(self):
        """The prepared changes, or none when there is no private, whole file."""
        try:
            return json.loads(reports._read_regular(f"{self.state}/{batch.PREPARED}"))["lists"]
        except (OSError, ValueError, KeyError, TypeError, cache.CacheUnsafe):
            return []

    def _draft(self, client, kind, query, value, worktree):
        """The drafts.py draft for one fixed sentence, from the till as it is now (a live read, never the cache)."""
        cfg = self.config
        if kind == "new_counted":
            fields = re.fullmatch(r"([^,]+),\s*\$?([0-9]+\.[0-9]{2}),\s*stock ([0-9]+)", query, re.I)
            if not fields:
                raise MapError("Use: new counted till item: item name, 12.50, stock 7.")
            items = parse_items(client.list_items())[0]
            draft = d.build_create_counted(fields[1].strip(), fields[2], None, fields[3], items, cfg)
            return replace(draft, lines=(*draft.lines, "Nothing goes on the website.",
                                         "Undo hides this item on the register; its count stays."))
        items = parse_items(client.list_items())[0]
        if kind == "new":
            parts = [p.strip() for p in query.split(",")]
            category = parts.pop().lower() if len(parts) > 2 and parts[-1].lower() in CATEGORIES else None
            if len(parts) < 2: raise MapError("Send a new item like this: new item: Sunshine olive oil, 12.50, pantry")  # noqa: E701
            cents, cats = cents_from_text(parts.pop(), cfg.max_price_cents), [(c.get("id"), c.get("name")) for c in client.list_categories()]
            return d.build_create_item(", ".join(parts), cents, category, items, cfg, categories=cats, hidden=value == "hidden")
        if kind in ("delete", "take_off"):   # AGE-2237: a hidden item may still be for sale, so any visibility counts here
            item = _one_named(query, items)
            if not item.removal_flags_known:  # a list may omit a setting. Only a read of the same item can fill it in.
                fresh = parse_item(client.get_item(item.id))
                if (fresh.id, fresh.name, fresh.sku) != (item.id, item.name, item.sku):
                    raise NotExact("The till changed. Please ask again so I can check the right item.")
                item = fresh
            if kind == "take_off":
                return d.build_take_off(item, cfg)
            return d.build_delete_item(item, self._created_hidden(item), cfg)
        if kind == "price" and cfg.single_key_testitem and norm_name(query) == "testitem":
            # AGE-2389: the shared key's own TESTITEM is hidden, so a by-name write would not find it; it is named by the
            # journal (the applied create's item id), never by the till's name list. Admission still checks the change.
            return d.build_set_price(self._shared_testitem(items), cents_from_text(value, cfg.max_price_cents), cfg)
        hidden = [i for i in items if i.hidden and norm_name(i.name) == norm_name(query)]
        item = hidden[0] if value == "show" and len(hidden) == 1 else resolve_exact(query, items)
        if kind == "cost":
            got = parse_item(client.get_item(item.id))   # the undo needs the cost it has now, from the item itself
            if (got.id, got.name) != (item.id, item.name):
                raise NotExact("The till changed. Please ask again so I can check the right item.")
            return d.build_set_cost(got, cents_from_text(value, cfg.max_price_cents), cfg)
        if kind == "unit":
            amount, _, how = value.partition(" ")
            if not amount:
                raise MapError(f"What price? Say it like this: sell {voice.quote(item.name)} {'by the pound' if how == 'per lb' else 'each'} at 3.99.")
            got = parse_item(client.get_item(item.id))   # the undo needs what it is now, from the item itself
            if (got.id, got.name) != (item.id, item.name):
                raise NotExact("The till changed. Please ask again so I can check the right item.")
            return d.build_set_unit(got, cents_from_text(amount, cfg.max_price_cents), "lb" if how == "per lb" else None, cfg)
        if kind in ("price", "hide"):
            return d.build_set_price(item, cents_from_text(value, cfg.max_price_cents), cfg) if kind == "price" else d.build_set_hidden(item, value == "hide", cfg)
        site = self._site(item.id, worktree)
        return (d.build_received(item, Decimal(value), cfg, site_product=site) if kind == "received" else
                d.build_set_stock(item, Decimal(value) if kind == "set" else 0, cfg, site_product=site))

    def _shared_testitem(self, items):
        """AGE-2389: the till item the shared key's one applied TESTITEM create added (its journalled item id), or NotExact."""
        with self.engine.journal.locked() as db:
            made = db.execute("SELECT result FROM changes WHERE status='applied' AND json_extract(result,'$.kind')='create_item'"
                              " AND json_extract(result,'$.label')='TESTITEM'").fetchall()
        ids = {json.loads(row[0]).get("result_item_id") for row in made}
        found = [i for i in items if i.id in ids]
        if len(made) != 1 or len(found) != 1:
            raise NotExact("I can't find the TESTITEM I added in the till, so nothing was prepared.")
        return found[0]

    def _created_hidden(self, item):
        """AGE-2237: the applied journal result of the create that added `item` hidden (same item id), or None when there is
        none or when an applied change of this till ever showed it again (then it could have been sold)."""
        with self.engine.journal.locked() as db:
            made = db.execute("SELECT result FROM changes WHERE status='applied' AND json_extract(result,'$.kind')='create_item'"
                              " AND json_extract(result,'$.result_item_id')=?", (item.id,)).fetchone()
            shown = db.execute("SELECT 1 FROM changes WHERE status IN ('applied','uncertain','intent')"
                               " AND (json_extract(draft,'$.item_id')=? OR json_extract(result,'$.result_item_id')=?)"
                               " AND json_extract(draft,'$.after.hidden')=0", (item.id, item.id)).fetchone()
        return None if made is None or shown else json.loads(made[0])

    def _site(self, item_id, worktree):
        """The website product explicitly linked to this till item (the private links table), or None."""
        try:
            content, links = reports.read_inputs(self.state, worktree()) if worktree else ({"products": []}, {})
            pid = next((p for p, link in links.items() if isinstance(link, dict) and link.get("cloverId") == item_id), None)
            record = next((r for r in content["products"] if r.get("id") == pid), None) if pid else None
            return parse_site_product(record) if record else None
        except Exception as exc:  # noqa: BLE001 - unreadable: no draft rather than a till change without its website word
            raise MapError(SITE_UNKNOWN) from exc

    def drop(self, code, sender, chat):
        with self.engine.journal.locked() as db: db.execute("UPDATE changes SET status='dropped' WHERE code=? AND sender=? AND chat=? AND status='draft'", (code, sender, chat))  # noqa: E701

    def bundle(self, code, sender, chat):
        """(website ops, the website word they were drafted against) of this sender's waiting till draft, or ((), None)."""
        with self.engine.journal.locked() as db:
            row = db.execute("SELECT draft FROM changes WHERE code=? AND sender=? AND chat=? AND status='draft'", (code, sender, chat)).fetchone()
        draft = json.loads(row[0]) if row else {}
        return tuple(draft.get("site_ops") or ()), (draft.get("before") or {}).get("site")

    def site_moved(self, base, worktree, draft=None):
        """True unless the website product still shows exactly the word the draft (or undo) was made against: a newer change wins.
        FIX-2: with a prepared site ``draft``, the product as that draft found it (its own base), so nothing can land in between."""
        try:
            record = next((r["before"] for r in draft["records"] if (r["collection"], r["key"]) == ("products", base["id"])), None) if draft \
                else next((r for r in reports.read_inputs(self.state, worktree())[0]["products"] if r.get("id") == base["id"]), None)
            product = parse_site_product(record)
            return product.status != "active" or product.availability != base["available"]
        except Exception:  # noqa: BLE001 - no base, or the website cannot be read: never write over what we cannot see
            return True

    def approve(self, code, *, sender, chat):
        """`yes <code>`: (reply, website ops to publish now under that yes). The engine re-checks owner, chat, code, expiry, cap, item."""
        try:
            status = self.engine.handle("yes " + code, sender=sender, chat=chat, group=";+;" in chat)
        except MapError as exc:
            return voice.till(str(exc)), ()
        except Exception:  # noqa: BLE001 - no token, no till: nothing was sent
            return TILL_DOWN, ()
        if (made := batch.result(self.engine, code)) is not None:   # a list says row by row what happened
            return voice.till(batch.report(made, code)), ()
        if status == "dry-run":   # the rehearsal journal row (draft + recorded calls) is the receipt; no website word, nothing to undo
            with self.engine.journal.locked() as db: row = db.execute("SELECT draft, result FROM changes WHERE code=?", (code,)).fetchone()  # noqa: E701
            n = len(json.loads(row["result"]))
            return voice.till(PRACTICE.format(n=n, s="" if n == 1 else "s", label=voice.quote(json.loads(row["draft"])["label"]))), ()
        if status != "applied":
            return NOT_DONE[status], ()
        with self.engine.journal.locked() as db: e = json.loads(db.execute("SELECT result FROM changes WHERE code=?", (code,)).fetchone()[0])  # noqa: E701
        now = {"set_price": lambda a: f"now costs {format_money(a['price'])}", "set_stock": lambda a: f"now shows {a['stock']}",
               "set_cost": lambda a: f"now costs you {format_money(a['cost'])}" if a["cost"] else "has no cost filled in",
               "set_unit": lambda a: f"is now sold {'' if a['price'] is None else 'at '}{d.sold_as(a)}",
               "create_item": lambda a: f"is in it, SKU {voice.quote(a['sku'])}", "set_hidden": lambda a: "is hidden" if a["hidden"] else "is showing",
               "take_off": lambda a: "is off the till: hidden and not for sale" if True in (a.get("hidden"), a.get("available") is False, a.get("autoManage") is False) else "is back as it was",
               "delete_item": lambda a: "is gone: the till answers that it has no such item"}[e["kind"]](e["after"])
        if e["kind"] == "delete_item":   # AGE-2237: nothing to undo; the journal keeps what it was
            return voice.till(f"Done, and I read the till back: {voice.quote(e['label'])} {now}. I kept a copy of what it was in my notes."), ()
        return voice.till(f"Done, and I read the till back: {voice.quote(e['label'])} {now}. To put it back, say undo {code}."), tuple(e["site_ops"])
