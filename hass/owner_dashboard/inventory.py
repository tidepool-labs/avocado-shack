"""Current till inventory for the owner dashboard (AGE-596, Spec Kit task T008; data model InventoryItem.key,
InventoryItem.catalog and InventoryItem.onHand; contract owner-view "Inventory and stock movement"; V02).

`load()` reads the private till cache of the configured till, read only (hass.clover.cache: sqlite mode=ro), and never
syncs, refreshes, repairs or writes it. The view is ONE coherent pull: the items and the pull's own record (when it was
taken, how many rows it stored) must agree, or the read is retried once and then refused. A cache written for another
till is refused outright: its rows are never shown, not even as names.

Inventory is a current snapshot, not a period: the date selector never changes it. Counts follow the till reader's own
age rules (coverage.inventory_freshness): current to 75 min, labelled older after that, the failure named when the last
attempt failed, and NOT QUOTED when too old (over 24 h) or of unknown age. Then the catalog still lists (its till is
verified) but every count, status and alert is withheld: every item is "not-quoted", even one whose count was missing
(an old missing count is not presented as a current one), and the no-count group is empty.

Each item is listed exactly once by its stable till id; a name or SKU is never a join key. A missing count is "no count",
never zero; an unreadable (non-finite) count is "unreadable", never zero. Counts at or below 0 are out, above 0 through
LOW are low. Hidden and unavailable items stay in the full list but never raise an alert. Unknown catalog fields are None
and shown as unknown. Rows the sync could not read are not in the cache, and the cache records no count of them, so the
coverage note says so instead of claiming the list is the whole till.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from hass.clover import cache
from hass.clover.mapper import norm_name

from . import coverage
from .periods import utc

LOW = Decimal(5)          # a positive count up to and including this is low (data model InventoryItem.onHand)
PAGE_SIZE = 50            # plan.md page budget; every row stays reachable through the pages
COUNT_STATES = ("out", "low", "in-stock", "no-count", "unreadable", "not-quoted")
QUOTED = ("fresh", "stale", "unreachable")          # freshness at which counts are shown
REASONS = ("no-cache", "never-read", "wrong-till", "unreadable", "incomplete", "bad-key", "changing")
SKIPPED_NOTE = "Items the till sync could not read are not listed; the till cache does not record how many there were."
SORTS = ("label", "count", "category")
VISIBILITY = ("visible", "hidden", "unavailable")


@dataclass(frozen=True)
class InventoryItem:
    key: str                         # stable till item id, unique in the snapshot
    name: str
    sku: "str | None"
    barcode: "str | None"
    categories: tuple                # names, as the till has them; () when none
    price_cents: "int | None"        # None: no fixed price recorded
    price_type: "str | None"
    unit: "str | None"               # the unit the count is recorded in, None when the till names none
    hidden: bool
    available: bool
    modified: "datetime | None"      # the till's last change to the item, None when unknown
    on_hand: "Decimal | None"        # None unless count_state is out, low or in-stock
    count_state: str                 # one of COUNT_STATES

    @property
    def visibility(self):
        return "hidden" if self.hidden else "unavailable" if not self.available else "visible"

    @property
    def actionable(self):
        """Visible and available: the only items an alert is raised for."""
        return not self.hidden and self.available


@dataclass(frozen=True)
class InventoryView:
    state: str                       # shown | unavailable
    reason: "str | None"             # one of REASONS when unavailable
    freshness: str                   # coverage.FRESHNESS
    as_of: "datetime | None"         # the pull shown (or the last good one), aware UTC; never a failed attempt
    items: tuple                     # every listed item once, label order; () when unavailable
    counts_quoted: bool = False
    note: str = SKIPPED_NOTE


def _unavailable(reason, freshness="unknown", as_of=None):
    return InventoryView("unavailable", reason, freshness, as_of, ())


def _text(value):
    return value if isinstance(value, str) and value else None


def _moment(ms):
    if isinstance(ms, bool) or not isinstance(ms, int) or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def count_state(stock):
    """The status of one recorded count: no-count, unreadable, out (<= 0), low (<= LOW) or in-stock."""
    if stock is None:
        return "no-count"
    if not isinstance(stock, Decimal) or not stock.is_finite():
        return "unreadable"
    return "out" if stock <= 0 else "low" if stock <= LOW else "in-stock"


def _item(raw, quoted):
    state = count_state(raw.stock) if quoted else "not-quoted"   # withheld: even a missing count is not stated
    return InventoryItem(key=raw.id, name=raw.name, sku=_text(raw.sku), barcode=_text(raw.code),
                         categories=tuple(c for c in raw.categories if isinstance(c, str) and c),
                         price_cents=raw.price_cents if isinstance(raw.price_cents, int) else None,
                         price_type=_text(raw.price_type), unit=_text(raw.unit_name), hidden=bool(raw.hidden),
                         available=bool(raw.available), modified=_moment(raw.modified_time),
                         on_hand=raw.stock if state in ("out", "low", "in-stock") else None, count_state=state)


def _same_pull(snapshot, facts):
    """The pull's own record (facts) names the snapshot's pull: same time taken."""
    try:
        return datetime.fromisoformat(facts.get("asOf") or "") == snapshot.fetched_at
    except (TypeError, ValueError):
        return False


def load(state, identity, now):
    """The InventoryView of the configured till (`identity`) at `now`, from the private cache under `state`."""
    now = utc(now)
    for _ in range(2):
        snapshot, reachable = cache.read(state, identity)
        try:
            facts = cache.facts(state, identity)
        except cache.CacheUnsafe:
            return _unavailable("unreadable")
        if snapshot is None:
            if facts is None:
                return _unavailable("no-cache")
            if "refused" in facts:
                return _unavailable("wrong-till")
            if facts.get("asOf") is None:
                return _unavailable("never-read", "unknown" if reachable else "unreachable")
            return _unavailable("unreadable")
        if facts is None or "refused" in facts or not _same_pull(snapshot, facts):
            continue                     # a pull (or another till's) landed between the two reads: read again
        return from_pull(snapshot, reachable, facts, now)
    return _unavailable("changing")


def from_pull(snapshot, reachable, facts, now):
    """Build the view from a single, already checked till pull."""
    if snapshot is None:
        return _unavailable("never-read", "unknown" if reachable else "unreachable")
    as_of = snapshot.fetched_at.astimezone(timezone.utc)
    fresh = coverage.inventory_freshness(as_of, now, reachable)
    if facts.get("itemCount") != len(snapshot.items):
        return _unavailable("incomplete", fresh, as_of)
    keys = [raw.id for raw in snapshot.items]
    if not all(isinstance(k, str) and k for k in keys) or len(set(keys)) != len(keys):
        return _unavailable("bad-key", fresh, as_of)
    quoted = fresh in QUOTED
    items = sort_items(_item(raw, quoted) for raw in snapshot.items)
    return InventoryView("shown", None, fresh, as_of, items, quoted)


def alerts(view):
    """(out, low) actionable items with a quoted count, lowest count first; nothing when counts are not quoted."""
    if not view.counts_quoted:
        return (), ()
    pick = [i for i in view.items if i.actionable and i.count_state in ("out", "low")]
    ordered = sorted(pick, key=lambda i: (i.on_hand, norm_name(i.name), i.key))
    return (tuple(i for i in ordered if i.count_state == "out"), tuple(i for i in ordered if i.count_state == "low"))


def no_count(view):
    """Actionable items whose count is missing or unreadable: listed apart from the alerts, never as zero."""
    return tuple(i for i in view.items if i.actionable and i.count_state in ("no-count", "unreadable"))


def _label_key(i):
    return (norm_name(i.name), i.key)


def sort_items(items, by="label", descending=False):
    """Items in a total order (the stable item id breaks every tie). For a count sort, items without a quoted count come
    last in either direction; for a category sort, items with no category come last."""
    items = list(items)
    if by not in SORTS:
        raise ValueError("unknown sort")
    if by == "label":
        return tuple(sorted(items, key=_label_key, reverse=descending))
    if by == "count":
        counted = [i for i in items if i.on_hand is not None]
        rest = sorted((i for i in items if i.on_hand is None), key=_label_key)
        return tuple(sorted(counted, key=lambda i: (i.on_hand, _label_key(i)), reverse=descending) + rest)
    named = [i for i in items if i.categories]
    rest = sorted((i for i in items if not i.categories), key=_label_key)
    return tuple(sorted(named, key=lambda i: (norm_name(i.categories[0]),) + _label_key(i), reverse=descending) + rest)


def matches(item, text=None, category=None, stock=None, visibility=None):
    """Search by name/SKU/barcode (case and spacing ignored) and filter by category, count status and visibility."""
    if text is not None:
        needle = norm_name(text)
        fields = (item.name, item.sku or "", item.barcode or "")
        if not needle or not any(needle in norm_name(f) for f in fields):
            return False
    if category is not None and norm_name(category) not in {norm_name(c) for c in item.categories}:
        return False
    if stock is not None and item.count_state != stock:
        return False
    return visibility is None or item.visibility == visibility


def select(items, **criteria):
    return tuple(i for i in items if matches(i, **criteria))


@dataclass(frozen=True)
class Page:
    rows: tuple
    number: int                      # 1-based
    pages: int                       # at least 1
    total: int                       # rows across all pages


def page(items, number=1, size=PAGE_SIZE):
    """One page of already filtered and sorted items. A page past the end is refused, not shown empty."""
    items = tuple(items)
    if isinstance(number, bool) or not isinstance(number, int) or isinstance(size, bool) or not isinstance(size, int):
        raise ValueError("page")
    if size < 1:
        raise ValueError("page size")
    pages = max(1, -(-len(items) // size))
    if not 1 <= number <= pages:
        raise ValueError("no such page")
    return Page(items[(number - 1) * size:number * size], number, pages, len(items))
