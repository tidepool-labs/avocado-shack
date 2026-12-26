"""Request handling and pages for the owner dashboard (AGE-596, Spec Kit tasks T005 and T009; contract owner-view
"Access and side effects", "Navigation and state" and "Inventory and stock movement").

`handle()` receives dashboard requests from the console's sign-in handler. The dashboard ships switched off.
Every request runs the same order:
  1. the owner gate (access.authorize) - before anything is read; a denial is one fixed response whatever the reason,
     method or path, so it tells a caller nothing;
  2. method: GET and HEAD only (the dashboard has no change operations); others get a fixed 405;
  3. route: only paths registered in ROUTES; anything else gets a fixed 404;
  4. parameters: only those the route declares, each at most once and valid; otherwise a fixed 400. No refusal echoes
     a request's path, parameter or value;
  5. the view, which receives the Grant and the read-only sources. A view never writes, syncs, refreshes or sends.
Every response, denials and errors included, is marked no-store and private, and carries a restrictive content policy
(no third-party scripts, fonts or frames). A HEAD response never has a body, whatever its status.

Pages (T009): the overview (period selector, the inventory snapshot card with its alerts, and an honest "not available"
for each panel whose source is not qualified) and the inventory list (search, filters, sort and stable paging). The
period selector is carried from page to page; inventory is a current snapshot and never changes with it. Pages are the
templates in templates/ filled with escaped text. The shared styles and pages.css form one inline stylesheet,
allowed by its exact hash in the content policy. The sign-in forms use only the shared styles.

AGE-7674: "What sells" (movement.py: what left the till's own counts in the chosen period, never called a sale) and one page
per item with everything the till says about it. On a phone the item list keeps name, count, status and price; the rest is there.
"""
from base64 import b64encode
from dataclasses import dataclass, field, replace
from hashlib import sha256
from html import escape
from pathlib import Path
from string import Template
from urllib.parse import urlencode

from hass.clover import cache
from hass.clover.mapper import format_money, norm_name

from . import OFF
from . import access, display, inventory, margin_views, movement, periods, sales_views

_HERE = Path(__file__).resolve().parent
BASE_CSS = (_HERE / "static" / "dashboard.css").read_text(encoding="utf-8")
CSS = BASE_CSS + (_HERE / "static" / "pages.css").read_text(encoding="utf-8")
_TEMPLATES = {name: Template((_HERE / "templates" / f"{name}.html").read_text(encoding="utf-8"))
              for name in ("overview", "inventory", "sells", "item", "sales", "margin")}

def _policy(css):
    style = b64encode(sha256(css.encode("utf-8")).digest()).decode("ascii")
    return f"default-src 'none'; style-src 'sha256-{style}'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"


