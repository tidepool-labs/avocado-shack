"""HASS-CLOVER-1/2: read-only Clover REST v3 client with an injected HTTP layer.

READ ONLY: the client has no write method. It can only GET the paths in READ_PATHS: the merchant's basic record, items, item stocks,
categories, item labels and sets of choices (nothing about sales, orders, payments, customers or employees); any other path, method or host is refused before a request
exists. The separate sales.SalesClient allows only a bounded order GET with its own read credential. The HTTP layer
is a callable `transport(Request) -> Response` that is passed in. Tests pass recorded fixtures.

Errors carry a status number or a fixed phrase, never a header, a body, a URL query or the token. Nothing here logs a header.
Rate limits (docs.clover.com/dev/docs/api-usage-rate-limits): 16 requests/s and 5 concurrent per token. This client is
synchronous (one request in flight), paces itself well under that, honours Retry-After on a 429 and gives up after `max_retries`.
"""
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode

from hass.clover.mapper import barcode

LOG = logging.getLogger("hass.clover")

HOSTS = {"sandbox": "https://apisandbox.dev.clover.com", "production": "https://api.clover.com"}  # production = North America
USER_AGENT = "AvocadoShack-Hass/1 (read-only inventory client)"
MERCHANT_RE = re.compile(r"[A-Za-z0-9]{8,20}")
ID = r"[A-Za-z0-9]{1,32}"
# HASS-CLOVER-2: the ONLY reads: "" is the merchant's basic record (GET /v3/merchants/{mId}); then items, item stocks, categories, labels (tags), sets of choices (modifier groups).
READ_PATH_TEXT = ("", r"/items", rf"/items/{ID}", r"/item_stocks", rf"/item_stocks/{ID}", r"/categories", r"/tags", r"/modifier_groups")
READ_PATHS = tuple(re.compile(p) for p in READ_PATH_TEXT)
READ_METHODS = frozenset({"GET"})
PAGE_SIZE = 1000                 # documented maximum `limit` for GET /items
MAX_PAGES = 50                   # 50,000 items is far beyond a shop; a longer loop is a bug
RETRY_STATUS = frozenset({429, 500, 502, 503, 504, 507})
BODY_LIMIT = 8 * 1024 * 1024
EXPAND = "itemStock,categories,tags"


