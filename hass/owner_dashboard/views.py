"""Request handling for the owner dashboard (AGE-596, Spec Kit task T005; contract specs owner-view "Access and side
effects").

`handle()` is the dashboard's one entry point. It is not mounted anywhere: the dashboard ships switched off and no
server, storefront or deploy unit calls it. Every request runs the same order:
  1. the owner gate (access.authorize) - before anything is read; a denial is one fixed response whatever the reason,
     method or path, so it tells a caller nothing;
  2. method: GET and HEAD only (the dashboard has no change operations); others get a fixed 405;
  3. route: only paths registered in ROUTES; anything else gets a fixed 404;
  4. parameters: only those the route declares, each at most once and valid; otherwise a fixed 400. No response
     echoes a request's path, parameter or value;
  5. the view, which receives the Grant and the read-only sources. A view never writes, syncs, refreshes or sends.
Every response, denials and errors included, is marked no-store and private, and carries a restrictive content policy
(no third-party scripts, fonts or frames). A HEAD response never has a body, whatever its status.
"""
from dataclasses import dataclass, field, replace
from html import escape

from hass.clover import cache

from . import OFF
from . import access, coverage, periods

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
     "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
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
            f'<title>{escape(title)}</title></head>\n<body><main>\n{body_html}\n</main></body></html>\n').encode("utf-8")


DENIED = Response(403, _page("Not available", "<p>Not available.</p>"), "denied")
NOT_ALLOWED = Response(405, _page("Not allowed", "<p>This page can only be viewed.</p>"), "method",
                       PRIVATE_HEADERS + (("Allow", ", ".join(METHODS)),))
NOT_FOUND = Response(404, _page("Not found", "<p>No such page.</p>"), "not-found")
BAD_REQUEST = Response(400, _page("Not understood", "<p>That selection is not available.</p>"), "bad-request")
FAILED = Response(500, _page("Not available right now", "<p>Not available right now.</p>"), "error")


@dataclass(frozen=True)
class TillSource:
    """The till snapshot, read only: the private Clover cache (sqlite mode=ro) for the configured till `identity`.
    Reading never syncs, repairs or creates the cache."""
    state: object
    identity: object

    def read(self):
        return cache.read(self.state, self.identity)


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


_LABEL = {"today": "Today", "week": "This week", "month": "This month", "ytd": "Year to date", "all": "All time"}
_FRESHNESS = {"fresh": "current", "stale": "not current", "unreachable": "the till could not be reached on the last try",
              "expired": "too old to quote", "unknown": "age unknown"}
_PANELS = ("Inventory", "Sales", "Margin", "Website", "Hass activity")


def _overview(grant, params, sources, now):
    """The overview shell: period selection and till-snapshot status. Panels arrive with their own tasks; until then
    each says it is not available, never an empty number."""
    access.require(grant)
    try:
        key = periods.parse_key(params.get("period"))
    except periods.InvalidPeriod:
        raise _BadParameter("unknown period") from None
    till = sources.get("till")
    if till is None:
        status = "Till snapshot: not connected."
    else:
        snapshot, reachable = till.read()
        as_of = None if snapshot is None else snapshot.fetched_at
        state = coverage.inventory_freshness(as_of, now, reachable)
        stamp = None if as_of is None else f"{as_of.astimezone(periods.PACIFIC):%Y-%m-%d %H:%M} Pacific"
        status = ("Till snapshot: none read yet." if stamp is None else
                  f"Till snapshot ({_FRESHNESS[state]}): last good read {stamp}.")
    current = ' aria-current="page"'
    choices = " ".join(f'<a href="?period={k}"{current if k == key else ""}>{escape(_LABEL[k])}</a>' for k in periods.KEYS)
    panels = "\n".join(f"<section><h2>{escape(p)}</h2><p>Not available yet.</p></section>" for p in _PANELS)
    return _page("Shop dashboard", f"<h1>Shop dashboard</h1>\n<nav aria-label=\"Period\">{choices}</nav>\n"
                                   f"<p>{escape(status)}</p>\n{panels}")


# path -> (handler, accepted parameter names). Every handler takes the Grant first and calls access.require on it.
ROUTES = {
    "/": (_overview, frozenset({"period"})),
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