_PRIVATE = (
    ("Cache-Control", "no-store, private, max-age=0"),
    ("Pragma", "no-cache"),
    ("Expires", "0"),
    ("Content-Type", "text/html; charset=utf-8"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Robots-Tag", "noindex, nofollow, noarchive"),
    ("X-Frame-Options", "DENY"),
)
PRIVATE_HEADERS = _PRIVATE + (("Content-Security-Policy", _policy(CSS)),)
FORM_HEADERS = _PRIVATE + (("Content-Security-Policy", _policy(BASE_CSS)),)
METHODS = ("GET", "HEAD")
OUTCOMES = ("shown", "denied", "method", "not-found", "bad-request", "error", "signed-in")   # categorical; the only thing to log


@dataclass(frozen=True)
class Request:
    """An incoming request as the future host hands it over. `query` is the (name, value) pairs in order; `headers` are
    for the configured sign-in only - the dashboard itself never reads them."""
    method: str
    path: str
    query: tuple = ()
    headers: tuple = field(default=(), repr=False)


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes
    outcome: str                      # one of OUTCOMES
    headers: tuple = PRIVATE_HEADERS


def _page(title, body_html, *, css=CSS):
    return (f'<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{escape(title)}</title><style>{css}</style></head>\n'
            f'<body><main>\n{body_html}\n</main></body></html>\n').encode("utf-8")


DENIED = Response(403, _page("Not available", "<p>Not available.</p>"), "denied")
NOT_ALLOWED = Response(405, _page("Not allowed", "<p>This page can only be viewed.</p>"), "method",
                       PRIVATE_HEADERS + (("Allow", ", ".join(METHODS)),))
NOT_FOUND = Response(404, _page("Not found", "<p>No such page.</p>"), "not-found")
BAD_REQUEST = Response(400, _page("Not understood", "<p>That selection is not available.</p>"), "bad-request")
FAILED = Response(500, _page("Not available right now", "<p>Not available right now.</p>"), "error")


@dataclass(frozen=True)
class TillSource:
    """The till snapshot, read only: the private Clover cache (sqlite mode=ro) of the configured till `identity`, as
    one coherent InventoryView. Reading never syncs, repairs or creates the cache."""
    state: object
    identity: object

    def snapshot(self, now):
        return inventory.load(self.state, self.identity, now)

    def moves(self, view, now, *keys):
        """The Movement of `view`'s items over each period of `keys`, from one read of the history; All time starts at the first read the cache still has."""
        return _moves(cache.history(self.state, self.identity), view, now, keys)


class ConsoleTillSource:
    """One request's copy. The dashboard gate calls snapshot before any movement read."""
    def __init__(self, state, identity, *, history):
        self.state, self.identity, self.want_history = state, identity, history
        self.history = None

    def snapshot(self, now):
        pull = cache.read_console(self.state, self.identity, history=self.want_history)
        snapshot, reachable, facts, history = pull if pull is not None else (None, True, None, [])
        self.history = history if self.want_history else None
        return inventory.from_pull(snapshot, reachable, facts, now)

    def moves(self, view, now, *keys):
        if self.history is None:   # better no page than one that says that nothing moved
            raise LookupError("this page did not ask for the history")
        return _moves(self.history, view, now, keys)


def _moves(history, view, now, keys):
    first = min((taken for taken, _ in history), default=None)
    return [movement.observed(view, history, periods.bounds(key, now, first).current) for key in keys]


class _BadParameter(ValueError):
    """A request parameter the route does not take, a repeated one or an invalid value. Never echoes the value."""


def _single(query, allowed):
    """The route's parameters as a dict: names outside `allowed`, or given twice, are refused."""
    values = {}
    for pair in query:
        if not (isinstance(pair, tuple) and len(pair) == 2) or pair[0] not in allowed or pair[0] in values:
            raise _BadParameter("unsupported parameter")
        values[pair[0]] = pair[1]
    return values


_MAX_TEXT = 80


def _period(params):
    try:
        return periods.parse_key(params.get("period"))
    except periods.InvalidPeriod:
        raise _BadParameter("unknown period") from None


def _text(value):
    """A free-text filter: None when absent or blank (an empty form field), else printable text up to _MAX_TEXT."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str) or len(value) > _MAX_TEXT or not value.isprintable():
        raise _BadParameter("text")
    return value


def _choice(value, choices):
    if value is None or value == "":
        return None
    if value not in choices:
        raise _BadParameter("choice")
    return value


def _page_number(value):
    if value is None or value == "":
        return 1
    if not (isinstance(value, str) and value.isascii() and value.isdigit() and value[0] != "0" and len(value) <= 5):
        raise _BadParameter("page")
    return int(value)


def _href(base, params):
    query = urlencode([(k, v) for k, v in params if v is not None])
    return escape(base + ("?" + query if query else ""))


_LABEL = {"today": "Today", "week": "This week", "month": "This month", "ytd": "Year to date", "all": "All time"}
_FRESHNESS = {"fresh": "current", "stale": "not current", "unreachable": "the till could not be reached on the last try",
              "expired": "too old to quote", "unknown": "age unknown"}
_WHY = {"no-cache": "No till snapshot has been read yet.",
        "never-read": "No till snapshot has been read yet.",
        "wrong-till": "The till cache belongs to a different till, so nothing from it is shown.",
        "unreadable": "The till cache could not be read.",
        "incomplete": "The last pull's items do not match its own record, so they are not shown.",
        "bad-key": "The last pull has items without a usable till id, so it is not shown.",
        "changing": "The till cache changed while it was being read. Reload in a moment."}
_STATUS = {"out": "Out", "low": "Low", "in-stock": "In stock", "no-count": "No count", "unreadable": "Count unreadable",
           "not-quoted": "Count withheld"}
_COUNT_GAP = {"no-count": "no count", "unreadable": "unreadable", "not-quoted": "withheld"}
_SHOWN = {"visible": "Shown", "hidden": "Hidden", "unavailable": "Unavailable"}
_SORT = {"label": "Name", "count": "Count", "category": "Category"}
_ORDER = {"asc": "Ascending", "desc": "Descending"}
_PANELS = (("Website", "No verified site feed or page-view figures are connected."),
           ("Hass activity", "No verified activity feed is connected."))
_ALERT_ROWS = 10           # per alert list on the overview; the inventory page lists every row
_PAGES = (("/", "Overview", "./"), ("/inventory", "Inventory", "inventory"), ("/sells", "Stock decreases", "sells"))
_REPORTS = {"sales": "Sales", "margin": "Cost and margin"}
_BELOW_ZERO = ("A count below zero is not the shelf count: each sale takes one off, and the starting count was never typed in. "
               "\"Out\" says nothing about the shelf there.")
_UNIVERSAL_NOTE = "Hidden and unavailable items never raise an alert; they stay in the full list."


def _snapshot(sources, now):
    till = sources.get("till")
    return None if till is None else till.snapshot(now)


def _status(view):
    """The one-line state of the till snapshot: its age when a good pull is known, otherwise why there is none."""
    if view is None:
        return "Till snapshot: not connected."
    if view.as_of is None:
        if view.reason not in ("no-cache", "never-read"):
            return "Till snapshot: not available."
        tail = f" ({_FRESHNESS['unreachable']})" if view.freshness == "unreachable" else ""
        return f"Till snapshot: none read yet{tail}."
    stamp = display.when(view.as_of)
    return f"Till snapshot ({_FRESHNESS[view.freshness]}): last good read {stamp}."


def _detail(view):
    """Paragraphs explaining what is withheld: the unavailable reason, or counts held back as too old."""
    if view is None:
        return ""
    if view.state != "shown":
        return f"<p>{escape(_WHY[view.reason])}</p>" if view.reason not in ("no-cache", "never-read") or view.as_of else ""
    if not view.counts_quoted:
        return ("<p>Counts, statuses and alerts are withheld: the last good read is too old to quote, or its age is "
                "unknown. The items listed are still this till's.</p>")
    return ""


_number = display.number


def _count(item):
    if item.on_hand is None:
        return f'<span class="muted">{_COUNT_GAP[item.count_state]}</span>'
    return _number(item.on_hand) + (f" {escape(item.unit)}" if item.unit else "")


def _price(item):
    if item.price_type == "VARIABLE":
        return "variable"  # A stored amount cannot establish a fixed price.
    if item.price_cents is None or item.price_cents < 0:
        return '<span class="muted">not set</span>'
    if item.price_type == "FIXED":
        return format_money(item.price_cents)
    if item.price_type == "PER_UNIT":
        unit = (item.unit or "").strip()
        label = escape(unit) if unit and unit.isprintable() else '<br><span class="muted">unknown unit</span>'
        return f"{format_money(item.price_cents)} / {label}"
    return '<span class="muted">price type unknown</span>'


_PAGE_CURRENT = ' aria-current="page"'
_PERIOD_CURRENT = ' aria-current="true"'


def _range(key, now):
    span = periods.bounds(key, now)
    if span.current is None:
        return "All time: each measure starts at its earliest proven record; there is no earlier period to compare."
    return (f"{_LABEL[key]} · {display.intervals((span.current,))}. "
            f"Comparisons use the {span.comparison} to the same point.")


def _nav(path, key, now, keep=()):
    """{pages, periods}: the page links and the persistent period selector (`keep`: this page's other parameters,
    carried along when the period changes)."""
    links = [(route, label, _href(href, [("period", key)])) for route, label, href in _PAGES]
    links.extend((name, label, _href("sells", [("period", key), ("view", name)])) for name, label in _REPORTS.items())
    pages = "".join(f'<li><a href="{href}"{_PAGE_CURRENT if route == path else ""}>{label}</a></li>'
                    for route, label, href in links) + '<li><a href="account">How you sign in</a></li>'
    choices = "".join(f'<li><a href="{_href("", [("period", k)] + list(keep))}"{_PERIOD_CURRENT if k == key else ""}>'
                      f"{escape(_LABEL[k])}</a></li>" for k in periods.KEYS)
    return {"pages": f'<nav aria-label="Dashboard pages"><ul>{pages}</ul></nav>',
            "periods": (f'<nav aria-label="Period"><ul>{choices}</ul></nav>\n'
                        f'<p class="period-range">{escape(_range(key, now))}</p>')}


def _alert_list(title, items, key, stock=None):
    """One alert group on the overview: the first _ALERT_ROWS items, and a link to every one of them in the list."""
    if not items:
        return f"<h3>{title}: none</h3>"
    rows = "".join(f'<li>{escape(i.name)}{": " + _count(i) if i.on_hand is not None else ""} '
                   f'<span class="st st-{i.count_state}">{_STATUS[i.count_state]}</span></li>'
                   for i in items[:_ALERT_ROWS])
    more = len(items) - _ALERT_ROWS
    link = ""
    if stock is not None:
        href = _href("inventory", [("period", key), ("stock", stock), ("visibility", "visible")])
        label = "View out-of-stock items" if stock == "out" else "View low stock"
        link = f'<p><a href="{href}">{label}</a></p>'
    tail = f"<p>And {more} more.</p>" if more > 0 and not link else ""
    return f'<h3>{title}: {len(items)}</h3>\n<ul class="alerts">{rows}</ul>\n{link}{tail}'


def _inventory_card(view, key):
    """The overview's inventory snapshot: its age, the out/low alerts and the no-count group, or why it is withheld."""
    parts = [f"<p>{escape(_status(view))}</p>", _detail(view)]
    if view is not None and view.state == "shown":
        if view.counts_quoted:
            out, low = inventory.alerts(view)
            missing = inventory.no_count(view)
            tally = (("Items listed", len(view.items)), ("Out", len(out)), ("Low", len(low)), ("No count", len(missing)))
            parts.append('<ul class="tally">' + "".join(f"<li>{label}<strong>{n}</strong></li>" for label, n in tally)
                         + "</ul>")
            alerts = (_alert_list("Out of stock", out, key, "out"), _alert_list("Low", low, key, "low"),
                      _alert_list("No count", missing, key))
            parts.append('<div class="alert-groups">' + "".join(f"<div>{group}</div>" for group in alerts) + "</div>")
            parts.append(f'<p class="note">{_UNIVERSAL_NOTE}</p>')
            if below := sum(i.on_hand is not None and i.on_hand < 0 for i in view.items):
                parts.append(f'<p class="note">Below zero: {below}. {escape(_BELOW_ZERO)}</p>')
        else:
            parts.append(f'<ul class="tally"><li>Items listed<strong>{len(view.items)}</strong></li></ul>')
        parts.append(f'<p class="note">{escape(view.note)}</p>')
    parts.append(f'<p><a href="{_href("inventory", [("period", key)])}">All items</a></p>')
    return "\n".join(p for p in parts if p)


def _overview(grant, params, sources, now):
    """The overview: period selection, the inventory snapshot card, and every other panel's honest unavailable state
    (never an empty number)."""
    access.require(grant)
    key = _period(params)
    projection = sales_views.read(grant, sources, now)
    panels = sales_views.summary(grant, projection, key, now)
    panels += margin_views.summary(grant, sources, projection, key, now)
    panels += "\n".join(f'<section class="card" aria-label="{escape(name)}"><h2>{escape(name)}</h2><p>{escape(why)}</p></section>'
                       for name, why in _PANELS)
    body = _TEMPLATES["overview"].substitute(_nav("/", key, now), inventory=_inventory_card(_snapshot(sources, now), key),
                                             panels=panels)
    return _page("Shop dashboard", body)


def _options(name, label, choices, selected, any_label):
    options = [f'<option value="">{any_label}</option>'] + [
        f'<option value="{escape(value)}"{" selected" if value == selected else ""}>{escape(text)}</option>'
        for value, text in choices]
    return f'<div><label for="f-{name}">{label}</label><select id="f-{name}" name="{name}">{"".join(options)}</select></div>'


def _filters(key, chosen, categories):
    query = escape(chosen["q"] or "")
    return ('<form method="get" class="filters" role="search" aria-label="Find items">'
            f'<input type="hidden" name="period" value="{key}">'
            f'<div><label for="f-q">Name, SKU or barcode</label><input id="f-q" name="q" type="search" '
            f'maxlength="{_MAX_TEXT}" value="{query}"></div>'
            + _options("category", "Category", [(c, c) for c in categories], chosen["category"], "Any")
            + _options("stock", "Count status", _STATUS.items(), chosen["stock"], "Any")
            + _options("visibility", "On the till", _SHOWN.items(), chosen["visibility"], "Any")
            + _options("sort", "Sort by", _SORT.items(), chosen["sort"], "Name (default)")
            + _options("order", "Order", _ORDER.items(), chosen["order"], "Default (asc.)")
            + '<div><button type="submit">Show items</button></div></form>')


def _item_link(item, key):
    return f'<a href="{_href("item", [("period", key), ("key", item.key)])}">{escape(item.name)}</a>'


def _row(item, key):
    category = escape(", ".join(item.categories)) if item.categories else '<span class="muted">none</span>'
    return (f'<tr><th scope="row">{_item_link(item, key)}</th><td>{escape(item.sku or "")}</td>'
            f'<td>{escape(item.barcode or "")}</td><td>{category}</td><td class="num">{_count(item)}</td>'
            f'<td><span class="st st-{item.count_state}">{_STATUS[item.count_state]}</span></td>'
            f"<td>{_SHOWN[item.visibility]}</td><td class=\"num\">{_price(item)}</td></tr>")


_COLUMNS = ("Item", "SKU", "Barcode", "Category", "Count", "Status", "On the till", "Price")


def _table(page, listed, filtered, keep):
    if page.total == 0:
        return "<p>No items match.</p>" if filtered else "<p>The till lists no items.</p>"
    first = (page.number - 1) * inventory.PAGE_SIZE + 1
    last = first + len(page.rows) - 1
    scope = f" (filtered from {listed})" if filtered else ""
    head = "".join(f'<th scope="col">{c}</th>' for c in _COLUMNS)
    pager = []
    if page.number > 1:
        pager.append(f'<a href="{_href("", keep + [("page", str(page.number - 1))])}" rel="prev">Previous page</a>')
    pager.append(f"<span>Page {page.number} of {page.pages}</span>")
    if page.number < page.pages:
        pager.append(f'<a href="{_href("", keep + [("page", str(page.number + 1))])}" rel="next">Next page</a>')
    return (f'<div class="table-scroll" role="region" aria-labelledby="items-caption" tabindex="0">'
            f'<table class="items"><caption id="items-caption">Items {first} to {last} of {page.total}{scope}</caption>'
            f'<thead><tr>{head}</tr></thead>\n<tbody>\n' + "\n".join(_row(i, dict(keep)["period"]) for i in page.rows) + "\n</tbody></table></div>\n"
            f'<nav class="pager" aria-label="Item pages">{" ".join(pager)}</nav>')


_INVENTORY_PARAMS = frozenset({"period", "q", "category", "stock", "visibility", "sort", "order", "page"})


def _inventory_list(grant, params, sources, now):
    """Every item of the current snapshot: search by name/SKU/barcode, filter by category, count status and till
    visibility, sort, and page through all of them. The period selector is carried along but changes nothing here."""
    access.require(grant)
    key = _period(params)
    chosen = {"q": _text(params.get("q")), "category": _text(params.get("category")),
              "stock": _choice(params.get("stock"), inventory.COUNT_STATES),
              "visibility": _choice(params.get("visibility"), inventory.VISIBILITY),
              "sort": _choice(params.get("sort"), inventory.SORTS), "order": _choice(params.get("order"), _ORDER)}
    number = _page_number(params.get("page"))
    keep = [(name, chosen[name]) for name in ("q", "category", "stock", "visibility", "sort", "order")]
    view = _snapshot(sources, now)
    if view is None or view.state != "shown":
        body = _detail(view) or "<p>No items to show.</p>"
    else:
        found = inventory.select(view.items, text=chosen["q"], category=chosen["category"], stock=chosen["stock"],
                                 visibility=chosen["visibility"])
        ordered = inventory.sort_items(found, chosen["sort"] or "label", chosen["order"] == "desc")
        try:
            page = inventory.page(ordered, number)
        except ValueError:
            raise _BadParameter("no such page") from None
        categories = sorted({c for i in view.items for c in i.categories}, key=lambda c: (norm_name(c), c))
        filtered = any(chosen[name] for name in ("q", "category", "stock", "visibility"))
        body = "\n".join(p for p in (_detail(view), _filters(key, chosen, categories),
                                     _table(page, len(view.items), filtered, [("period", key)] + keep),
                                     f'<p class="note">{escape(view.note)}</p>') if p)
    page_html = _TEMPLATES["inventory"].substitute(_nav("/inventory", key, now, keep), status=escape(_status(view)),
                                                   body=body)
    return _page("Inventory", page_html)


def _counted(cov):
    partial = " (partial)" if cov.gaps else ""
    return f"{display.duration(cov.spans)} of {display.duration(cov.spans + cov.gaps)}{partial}"


def _read_times(cov):
    gaps = f" Gaps from {display.intervals(cov.gaps)}." if cov.gaps else ""
    return f"Counted from {display.intervals(cov.spans)}.{gaps}"


def _breakdown(moves):
    """Only total named, like units over the exact intervals common to the included items."""
    totals = []
    for unit, value, cov in moves.totals:
        if not unit:
            continue
        if value is None:
            totals.append(f"<li>{escape(unit)} has no shared interval.</li>")
        else:
            totals.append(f"<li><strong>{_number(value)} {escape(unit)}</strong> · {_read_times(cov)}</li>")
    detail = "".join(f"<li><strong>{escape(r.name)}</strong> · {r.pairs} {'pair' if r.pairs == 1 else 'pairs'}. {_read_times(r.coverage)}</li>"
                     for r in moves.rows)
    missing = (f"<p>Items in these reads missing from the current till list and omitted here: {moves.unlisted}.</p>"
               if moves.unlisted else "")
    if not detail:
        return missing
    by_unit = ("<h2>Decreases by unit</h2><p>Only intervals shared by the listed items in each named unit count. "
               "Items without a unit have no combined total.</p><ul>" + "".join(totals) + "</ul>") if totals else ""
    minutes = int(movement.MAX_GAP.total_seconds() // 60)
    return (f'{by_unit}<details><summary>Which till reads counted?</summary>'
            f'<p>Both reads must fall inside the period and be at most {minutes} minutes apart. '
            'Restocks do not cancel drops. A missing count or an uncertain unit leaves a gap.</p>'
            f'<ul>{detail}</ul></details>{missing}')


_LEFT_OUT = {"no-count-now": "the till keeps no count", "item-changed": "earlier item details could not be verified",
             "no-comparable-pair": "no two readings close enough together"}


def _names(title, pairs):
    """A closed list of (item name, what is known): every item that is not in the table, so none just disappears."""
    if not pairs:
        return ""
    rows = "".join(f"<li>{escape(name)}: {escape(why)}</li>" for name, why in pairs)
    return f"<details><summary>{escape(title)}: {len(pairs)}</summary><ul>{rows}</ul></details>"


def _sells(grant, params, sources, now):
    """What left the till's counts in the period, most first. The proxy keeps its own label: it includes count edits and is never a sale."""
    access.require(grant)
    key = _period(params)
    if "view" in params:
        name = params["view"]
        if name not in _REPORTS:
            raise _BadParameter("unknown report")
        view = _snapshot(sources, now)
        render = {"sales": sales_views.render, "margin": margin_views.render}[name]
        report = render(grant, sources, view, key, now)
        return _page(_REPORTS[name], _TEMPLATES[name].substitute(
            _nav(name, key, now, [("view", name)]), report=report, status=escape(_status(view))))
    view = _snapshot(sources, now)
    moves = None if view is None or view.state != "shown" else sources["till"].moves(view, now, key)[0]
    if moves is None or moves.state != "shown":
        body = (_detail(view) or "<p>Nothing to show.</p>") if moves is None else f"<p>Not available: {escape(moves.reason)}.</p>"
    else:
        items = {i.key: i for i in view.items}
        gone = sorted((r for r in moves.rows if r.decrease > 0), key=lambda r: (-r.decrease, norm_name(r.name), r.key))
        rows = "\n".join(f'<tr><td class="num">{n}</td><th scope="row">{_item_link(items[r.key], key)}</th>'
                         f'<td class="num">{_number(r.decrease)}{" " + escape(r.unit) if r.unit else ""}</td><td class="num">{_counted(r.coverage)}</td></tr>'
                         for n, r in enumerate(gone, 1))
        head = "".join(f'<th scope="col">{c}</th>' for c in ("#", "Item", "Decrease", "Time counted"))
        table = (f'<div class="table-scroll" role="region" aria-labelledby="drops" tabindex="0">'
                 f'<table class="sells"><caption id="drops">{len(gone)} items with drops</caption><thead><tr>{head}</tr></thead>\n<tbody>\n{rows}\n</tbody></table></div>'
                 if gone else "<p>No count went down in the hours that could be counted. The list below says how many that were.</p>" if moves.rows else
                 "<p>Nothing could be counted in this period, so this page can't say what went out.</p>")
        body = "\n".join(p for p in (table, _names("No drop seen", [(r.name, "counted over " + _counted(r.coverage)) for r in moves.rows if r.decrease == 0]),
                                     _names("Not counted", [(name, _LEFT_OUT[why]) for _, name, why in moves.excluded]),
                                     _breakdown(moves)) if p)
    return _page("Stock decreases", _TEMPLATES["sells"].substitute(_nav("/sells", key, now), status=escape(_status(view)),
                                                                   label=escape(movement.LABEL), body=body))


def _item_page(grant, params, sources, now):
    """Everything the till says about one item, and what left its count today, this week and this month."""
    access.require(grant)
    key, wanted = _period(params), _text(params.get("key"))
    view = _snapshot(sources, now)
    item = None if view is None else next((i for i in view.items if i.key == wanted), None)
    if item is None:
        raise _BadParameter("no such item")
    none = '<span class="muted">none</span>'
    changed = display.when(item.modified) if item.modified else '<span class="muted">unknown</span>'
    facts = [("Price", _price(item)), ("Count", f'{_count(item)} <span class="st st-{item.count_state}">{_STATUS[item.count_state]}</span>'),
             ("On the till", _SHOWN[item.visibility]), ("SKU", escape(item.sku or "") or none), ("Barcode", escape(item.barcode or "") or none),
             ("Category", escape(", ".join(item.categories)) or none), ("Last edited on the till", changed)]
    recent = tuple(dict.fromkeys(("today", "week", "month", key)))
    intervals = []
    for k, moved in zip(recent, sources["till"].moves(replace(view, items=(item,)), now, *recent)):
        rows = moved.rows
        if rows:
            intervals.append(f"<li><strong>{_LABEL[k]}</strong> · {_read_times(rows[0].coverage)}</li>")
        facts.append((f"Went out, {_LABEL[k].lower()}", f"{_number(rows[0].decrease)}{' ' + escape(rows[0].unit) if rows[0].unit else ''} "
                      f'<span class="muted">counted over {_counted(rows[0].coverage)}</span>' if rows else '<span class="muted">not counted</span>'))
    below = f'<p class="note">{escape(_BELOW_ZERO)}</p>' if item.on_hand is not None and item.on_hand < 0 else ""
    body = _TEMPLATES["item"].substitute(_nav("/item", key, now, [("key", item.key)]), name=escape(item.name), status=escape(_status(view)),
                                         facts="".join(f"<dt>{label}</dt><dd>{value}</dd>" for label, value in facts),
                                         detail=_detail(view), below=below, label=escape(movement.LABEL),
                                         reads=('<details><summary>Which till reads counted?</summary><ul>'
                                                + "".join(intervals) + "</ul></details>") if intervals else "")
    # The browser displays the tab title before the console can recheck this page on arrival.
    return _page("Item details", body)


# path -> (handler, accepted parameter names). Every handler takes the Grant first and calls access.require on it.
ROUTES = {
    "/": (_overview, frozenset({"period"})),
    "/inventory": (_inventory_list, _INVENTORY_PARAMS),
    "/sells": (_sells, frozenset({"period", "view"})),
    "/item": (_item_page, frozenset({"period", "key"})),
}


def handle(request, *, now, config=OFF, sign_in=access.NO_SIGN_IN, sources=None):
    """The Response to `request` at the frozen page instant `now`. `sources` maps a source name ("till") to its reader;
    it is touched only after the owner gate lets the request through. A HEAD request gets the same status, outcome and
    headers as GET would on every path (denials and errors included), with no body."""
    response = _dispatch(request, now, config, sign_in, sources)
    return replace(response, body=b"") if getattr(request, "method", None) == "HEAD" else response


def _dispatch(request, now, config, sign_in, sources):
    grant = access.authorize(request, config, sign_in, now)
    if grant is None:
        return DENIED
    try:
        if request.method not in METHODS:
            return NOT_ALLOWED
        route = ROUTES.get(request.path)
        if route is None:
            return NOT_FOUND
        handler, accepted = route
        body = handler(grant, _single(request.query, accepted), dict(sources or {}), now)
    except _BadParameter:
        return BAD_REQUEST
    except Exception:   # a failing read is shown as unavailable, never as a partial page or a traceback
        return FAILED
    return Response(200, body, "shown")