class CloverError(Exception):
    """Any client failure. `status` is the HTTP status when there was one; the message is fixed text plus that number."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class CloverRefused(CloverError):
    """The client refused to build the request (path, method or host not allowed). Nothing was sent."""


class CloverAuthError(CloverError):
    """401. Clover returns 401 both for a bad token and for a token without the needed permission."""


class CloverNotFound(CloverError):
    pass


class RateLimited(CloverError):
    """429 after every retry. `retry_after` is the number of seconds Clover last asked for."""

    def __init__(self, retry_after):
        super().__init__("clover rate limit; retries used up", 429)
        self.retry_after = retry_after


class CloverUnavailable(CloverError):
    """No usable answer: the network failed, or Clover answered 5xx on every retry."""


class SecretHeaders(dict):
    """Request headers; printing one shows the names only."""

    def __repr__(self):
        return "SecretHeaders(" + ", ".join(sorted(self)) + ")"

    __str__ = __repr__


@dataclass(frozen=True)
class Request:
    method: str
    url: str
    headers: SecretHeaders = field(repr=False)
    body: "bytes | None" = None


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict = field(default_factory=dict, repr=False)  # lower-case names
    body: bytes = field(default=b"", repr=False)


class CloverClient:
    """Reads items and stock. `token` is a credential.Token; `transport` is the injected HTTP layer."""
    _paths = READ_PATHS   # sales.SalesClient has its own list instead of this one, never on top of it

    def __init__(self, merchant_id, token, transport, environment="sandbox", *, page_size=PAGE_SIZE, max_retries=3,
                 min_interval=0.25, sleep=time.sleep, monotonic=time.monotonic):
        if environment not in HOSTS:
            raise CloverRefused("unknown environment")
        if not isinstance(merchant_id, str) or not MERCHANT_RE.fullmatch(merchant_id):
            raise CloverRefused("bad merchant id")
        if not 1 <= page_size <= PAGE_SIZE or not 0 <= max_retries <= 5:
            raise CloverRefused("bad client setting")
        self._merchant, self._token, self._transport, self.environment = merchant_id, token, transport, environment
        self._page_size, self._max_retries, self._min_interval = page_size, max_retries, min_interval
        self._sleep, self._monotonic, self._last = sleep, monotonic, None
        self._before_read = None
        self._lock = threading.RLock()  # one caller at a time (a write's own last look may read inside it): well inside Clover's 5-concurrent limit

    def __repr__(self):
        return f"CloverClient(environment={self.environment!r}, read-only)"

    def __reduce__(self):
        raise TypeError("CloverClient cannot be serialised")

    def _guard_reads(self, before):
        """Attach a pre-request check to a newly constructed preview client only."""
        self._before_read = before
        return self

    # ---- the read API -------------------------------------------------------------------------------------------------
    def get_merchant(self):
        """The merchant's basic record (GET /v3/merchants/{mId}, no expand). `check` uses its status and id only."""
        return self._get("", {})

    def first_items(self, limit=1):
        """One page of items, no expand: `check` proves the token can read inventory. Returns the raw page document."""
        if type(limit) is not int or not 1 <= limit <= 10:
            raise CloverRefused("bad limit")
        doc = self._get("/items", {"limit": limit})
        self._elements(doc)
        return doc

    def list_items(self, modified_since_ms=None):
        """All items with stock, categories and tags, page by page. `modified_since_ms` limits to items changed since then."""
        query = {"expand": EXPAND, "limit": self._page_size}
        if modified_since_ms is not None:
            if type(modified_since_ms) is not int or modified_since_ms < 0:
                raise CloverRefused("bad filter")
            query["filter"] = f"modifiedTime>={modified_since_ms}"
        return self._pages("/items", query)

    def _pages(self, path, query):
        out = []
        for page in range(MAX_PAGES):
            got = self._elements(self._get(path, {**query, "offset": page * self._page_size}))
            out.extend(got)
            if len(got) < self._page_size:
                return out
        raise CloverError("too many pages")

    def get_item(self, item_id):
        return self._get(f"/items/{item_id}", {"expand": EXPAND})

    def get_tax(self, item_id):
        """One item with its tax rates: a read of its own, because Clover expands at most three fields in one call."""
        return self._get(f"/items/{item_id}", {"expand": "taxRates"})

    def get_choices(self, item_id):
        """One item with the sets of choices the register offers for it (Clover: modifier groups), a read of its own as above."""
        return self._get(f"/items/{item_id}", {"expand": "modifierGroups"})

    def get_stock(self, item_id):
        return self._get(f"/item_stocks/{item_id}", {})

    def list_stocks(self):
        """Every item stock record (items the merchant counts), page by page."""
        return self._pages("/item_stocks", {"limit": self._page_size})

    def list_categories(self):
        return self._pages("/categories", {"limit": self._page_size})

    def list_tags(self):
        """The till's labels; Clover's API calls them tags."""
        return self._pages("/tags", {"limit": self._page_size})

    def list_choices(self):
        """The till's sets of choices, each with what can be picked and its price."""
        return self._pages("/modifier_groups", {"expand": "modifiers", "limit": self._page_size})

    def find_by_sku(self, sku):
        """Items whose SKU equals `sku` exactly (the collision check made right before a create)."""
        if not isinstance(sku, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", sku):
            raise CloverRefused("bad sku")
        return self._elements(self._get("/items", {"filter": f"sku={sku}", "limit": 10}))

    # ---- internals ----------------------------------------------------------------------------------------------------
    @staticmethod
    def _elements(doc):
        els = doc.get("elements") if isinstance(doc, dict) else None
        if not isinstance(els, list) or not all(isinstance(e, dict) for e in els):
            raise CloverError("unexpected response shape")
        return els

    def build(self, method, path, query):
        """The Request for an allowed read, or CloverRefused. Public so tests can prove what is refused."""
        if method not in READ_METHODS:
            raise CloverRefused("method not allowed")
        if not any(p.fullmatch(path) for p in self._paths):
            raise CloverRefused("path not allowed")
        qs = urlencode(query, doseq=True, safe=">=,")  # modifiedTime>=123 and expand=a,b stay readable; everything else is escaped
        url = f"{HOSTS[self.environment]}/v3/merchants/{self._merchant}{path}" + (f"?{qs}" if qs else "")
        headers = SecretHeaders({"Authorization": self._token.authorization(), "Accept": "application/json", "User-Agent": USER_AGENT})
        return Request("GET", url, headers)

    def _get(self, path, query):
        request = self.build("GET", path, query)
        with self._lock:
            attempt = 0
            while True:
                self._pace()
                failure, response = self._send(request, self._before_read)
                status = failure or getattr(response, "status", None)
                LOG.info("clover GET %s -> %s", path or "(merchant)", status)  # path template + status only; never a header, query or body
                if failure is None and status == 200:
                    return self._json(response)
                wait = self._retry_wait(response, attempt)
                if status in RETRY_STATUS and attempt < self._max_retries:
                    attempt += 1
                    self._sleep(wait)
                    continue
                break
        self._raise(status, wait)

    def _send(self, request, before=None):
        """(failure, response): failure is a fixed word when the transport raised; its message is dropped (it may name a header).
        `before` (admitted writes or attended preview reads) runs after connection setup and before any request byte: a transport with
        `send_checked` calls it itself; a fixture transport has no connection setup, so it runs right before the call."""
        checked = getattr(self._transport, "send_checked", None) if before else None
        try:
            if before and checked is None:
                before()
            response = checked(request, before) if checked else self._transport(request)
        except SessionEnded:
            raise  # raised only before any byte of this request was handed over: nothing was sent
        except Exception:  # noqa: BLE001 - any transport failure; the foreign message is deliberately not kept
            return "transport", None
        if not isinstance(response, Response) or not isinstance(response.status, int):
            return "transport", None
        return None, response

    def _pace(self):
        now = self._monotonic()
        if self._last is not None and now - self._last < self._min_interval:
            self._sleep(self._min_interval - (now - self._last))
        self._last = self._monotonic()

    @staticmethod
    def _retry_wait(response, attempt):
        """Seconds to wait: Retry-After when Clover sent a whole number (1-30), else 1, 2, 4 ..."""
        raw = (response.headers.get("retry-after") if response is not None else None) or ""
        text = raw.strip()
        if text and text.isascii() and text.isdigit():  # ASCII digits only: int() refuses e.g. superscripts
            digits = text.lstrip("0")
            # clamp on length first so a huge digit string is never converted to an int
            return 30 if len(digits) > 2 else max(1, min(30, int(digits or "0")))
        return min(30, 2 ** attempt)

    @staticmethod
    def _json(response):
        if len(response.body) > BODY_LIMIT:
            raise CloverError("response too large", response.status)
        try:
            doc = json.loads(response.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            doc = None
        if not isinstance(doc, dict):
            raise CloverError("response is not a JSON object", response.status)
        return doc

    @staticmethod
    def _raise(status, wait):
        if status == "transport":
            raise CloverUnavailable("clover could not be reached")
        if status == 429:
            raise RateLimited(wait)
        if status == 401:
            raise CloverAuthError("clover refused the key (invalid, or missing the inventory permission)", 401)
        if status == 404:
            raise CloverNotFound("clover has no such item", 404)
        if status in RETRY_STATUS:
            raise CloverUnavailable(f"clover unavailable ({status})", status)
        raise CloverError(f"clover answered {status}", status)


# AGE-2237 (Clover item-safety research, sections 3.1 and 8): a write carries ONLY the fields it changes. Clover's own sample
# update body also sets defaultTaxRates and isRevenue, so a copied body would silently change tax and revenue; server-set
# fields (id, modifiedTime, deleted, stockCount, itemStock) are never written. Hass writes no revenue field at all, and
# `defaultTaxRates` only alone in its own call, when the owner says so for one item.
UNLINK = "/category_items?delete=true"
LABEL, UNLABEL = "/tag_items", "/tag_items?delete=true"
CHOICES, UNCHOICES = "/item_modifier_groups", "/item_modifier_groups?delete=true"
ITEM_WRITE_FIELDS = frozenset({"name", "price", "priceType", "unitName", "sku", "hidden", "available", "autoManage"})


def check_write(method, path, payload):
    """Refuse (CloverRefused, nothing sent) any write outside Hass's few shapes:
    POST /items or /items/{id} with only ITEM_WRITE_FIELDS; POST /items/{id} with `code` ALONE, a retail barcode or "" (batch.py: a
    barcode never travels with a price or any other field) or `cost` ALONE, whole cents (never next to a price: the two are easily mixed up)
    or `defaultTaxRates` ALONE, true or false (batch.py: the owner's own words about the tax of one item); PUT /item_stocks/{id} with only `quantity`;
    POST /category_items whose every link names BOTH a category id and an item id (Clover reads a link call with one side
    missing as "remove ALL links on the other side"); POST /category_items?delete=true with exactly ONE such link (batch.py: the undo of a
    category Hass filled in, and the second step of a move; it takes the item out of that one category and deletes neither);
    POST /tag_items, with or without ?delete=true, with exactly ONE link between a label and an item; POST /item_modifier_groups the same way between a set of choices and an item; POST /categories (a new one) or
    /categories/{id} (another name) with only a name; and DELETE of exactly one
    item, /items/{id} with no body (the bulk `?itemIds=` form can't match the path)."""
    if method == "DELETE":
        if not re.fullmatch(rf"/items/{ID}", path) or payload is not None:
            raise CloverRefused("write path not allowed")
        return
    if not isinstance(payload, dict) or not payload:
        raise CloverRefused("write body not allowed")
    if method == "POST" and re.fullmatch(rf"/items(?:/{ID})?", path):
        if set(payload) == {"code"} and path != "/items":
            if payload["code"] != "" and barcode(payload["code"]) != payload["code"]:
                raise CloverRefused("not a barcode")
        elif set(payload) == {"cost"} and path != "/items":
            if type(payload["cost"]) is not int or payload["cost"] < 0:
                raise CloverRefused("not a cost")
        elif set(payload) == {"defaultTaxRates"} and path != "/items":
            if type(payload["defaultTaxRates"]) is not bool:
                raise CloverRefused("not a yes or no")
        elif set(payload) - ITEM_WRITE_FIELDS:
            raise CloverRefused("write field not allowed")
    elif method == "PUT" and re.fullmatch(rf"/item_stocks/{ID}", path):
        if set(payload) != {"quantity"}:
            raise CloverRefused("write field not allowed")
    elif method == "POST" and re.fullmatch(rf"/categories(?:/{ID})?", path):
        if set(payload) != {"name"} or not isinstance(payload["name"], str) or not payload["name"].strip():
            raise CloverRefused("write field not allowed")
    elif method == "POST" and path in ("/category_items", UNLINK):
        links = payload.get("elements")
        if set(payload) != {"elements"} or not isinstance(links, list) or not links or not all(
                isinstance(e, dict) and set(e) == {"category", "item"}
                and all(isinstance(e[k], dict) and set(e[k]) == {"id"} and isinstance(e[k]["id"], str)
                        and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", e[k]["id"]) for k in ("category", "item")) for e in links):
            raise CloverRefused("a link call must name both a category and an item")
        if path == UNLINK and len(links) != 1:
            raise CloverRefused("only one category link at a time can be taken away")
    elif method == "POST" and path in (LABEL, UNLABEL, CHOICES, UNCHOICES):
        links = payload.get("elements")
        if set(payload) != {"elements"} or not isinstance(links, list) or len(links) != 1 or not isinstance(links[0], dict) or set(links[0]) != {"tag" if path in (LABEL, UNLABEL) else "modifierGroup", "item"} or not all(
                isinstance(end, dict) and set(end) == {"id"} and isinstance(end["id"], str) and re.fullmatch(ID, end["id"]) for end in links[0].values()):
            raise CloverRefused("a link call must name exactly one label or set of choices, and one item")
    else:
        raise CloverRefused("write path not allowed")


class SessionEnded(CloverRefused):
    """STOP, expiry or a changed admission (hass/clover/admission.py) refused this write before any of it was sent."""


class CloverWriteClient(CloverClient):
    """Separate service write client; the existing read-only client remains read-only. `check` (an admission's) runs before
    every write, under the send lock, after pacing and connection setup; reads are not gated (read-backs need them)."""

    def __init__(self, *args, check=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._check = check

    def write(self, method, path, payload, last=None):
        """One attempt only: an ambiguous write must be recovered by read-back, never retried. `last` (batch.py) looks at the item once
        more after pacing and connection setup; it raises SessionEnded to send nothing. The admission's check stays the very last step."""
        check_write(method, path, payload)

        def before():
            last()
            if self._check:
                self._check()
        request = self.build("GET", "/items", {})
        if payload is not None:
            request.headers["Content-Type"] = "application/json"
        request = Request(method, request.url.removesuffix("/items") + path, request.headers,
                          None if payload is None else json.dumps(payload, allow_nan=False).encode())
        with self._lock:
            self._pace()
            failure, response = self._send(request, before if last else self._check)
        status = failure or response.status
        if failure is None and status in (200, 201, 204):
            return self._json(response) if response.body else {}
        self._raise(status, 1)
