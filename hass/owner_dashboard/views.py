"""Request handling and pages for the owner dashboard (AGE-596, Spec Kit tasks T005 and T009; contract owner-view
"Access and side effects", "Navigation and state" and "Inventory and stock movement").

`handle()` is the dashboard's one entry point. It is not mounted anywhere: the dashboard ships switched off and no
server, storefront or deploy unit calls it. Every request runs the same order:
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
templates in templates/ filled with escaped text; the one stylesheet, static/dashboard.css, is inlined and allowed by
its hash in the content policy, so a page needs nothing from anywhere else.

Sales page (T016): two separate panels that never feed each other. Measured sales come only through the sales gate
(sales_source; the "sales" source, default sales_source.current(), the refusal): figures with coverage and comparison,
a chart drawn as a data table with a bar per bucket, item and category rankings, hour and weekday views, slow movers
and days of stock left. With no qualified source the panel is one honest "not available" and shows no figure, chart,
ranking, runway or slow mover. Observed stock decreases come only from the till's own reads (movement), always under
their label that says they include stock edits and are not sales, with their covered intervals and excluded items.
"""
from base64 import b64encode
from dataclasses import dataclass, field, replace
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256
from html import escape
from pathlib import Path
from string import Template
from urllib.parse import urlencode

from hass.clover.mapper import format_money, norm_name

from . import OFF
from . import access, coverage, inventory, movement, periods, sales, sales_source

_HERE = Path(__file__).resolve().parent
CSS = (_HERE / "static" / "dashboard.css").read_text(encoding="utf-8")
STYLE_HASH = "'sha256-" + b64encode(sha256(CSS.encode("utf-8")).digest()).decode("ascii") + "'"
_TEMPLATES = {name: Template((_HERE / "templates" / f"{name}.html").read_text(encoding="utf-8"))
              for name in ("overview", "inventory", "sales")}

PRIVATE_HEADERS = (
    ("Cache-Control", "no-store, private, max-age=0"),
    ("Pragma", "no-cache"),
    ("Expires", "0"),
    ("Content-Type", "text/html; charset=utf-8"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Robots-Tag", "noindex, nofollow, noarchive"),
    ("X-Frame-Options", "DENY"),
    ("Content-Security-Policy",
     f"default-src 'none'; style-src {STYLE_HASH}; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
)
METHODS = ("GET", "HEAD")
OUTCOMES = ("shown", "denied", "method", "not-found", "bad-request", "error")   # categorical; the only thing to log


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


def _page(title, body_html):
    return (f'<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{escape(title)}</title><style>{CSS}</style></head>\n'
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

    def decreases(self, view, key, now):
        """Observed stock decreases over period `key` from this till's own per-read counts (read only)."""
        return movement.load_period(self.state, self.identity, view, key, now)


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
_PANELS = (("Sales", "Not available: no qualified sales source. The till cache holds no orders, payments or refunds, "
                     "and a drop in stock is not a sale."),
           ("Margin", "Not available: it needs qualified sales and dated purchase costs."),
           ("Website", "Not available yet."),
           ("Hass activity", "Not available yet."))
_ALERT_ROWS = 10           # per alert list on the overview; the inventory page lists every row
# Page links, relative so a mount prefix works.
_PAGES = (("/", "Overview", "./"), ("/inventory", "Inventory", "inventory"), ("/sales", "Sales", "sales"))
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
    stamp = f"{view.as_of.astimezone(periods.PACIFIC):%Y-%m-%d %H:%M} Pacific"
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


def _number(amount):
    text = format(amount.normalize(), "f")
    return "0" if text == "-0" else text


def _count(item):
    if item.on_hand is None:
        return f'<span class="muted">{_COUNT_GAP[item.count_state]}</span>'
    return _number(item.on_hand) + (f" {escape(item.unit)}" if item.unit else "")


def _price(item):
    if item.price_cents is None or item.price_cents < 0:
        return '<span class="muted">not set</span>'
    per = f" / {escape(item.unit)}" if item.price_type == "PER_UNIT" and item.unit else ""
    return format_money(item.price_cents) + per


_PAGE_CURRENT = ' aria-current="page"'
_PERIOD_CURRENT = ' aria-current="true"'


def _range(key, now):
    span = periods.bounds(key, now)
    if span.current is None:
        return "All time: each measure starts at its earliest proven record; there is no earlier period to compare."
    start, end = (moment.astimezone(periods.PACIFIC) for moment in (span.current.start, span.current.end))
    return (f"{_LABEL[key]}: {start:%a %Y-%m-%d %H:%M} to {end:%a %Y-%m-%d %H:%M} Pacific, "
            f"compared with the {span.comparison} to the same point.")


def _nav(path, key, now, keep=()):
    """{pages, periods}: the page links and the persistent period selector (`keep`: this page's other parameters,
    carried along when the period changes)."""
    pages = "".join(f'<li><a href="{_href(href, [("period", key)])}"{_PAGE_CURRENT if route == path else ""}>'
                    f"{label}</a></li>" for route, label, href in _PAGES)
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
        link = f'<p><a href="{href}">Open these {len(items)} in the item list</a></p>'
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
            parts += [_alert_list("Out of stock", out, key, "out"), _alert_list("Low", low, key, "low"),
                      _alert_list("No count", missing, key), f'<p class="note">{_UNIVERSAL_NOTE}</p>']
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
    panels = "\n".join(f'<section class="card" aria-labelledby="panel-{n}"><h2 id="panel-{n}">{escape(name)}</h2>'
                       f"<p>{escape(why)}</p></section>" for n, (name, why) in enumerate(_PANELS, 1))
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
            + _options("order", "Order", _ORDER.items(), chosen["order"], "Ascending (default)")
            + '<div><button type="submit">Show items</button></div></form>')


def _row(item):
    category = escape(", ".join(item.categories)) if item.categories else '<span class="muted">none</span>'
    return (f'<tr><th scope="row">{escape(item.name)}</th><td>{escape(item.sku or "")}</td>'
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
            f'<table><caption id="items-caption">Items {first} to {last} of {page.total}{scope}</caption>'
            f'<thead><tr>{head}</tr></thead>\n<tbody>\n' + "\n".join(_row(i) for i in page.rows) + "\n</tbody></table></div>\n"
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


# T016: the Sales page. Measured sales and observed stock decreases are separate panels from separate sources.
_SALES_STATE = {"measured": "Measured", "estimated": "Estimated", "partial": "Partial", "unavailable": "Not available"}
_SOURCE_FRESH = {"fresh": "current", "stale": "not current", "unreachable": "the source could not be reached on the last try",
                 "expired": "too old to quote", "unknown": "update time unknown"}
_FIGURE = {"net": "Net item sales", "orders": "Completed orders",
           "average": "Average sale (net item sales / completed orders)", "merchandise": "Merchandise sales",
           "discounts": "Discounts", "refunds": "Merchandise refunds", "units": "Units sold",
           "returned_units": "Units returned", "net_units": "Net units (sold less returned, per unit)"}
_GRAIN = {"hour": "By hour", "day": "By day", "month": "By month"}
_TOP = 5
_NO_SALES = ("The till cache holds no orders, payments or refunds, and a drop in stock is not a sale. Net item sales, "
             "orders, average sale, rankings, hour and weekday views, slow movers and days of stock left stay "
             "unavailable until a sales source is qualified and reconciled.")
_EXCLUDED = {"no-count-now": "no count now", "item-changed": "item changed since, so its earlier unit is unknown",
             "no-comparable-pair": "no comparable pair of reads"}
_NO_RUNWAY = {"no-sales-source": "no qualified sales source", "units-not-reconciled": "sold units are not reconciled",
              "history-incomplete": "the 28 completed days before today are not all covered",
              "unit-uncertain": "sold in another unit, or the till names no unit", "no-demand": "no units sold",
              "no-count": "no count", "counts-not-quoted": "counts too old to quote"}


def _when(moment):
    return f"{moment.astimezone(periods.PACIFIC):%Y-%m-%d %H:%M}"


def _spans(ranges):
    return "; ".join(f"{_when(r.start)} to {_when(r.end)}" for r in ranges)


def _coverage(cov):
    """A metric's coverage in words: state, covered dates and gaps (Pacific), source freshness and last update."""
    word = _SALES_STATE[cov.state]
    if cov.state == "partial" and cov.basis == "estimated":
        word += ", estimated"
    parts = [word + (f": {cov.reason}" if cov.state == "unavailable" and cov.reason else "")]
    if cov.spans:
        parts.append(f"covers {_spans(cov.spans)} Pacific")
    if cov.gaps:
        parts.append(f"not covered {_spans(cov.gaps)} Pacific")
    fresh = f"source {_SOURCE_FRESH[cov.freshness]}"
    parts.append(fresh + (f", last update {_when(cov.as_of)} Pacific" if cov.as_of else ""))
    if cov.state != "unavailable" and not coverage.quotable(cov):
        parts.append(f"Withheld: {sales.WITHHELD}")
    return escape(". ".join(parts) + ".")


def _money(cents):
    """Signed money from exact cents; a Decimal average is rounded half up to the cent only here."""
    if isinstance(cents, Decimal):
        cents = int(cents.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return ("-" if cents < 0 else "") + format_money(abs(cents))


def _quantity(pairs):
    return ", ".join(f"{_number(q)} {escape(u)}" for u, q in pairs) if pairs else "0"


def _amount(name, value):
    if value is None:
        return '<span class="muted">not available</span>'
    if name in sales.UNIT_FIGURES:
        return _quantity(value)
    return str(value) if name == "orders" else _money(value)


def _signed(name, change):
    if name == "orders":
        return f"{change:+d}"
    return ("+" if change >= 0 else "") + _money(change)


def _one_change(name, comparison, unit=None):
    if comparison.state == "not-applicable":
        return "Not applicable"
    if comparison.state == "not-covered":
        return "Not compared: both periods must be fully covered"
    if comparison.state == "basis-differs":
        return "Not compared: measured differently"
    if unit is not None:
        text = ("+" if comparison.change >= 0 else "") + f"{_number(comparison.change)} {escape(unit)}"
    else:
        text = _signed(name, comparison.change)
    if comparison.percent is None:
        return text + " (no percent: the earlier value is zero or less)"
    return text + f" ({comparison.percent.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}%)"


def _change(figure):
    name, comparison = figure.name, figure.comparison
    if figure.prior_coverage is None:
        return "Not applicable"
    if name not in sales.UNIT_FIGURES:
        return _one_change(name, comparison)
    if not comparison:    # no unit on either side: a genuine no-change only when both sides are shown and fully covered
        both = figure.value is not None and figure.prior is not None and \
            figure.coverage.state in coverage.BASES and figure.prior_coverage.state in coverage.BASES
        return "No change: none in either period" if both else "Not compared: both periods must be fully covered"
    return "; ".join(_one_change(name, c, unit) for unit, c in comparison)


def _figures_table(figures):
    head = "".join(f'<th scope="col">{c}</th>' for c in ("Figure", "This period", "Coverage", "Earlier period",
                                                           "Change"))
    rows = []
    for name in sales.FIGURES:
        f = figures[name]
        prior = "Not applicable" if f.prior_coverage is None else _amount(name, f.prior)
        rows.append(f'<tr><th scope="row">{escape(_FIGURE[name])}</th><td class="num">{_amount(name, f.value)}</td>'
                    f"<td class=\"wrap\">{_coverage(f.coverage)}</td><td class=\"num\">{prior}</td>"
                    f"<td class=\"wrap\">{_change(f)}</td></tr>")
    return ('<div class="table-scroll" role="region" aria-labelledby="figures-caption" tabindex="0"><table>'
            '<caption id="figures-caption">Sales figures (net item sales exclude tax, tips and fees)</caption>'
            f'<thead><tr>{head}</tr></thead>\n<tbody>\n' + "\n".join(rows) + "\n</tbody></table></div>")


def _bucket_label(bucket, grain):
    local = bucket.local
    if grain == "hour":
        return f"{local:%H:%M %Z}"           # the offset tells a repeated fall-back hour apart
    return f"{local:%a %Y-%m-%d}" if grain == "day" else f"{local:%b %Y}"


def _chart(points, grain):
    """Net item sales and orders per bucket: a data table whose bar column repeats the written amount. Never an empty
    chart: when no bucket may be shown, only the reason."""
    if not points:
        return "<p>Chart not available: this period has no range yet.</p>"
    shown = [p for p in points if p.net is not None]
    if not shown:
        return f"<p>Chart not available: {escape(_why(points[0].coverage))}.</p>"
    top = max(max(p.net for p in shown), 0)
    best = max(shown, key=lambda p: (p.net, -p.bucket.start.timestamp()))
    total = sum(p.net for p in shown)
    missing = len(points) - len(shown)
    summary = (f"{_GRAIN[grain]}, {len(points)} buckets. Shown total {_money(total)}; highest "
               f"{_bucket_label(best.bucket, grain)} at {_money(best.net)}."
               + (f" {missing} buckets not available (not zero)." if missing else ""))
    rows = []
    for p in points:
        label = _bucket_label(p.bucket, grain)
        if p.net is None:
            cells = '<td class="num"><span class="muted">not available</span></td><td class="num"></td><td></td>'
        else:
            bar = (f'<meter min="0" max="{top}" value="{max(p.net, 0)}" aria-hidden="true"></meter>' if top > 0 else "")
            orders = "" if p.orders is None else str(p.orders)
            cells = f'<td class="num">{_money(p.net)}</td><td class="num">{orders}</td><td>{bar}</td>'
        rows.append(f'<tr><th scope="row">{escape(label)}</th><td>{escape(_spans((p.bucket,)))}</td>{cells}</tr>')
    head = "".join(f'<th scope="col">{c}</th>' for c in ("Bucket (Pacific)", "From / to", "Net item sales",
                                                           "Orders", "Bar"))
    return (f'<p class="note">{escape(summary)}</p>'
            '<div class="table-scroll" role="region" aria-labelledby="chart-caption" tabindex="0"><table>'
            f'<caption id="chart-caption">Net item sales and completed orders, {_GRAIN[grain].lower()} (US dollars)'
            f'</caption><thead><tr>{head}</tr></thead>\n<tbody>\n' + "\n".join(rows) + "\n</tbody></table></div>")


def _rank_rows(rows, names):
    return "".join(f'<tr><th scope="row">{escape(names(r.key))}</th><td class="num">{_money(r.net)}</td>'
                   f'<td class="num">{r.lines}</td></tr>' for r in rows)


def _ranking(title, ranking, names):
    if ranking.state != "shown":
        return f"<h3>{title}</h3><p>Not available: {escape(ranking.reason or 'not covered')}.</p>"
    parts = [f"<h3>{title}</h3>", f'<p class="note">{_coverage(ranking.coverage)}</p>']
    if not ranking.rows:
        parts.append("<p>No sale or refund lines in the covered dates.</p>")
    head = '<thead><tr><th scope="col">Name</th><th scope="col">Net item sales</th><th scope="col">Lines</th></tr></thead>'
    for label, rows in (("Highest", ranking.top(_TOP)), ("Lowest", ranking.bottom(_TOP) if len(ranking.rows) > _TOP
                                                          else ())):
        if rows:
            parts.append(f'<div class="table-scroll" role="region" aria-label="{title}: {label.lower()}" tabindex="0">'
                         f'<table><caption>{title}: {label.lower()} {len(rows)}</caption>{head}<tbody>'
                         f"{_rank_rows(rows, names)}</tbody></table></div>")
    if ranking.unattributed_lines:
        parts.append(f"<p>{ranking.unattributed_lines} lines ({_money(ranking.unattributed_cents)}) are linked to no "
                     "item: they are in net item sales but not ranked.</p>")
    return "\n".join(parts)


def _why(cov):
    """Why nothing under `cov` may be shown: its unavailable reason, or that the source's stamp is not quotable."""
    if cov.state == "unavailable":
        return cov.reason or "not covered"
    return sales.WITHHELD if not coverage.quotable(cov) else "not covered"


def _reached(spans, by):
    """The Pacific hours of day (or weekdays) the covered spans reach. A slot outside them is not in the period: it
    is never shown as a zero."""
    size = 24 if by == "hour" else 7
    seen = set()
    for span in spans:
        cursor = span.start
        while cursor < span.end and len(seen) < size:   # Pacific offsets are whole hours: UTC hours step Pacific hours
            local = cursor.astimezone(periods.PACIFIC)
            seen.add(local.hour if by == "hour" else local.weekday())
            cursor = cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return seen


def _profile(title, profile):
    if profile.state != "shown":
        return f"<h3>{title}</h3><p>Not available: {escape(profile.reason or 'not covered')}.</p>"
    label = (lambda i: f"{i:02d}:00") if profile.by == "hour" else (lambda i: sales.WEEKDAYS[i])
    reached = _reached(profile.coverage.spans, profile.by)
    rows = "".join(f'<tr><th scope="row">{label(s.index)}</th><td class="num">{_money(s.net)}</td>'
                   f'<td class="num">{"" if s.orders is None else s.orders}</td></tr>' if s.index in reached else
                   f'<tr><th scope="row">{label(s.index)}</th><td class="num"><span class="muted">not in the period'
                   '</span></td><td class="num"></td></tr>' for s in profile.slots)
    return (f"<h3>{title}</h3><p class=\"note\">{_coverage(profile.coverage)}</p>"
            f'<div class="table-scroll" role="region" aria-label="{title}" tabindex="0"><table><thead><tr>'
            f'<th scope="col">{"Hour (Pacific)" if profile.by == "hour" else "Weekday"}</th>'
            f'<th scope="col">Net item sales</th><th scope="col">Orders</th></tr></thead><tbody>{rows}</tbody></table>'
            "</div>")


def _names(items):
    return ", ".join(escape(name) for _, name in items)


def _slow(result):
    if result.state != "shown":
        return f"<h3>Slow movers</h3><p>Not available: {escape(result.reason or 'not covered')}.</p>"
    days = result.days.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    parts = ["<h3>Slow movers</h3>",
             f'<p class="note">Items on the till with a count and sales in the covered dates, lowest average units '
             f"per day first within each unit, over {_number(days)} covered days. {_coverage(result.coverage)}</p>"]
    if result.rows:
        rows = "".join(f'<tr><th scope="row">{escape(r.name)}</th><td>{escape(r.unit)}</td>'
                       f'<td class="num">{_number(r.units)}</td>'
                       f'<td class="num">{_number(r.per_day.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))}</td></tr>'
                       for r in result.rows)
        parts.append('<div class="table-scroll" role="region" aria-label="Slow movers" tabindex="0"><table><thead><tr>'
                     '<th scope="col">Item</th><th scope="col">Unit</th><th scope="col">Sold</th>'
                     f'<th scope="col">Per day</th></tr></thead><tbody>{rows}</tbody></table></div>')
    if result.unsold:
        parts.append(f"<p>No recorded sales in the covered dates (sales before them are not known): "
                     f"{_names(result.unsold)}.</p>")
    if result.uncertain:
        parts.append(f"<p>Sold in another unit or without units, so not compared: {_names(result.uncertain)}.</p>")
    return "\n".join(parts)


def _runway(view, projection, now):
    title = "<h3>Days of stock left <span class=\"tag\">Estimate</span></h3>"
    if view is None or view.state != "shown":
        return f"{title}<p>Not available: no till snapshot.</p>"
    found = movement.runways(view, projection, now)
    listed = [i for i in view.items if i.actionable]
    estimates = sorted((found[i.key].days, norm_name(i.name), i.key, i) for i in listed
                       if found[i.key].state == "estimate")
    others = {}
    for i in listed:
        if found[i.key].state == "none":
            others[found[i.key].reason] = others.get(found[i.key].reason, 0) + 1
    window = movement.demand_window(now)
    parts = [title, f'<p class="note">Current count / average gross units sold per day over the 28 completed Pacific '
                    f"days {escape(_spans((window,)))}; returns are not demand.</p>"]
    if estimates:
        rows = "".join(f'<tr><th scope="row">{escape(i.name)}</th><td class="num">{_count(i)}</td>'
                       f'<td class="num">{_number(days.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))}</td></tr>'
                       for days, _, _, i in estimates)
        parts.append('<div class="table-scroll" role="region" aria-label="Days of stock left" tabindex="0"><table>'
                     '<thead><tr><th scope="col">Item</th><th scope="col">Count</th>'
                     f'<th scope="col">Days left (estimate)</th></tr></thead><tbody>{rows}</tbody></table></div>')
    out = sum(found[i.key].state == "out" for i in listed)
    if out:
        parts.append(f"<p>Out of stock: {out} items.</p>")
    parts += [f"<p>No estimate for {n} items: {escape(_NO_RUNWAY[reason])}.</p>" for reason, n in sorted(others.items())]
    return "\n".join(parts)


def _measured_sales(key, projection, view, now):
    if projection.refused is not None:
        why = projection.refused if projection.refused == sales_source.NO_SOURCE_REASON else \
            f"the sales source's records were refused ({projection.refused})"
        return f"<p>Not available: {escape(why)}.</p>\n<p>{escape(_NO_SALES)}</p>"
    span = sales.bounds(key, projection, now)
    names = {i.key: i.name for i in view.items} if view is not None and view.state == "shown" else {}
    item_name = lambda k: names.get(k, "Item not in the current till list")   # noqa: E731
    return "\n".join((
        _figures_table(sales.figures(projection, span, now)),
        "<h3>Over the period</h3>", _chart(sales.series(projection, span, now), span.grain),
        _ranking("Items by net item sales", sales.ranking(projection, span.current, now, "item"), item_name),
        _ranking("Categories by net item sales", sales.ranking(projection, span.current, now, "category"), str),
        _profile("By hour of day", sales.profile(projection, span.current, now, "hour")),
        _profile("By weekday", sales.profile(projection, span.current, now, "weekday")),
        _slow(movement.slow_movers(view, projection, span.current, now)) if view is not None else
        "<h3>Slow movers</h3><p>Not available: no till snapshot.</p>",
        _runway(view, projection, now)))


def _unit_name(unit):
    return escape(unit) if unit else '<span class="muted">no unit named</span>'


def _counted(cov):
    """The intervals one decrease value was counted over (Pacific); partial when the period has gaps."""
    word = "covers the whole period" if cov.state in coverage.BASES else "partial"
    return f"{word}: {_spans(cov.spans)} Pacific"


def _decreases(view, till, key, now):
    """The observed stock decreases panel: never sales, always with its covered intervals and the items left out."""
    if view is None or view.state != "shown":
        return f"<p>Not available: no till snapshot. {escape(_status(view))}</p>"
    found = till.decreases(view, key, now)
    if found.state != "shown":
        return f"<p>Not available: {escape(found.reason)}.</p>"
    parts = [f'<p class="note">Counted for every item listed: {_coverage(found.coverage)}</p>',
             f'<p class="note">Pairs of consecutive till reads at most {int(movement.MAX_GAP.total_seconds() // 60)} '
             "minutes apart, wholly inside the period; only drops count, a restock is never negative. A missing count "
             "or an item change is a gap for that item.</p>"]
    if not found.rows:
        parts.append("<p>No covered interval in this period, so no decrease is shown (not zero).</p>")
    else:
        totals = "".join(f"<li>{_unit_name(u)}: {_number(q)}, {_counted(cov)}</li>" if q is not None else
                         f"<li>{_unit_name(u)}: no interval counted for every item, so no total (not zero)</li>"
                         for u, q, cov in found.totals)
        parts.append("<p>Total, per unit (never added across units), only over the intervals counted for every item "
                     f"of that unit:</p><ul>{totals}</ul>")
        rows = "".join(f'<tr><th scope="row">{escape(r.name)}</th><td>{_unit_name(r.unit)}</td>'
                       f'<td class="num">{_number(r.decrease)}</td><td class="num">{r.pairs}</td>'
                       f'<td class="num">{r.left_out}</td><td>{_counted(r.coverage)}</td></tr>' for r in found.rows)
        parts.append('<div class="table-scroll" role="region" aria-labelledby="stock-caption" tabindex="0"><table>'
                     f'<caption id="stock-caption">{escape(movement.LABEL)}</caption><thead><tr>'
                     '<th scope="col">Item</th><th scope="col">Unit</th><th scope="col">Decrease</th>'
                     '<th scope="col">Pairs counted</th><th scope="col">Pairs left out</th>'
                     '<th scope="col">Counted intervals</th></tr></thead>'
                     f"<tbody>{rows}</tbody></table></div>")
    if found.excluded:
        items = "".join(f"<li>{escape(name)}: {_EXCLUDED[why]}</li>" for _, name, why in found.excluded)
        parts.append(f'<h3>Left out: {len(found.excluded)}</h3><ul>{items}</ul>')
    if found.unlisted:
        parts.append(f"<p>{found.unlisted} items in the read history are no longer on the till and are not shown.</p>")
    return "\n".join(parts)


def _sales_page(grant, params, sources, now):
    """Measured sales (through the sales gate only) and observed stock decreases (the till's reads only), side by side
    and never mixed."""
    access.require(grant)
    key = _period(params)
    reader = sources.get("sales")
    projection = sales_source.current() if reader is None else reader.projection()
    view = _snapshot(sources, now)
    body = _TEMPLATES["sales"].substitute(
        _nav("/sales", key, now), sales=_measured_sales(key, projection, view, now), stock_label=escape(movement.LABEL),
        stock=_decreases(view, sources.get("till"), key, now))
    return _page("Sales and stock movement", body)


# path -> (handler, accepted parameter names). Every handler takes the Grant first and calls access.require on it.
ROUTES = {
    "/": (_overview, frozenset({"period"})),
    "/inventory": (_inventory_list, _INVENTORY_PARAMS),
    "/sales": (_sales_page, frozenset({"period"})),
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
