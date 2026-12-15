"""Owner dashboard served UI on every delivered route (AGE-596, Spec Kit hass-owner-dashboard V01 and V07; task T025).

Contract (FR-011, SC-006; contract owner-view "Access and side effects" and "Navigation and state"): every page the
dashboard serves, on every route and period, with its sources present, withheld or absent, can be used by keyboard and
screen reader on a phone or a desktop, never tells a state by colour alone, needs nothing from the network, and offers
only links that lead to a page the dashboard serves, under any mount prefix, keeping the selected period. A loopback
HTTP run checks what only a real transport shows. The V01 access, privacy and read-only checks in
test_owner_dashboard_access walk views.ROUTES, so a new route is checked there without being listed by hand.

Believable bugs caught: unclosed or misnested markup; a second h1 or a skipped heading level; a form control without
its label, or a label/aria reference to a missing or duplicated id; a positive tabindex, or a focusable scroll region
with no name; a header cell without scope, or a table with no caption or name, or outside its scrolling region (a wide
table that breaks the phone layout); an empty or script link, a script handler, a prefetch or download hook; a status or
gap shown only by colour; a chart bar that is the only place its value appears; a viewport that blocks zoom; a focusable
element with no visible focus style, or a stylesheet that removes the outline; page links that are not first in the tab
order; a render that opens a socket or a process; a link that works only at the site root, drops the period or leads to
a refusal; a header a real HTTP server cannot send; a HEAD answer whose body corrupts the next answer on a kept-alive
connection; a page still shown after sign-out on the same connection; a slow warm period switch on any route.
"""
import os
import re
import socket
import subprocess
import threading
import time
import unittest
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from html.parser import HTMLParser
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from hass.content_model import REPO_ROOT
from hass.owner_dashboard import DashboardConfig, periods, views
from hass.owner_dashboard.access import Session
from hass.tests import test_owner_dashboard_sales_figures as figures
from hass.tests import test_owner_dashboard_sales_page as sales_page
from hass.tests.owner_dashboard_fixtures import IDENTITY, NOW, every_status_rows, item, till_state

OWNER = "ui-owner-principal-canary"
ON = DashboardConfig(enabled=True, owners=frozenset({OWNER}))
LATER = NOW + timedelta(minutes=5)
MONEY = re.compile(r"\$\d[\d,]*\.\d\d")
VOID = frozenset("area base br col embed hr img input link meta source track wbr".split())
# 70 till items (two pages), every count status, categories and a shared name.
MANY = every_status_rows() + [item(f"FX-M{i:03d}", f"Fixture Many {i:03d}", str(i % 9), categories=(f"Cat {i % 4}",))
                              for i in range(60)]
INVENTORY_VIEWS = ((("q", "fixture many 01"),), (("stock", "low"), ("visibility", "visible")), (("page", "2"),),
                   (("sort", "count"), ("order", "desc")), (("category", "Pantry"),))


class SignIn:
    """The stand-in sign-in: one live owner session until signed out."""

    def __init__(self):
        self.session = Session(OWNER, NOW + timedelta(days=60))

    def verify(self, request):
        return self.session


def get(path, query, sources, now, method="GET", sign_in=None):
    return views.handle(views.Request(method, path, tuple(query)), now=now, config=ON, sign_in=sign_in or SignIn(),
                        sources=sources)


@contextmanager
def scenarios():
    """(name, sources, page instant) for each state a page can be in: counts quoted, counts withheld as too old, a
    qualified sales source, and no source at all."""
    with till_state((NOW, MANY)) as listed, till_state(*sales_page.pulls(extra=MANY)) as sold:
        till = {"till": views.TillSource(listed, IDENTITY)}
        yield (("counts", till, LATER), ("withheld", till, NOW + timedelta(days=3)),
               ("sales", {"till": views.TillSource(sold, IDENTITY), "sales": sales_page.Sales(figures.qualified())},
                figures.NOW),
               ("no sources", {}, LATER))


def requests():
    for path in sorted(views.ROUTES):
        for key in periods.KEYS:
            yield path, (("period", key),)
    for extra in INVENTORY_VIEWS:
        yield "/inventory", (("period", "week"),) + extra


def served():
    """(label, Response) for every route, period and inventory view in every scenario."""
    with scenarios() as cases:
        return [(f"{name} {path}?{urlencode(query)}", get(path, query, sources, now))
                for name, sources, now in cases for path, query in requests()]


_SERVED = []


def pages():
    if not _SERVED:
        _SERVED.extend(served())
    return _SERVED


class Node:
    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.parent, self.children = tag, {k: v or "" for k, v in attrs}, parent, []

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, Node):
                yield from child.walk()

    def text(self):
        return " ".join("".join(c if isinstance(c, str) else f" {c.text()} " for c in self.children).split())

    def classes(self):
        return self.attrs.get("class", "").split()

    def ancestors(self):
        node = self.parent
        while node is not None:
            yield node
            node = node.parent


class Tree(HTMLParser):
    """The page as a node tree; `errors` lists misnested or unclosed elements."""

    def __init__(self, body):
        super().__init__(convert_charrefs=True)
        self.root = self.open = Node("#document", (), None)
        self.errors = []
        self.feed(body.decode("utf-8"))
        self.close()
        if self.open is not self.root:
            self.errors.append(f"unclosed <{self.open.tag}>")
        self.nodes = list(self.root.walk())

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.open)
        self.open.children.append(node)
        if tag not in VOID:
            self.open = node

    def handle_startendtag(self, tag, attrs):
        self.open.children.append(Node(tag, attrs, self.open))

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if self.open.tag != tag:
            self.errors.append(f"</{tag}> closes <{self.open.tag}>")
            return
        self.open = self.open.parent

    def handle_data(self, data):
        self.open.children.append(data)


def focusable(node):
    return ((node.tag == "a" and "href" in node.attrs) or node.tag in ("button", "select", "textarea")
            or (node.tag == "input" and node.attrs.get("type") != "hidden") or "tabindex" in node.attrs)


def problems(body):
    """Every keyboard, screen-reader, phone-layout and colour-only problem in a served page (empty when none)."""
    tree = Tree(body)
    found, ids = list(tree.errors), {}
    for node in tree.nodes:
        if "id" in node.attrs:
            if node.attrs["id"] in ids:
                found.append(f"duplicate id {node.attrs['id']}")
            ids[node.attrs["id"]] = node

    def name(node):
        return node.attrs.get("aria-label", "").strip() or " ".join(
            ids[r].text() for r in node.attrs.get("aria-labelledby", "").split() if r in ids).strip()

    def tags(tag):
        return [n for n in tree.nodes if n.tag == tag]

    if [n.attrs.get("lang") for n in tags("html")] != ["en"]:
        found.append("page language not set")
    if len(tags("title")) != 1 or not tags("title")[0].text():
        found.append("page title missing")
    viewport = [n.attrs.get("content", "") for n in tags("meta") if n.attrs.get("name") == "viewport"]
    if len(viewport) != 1 or "width=device-width" not in viewport[0] or re.search(r"user-scalable|maximum-scale",
                                                                                  viewport[0]):
        found.append("viewport missing or blocks zoom")
    if len(tags("main")) != 1:
        found.append("not one main landmark")
    levels = [int(n.tag[1]) for n in tree.nodes if re.fullmatch(r"h[1-6]", n.tag)]
    if levels[:1] != [1] or levels.count(1) != 1:
        found.append("not one h1, first")
    found += [f"heading h{a} then h{b} skips a level" for a, b in zip(levels, levels[1:]) if b > a + 1]
    labels = {n.attrs.get("for"): n.text() for n in tags("label")}
    for node in tree.nodes:
        for attr in ("for", "aria-labelledby", "aria-describedby", "aria-controls"):
            found += [f"{attr} points to missing id {ref}" for ref in node.attrs.get(attr, "").split()
                      if ref not in ids]
        found += [f"script handler {a}" for a in node.attrs if a.startswith("on")]
        found += [f"{a} attribute" for a in ("download", "ping", "autofocus") if a in node.attrs]
        if node.tag in ("script", "link", "iframe", "img", "object", "embed", "base", "audio", "video"):
            found.append(f"<{node.tag}> element")
        if "tabindex" in node.attrs and (node.attrs["tabindex"] != "0" or node.attrs.get("role") != "region"
                                         or not name(node)):
            found.append("focus stop that is not a named region")
        if "aria-current" in node.attrs and (node.tag != "a" or not any(a.tag == "nav" for a in node.ancestors())):
            found.append("aria-current outside navigation links")
        if node.tag in ("input", "select", "textarea") and node.attrs.get("type") != "hidden" \
                and not labels.get(node.attrs.get("id")):
            found.append(f"{node.tag} without a label")
        if node.tag in ("a", "button") and not node.text():
            found.append(f"{node.tag} without text")
        if node.tag == "a" and (not node.attrs.get("href") or node.attrs["href"].lower().startswith("javascript:")):
            found.append("link without a page")
        if set(node.classes()) & {"st", "muted", "tag"} and not node.text():
            found.append("state told by colour only")
    navs = [name(n) for n in tags("nav")]
    if "" in navs or len(set(navs)) != len(navs):
        found.append("navigation landmarks not uniquely named")
    found += ["section without a name" for n in tags("section") if not name(n)]
    for table in tags("table"):
        region = table.parent
        if "table-scroll" not in region.classes() or region.attrs.get("role") != "region" or not name(region):
            found.append("table outside a named scrolling region")
        if not any(c.tag == "caption" and c.text() for c in table.walk()) and not name(region):
            found.append("table without a caption")
        if not any(c.tag == "thead" for c in table.walk()):
            found.append("table without a header row")
        found += ["header cell without scope" for c in table.walk() if c.tag == "th"
                  and c.attrs.get("scope") not in ("col", "row")]
    for meter in tags("meter"):
        row = next((a for a in meter.ancestors() if a.tag == "tr"), None)
        if meter.attrs.get("aria-hidden") != "true" or row is None or not MONEY.search(row.text()):
            found.append("chart bar without its written amount")
    stops = [n for n in tree.nodes if focusable(n)]
    first = stops[:len(views.ROUTES)]
    if len(first) != len(views.ROUTES) or any(not any(a.tag == "nav" and name(a) == "Dashboard pages"
                                                      for a in n.ancestors()) for n in first):
        found.append("page links are not first in the tab order")
    return found


def focus_selectors(css):
    """The selectors of every rule that draws a visible focus outline."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    return {s.strip() for selectors, rules in re.findall(r"([^{}]*)\{([^{}]*)\}", css)
            if re.search(r"outline:\s*[1-9]", rules) for s in selectors.split(",") if ":focus-visible" in s}


class EveryRouteServed(unittest.TestCase):
    def test_every_route_period_and_source_state_is_a_shown_page(self):
        got = pages()
        self.assertEqual({urlsplit(label.rsplit(" ", 1)[1]).path for label, _ in got}, set(views.ROUTES))
        for label, response in got:
            with self.subTest(page=label):
                self.assertEqual((response.status, response.outcome), (200, "shown"))

    def test_pages_work_by_keyboard_and_screen_reader_on_a_phone(self):
        for label, response in pages():
            with self.subTest(page=label):
                self.assertEqual(problems(response.body), [])

    def test_the_checker_finds_each_problem(self):
        page = ('<!doctype html><html lang="en"><head><meta name="viewport" content="width=device-width, '
                'initial-scale=1"><title>T</title></head><body><main><nav aria-label="Dashboard pages"><a href="./">'
                'Overview</a><a href="inventory">Inventory</a><a href="sales">Sales</a></nav><h1>T</h1>{}</main>'
                "</body></html>")
        self.assertEqual(problems(page.format("").encode()), [])
        bad = {
            "<div><p>x</div>": "</div> closes <p>",
            "<h3>x</h3>": "heading h1 then h3 skips a level",
            "<h1>again</h1>": "not one h1, first",
            '<p id="a"></p><p id="a"></p>': "duplicate id a",
            '<input id="q" name="q">': "input without a label",
            '<label for="nope">Find</label>': "for points to missing id nope",
            '<a href="sales" tabindex="2">x</a>': "focus stop that is not a named region",
            '<div class="table-scroll" role="region" tabindex="0"><p>x</p></div>':
                "focus stop that is not a named region",
            '<a href="javascript:void(0)">x</a>': "link without a page",
            '<a href="sales"><span></span></a>': "a without text",
            '<button onclick="go()">Go</button>': "script handler onclick",
            '<a href="sales" download>x</a>': "download attribute",
            '<span class="st st-out"></span>': "state told by colour only",
            "<section><p>x</p></section>": "section without a name",
            '<nav aria-label="Dashboard pages"><a href="./">x</a></nav>': "navigation landmarks not uniquely named",
            '<p><a href="sales" aria-current="page">x</a></p>': "aria-current outside navigation links",
            "<table><caption>c</caption><thead><tr><th>h</th></tr></thead></table>":
                "table outside a named scrolling region",
            '<div class="table-scroll" role="region" aria-label="r" tabindex="0"><table><caption>c</caption><tr>'
            '<th scope="row">h</th></tr></table></div>': "table without a header row",
            '<div class="table-scroll" role="region" aria-label="r" tabindex="0"><table><thead><tr><th>h</th></tr>'
            "</thead></table></div>": "header cell without scope",
            '<div class="table-scroll" role="region" aria-labelledby="c1" tabindex="0"><table><caption id="c1">'
            '</caption><thead><tr><th scope="col">h</th></tr></thead></table></div>': "table without a caption",
            '<table><tr><td><meter value="1" max="2"></meter></td></tr></table>':
                "chart bar without its written amount",
            '<img alt="">': "<img> element",
        }
        for fragment, finding in bad.items():
            with self.subTest(fragment=fragment):
                self.assertIn(finding, problems(page.format(fragment).encode()))
        self.assertIn("viewport missing or blocks zoom",
                      problems(page.format("").replace("initial-scale=1", "user-scalable=no").encode()))
        self.assertIn("page links are not first in the tab order",
                      problems(page.format("").replace("<nav", '<a href="sales">Skip</a><nav').encode()))

    def test_every_focus_stop_shows_focus_and_wide_tables_scroll_on_a_phone(self):
        selectors = focus_selectors(views.CSS)
        self.assertIsNone(re.search(r"outline:\s*(none|0)\b", views.CSS))
        kinds = set()
        for _, response in pages():
            for node in Tree(response.body).nodes:
                if focusable(node):
                    kinds.add((node.tag, tuple(node.classes()) if "tabindex" in node.attrs else ()))
        self.assertTrue({tag for tag, _ in kinds} >= {"a", "input", "select", "button", "div"})
        for tag, classes in sorted(kinds):
            with self.subTest(tag=tag, classes=classes):
                self.assertTrue(f"{tag}:focus-visible" in selectors
                                or any(f".{c}:focus-visible" in selectors for c in classes))
        self.assertRegex(views.CSS, r"\.table-scroll \{ overflow-x: auto;")
        self.assertEqual(focus_selectors("a:focus-visible { outline: 0; } b:focus-visible { outline: 3px solid; }"),
                         {"b:focus-visible"})


class NothingFromElsewhere(unittest.TestCase):
    def test_rendering_every_page_opens_no_socket_or_process(self):
        calls = []

        def refuse(what):
            def refused(*args, **kwargs):
                calls.append(what)
                raise OSError(f"{what} refused in this test")
            return refused

        with ExitStack() as stack:
            for owner, attr in ((socket.socket, "connect"), (socket.socket, "connect_ex"),
                                (socket, "create_connection"),
                                (socket, "getaddrinfo"), (subprocess, "Popen"), (os, "system")):
                stack.enter_context(mock.patch.object(owner, attr, refuse(attr)))
            statuses = {response.status for _, response in served()}
            with self.assertRaises(OSError):   # the trap itself works
                socket.create_connection(("127.0.0.1", 9))
        self.assertEqual(calls, ["create_connection"])
        self.assertEqual(statuses, {200})

    def test_the_package_ships_only_code_templates_and_one_local_stylesheet(self):
        package = REPO_ROOT / "hass" / "owner_dashboard"
        files = sorted(p for p in package.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        self.assertTrue(files)
        for path in files:
            with self.subTest(file=str(path.relative_to(REPO_ROOT))):
                self.assertIn(path.suffix, (".py", ".html", ".css"))
                if path.suffix != ".py":
                    text = path.read_text(encoding="utf-8").lower()
                    for outside in ("http:", "https:", "//", "url(", "@import", "@font-face", "<script", "<link"):
                        self.assertNotIn(outside, text)


class LinksLeadToPages(unittest.TestCase):
    MOUNTS = ("http://127.0.0.1:8080/", "http://127.0.0.1:8080/owner/shop-dashboard/")

    @staticmethod
    def links(body, url):
        """Every URL a page offers: its links, and each GET form submitted as it stands."""
        tree = Tree(body)
        found = [urljoin(url, n.attrs["href"]) for n in tree.nodes if n.tag == "a"]
        for form in (n for n in tree.nodes if n.tag == "form"):
            fields = []
            for field in form.walk():
                if field.tag == "input" and field.attrs.get("name"):
                    fields.append((field.attrs["name"], field.attrs.get("value", "")))
                elif field.tag == "select":
                    options = [o for o in field.walk() if o.tag == "option"]
                    chosen = [o for o in options if "selected" in o.attrs] or options[:1]
                    fields.append((field.attrs["name"], chosen[0].attrs.get("value", "")))
            found.append(urljoin(url, "?" + urlencode(fields)))
        return found

    def crawl(self, mount, sources, now):
        base = urlsplit(mount).path
        seen, todo, paths = set(), [mount + "?period=week"], set()
        while todo:
            url = todo.pop()
            if url in seen:
                continue
            seen.add(url)
            parts = urlsplit(url)
            self.assertTrue(url.startswith(mount) and parts.path.startswith(base), url)
            query = parse_qsl(parts.query, keep_blank_values=True)
            self.assertEqual(len([v for k, v in query if k == "period"]), 1, url)
            path = "/" + parts.path[len(base):]
            paths.add(path)
            response = get(path, query, sources, now)
            self.assertEqual(response.status, 200, url)
            todo.extend(self.links(response.body, url))
        self.assertEqual(paths, set(views.ROUTES))
        return seen

    def test_every_link_and_form_leads_to_a_shown_page_under_any_mount(self):
        with scenarios() as cases:
            for name, sources, now in cases:
                for mount in self.MOUNTS:
                    with self.subTest(scenario=name, mount=mount):
                        seen = self.crawl(mount, sources, now)
                        self.assertGreaterEqual(len(seen), len(views.ROUTES) * len(periods.KEYS))
        # The crawl's own check: a root-absolute link escapes the mount.
        with self.assertRaises(AssertionError):
            with mock.patch.object(views, "_PAGES", (("/", "Overview", "/"),) + views._PAGES[1:]):
                self.crawl(self.MOUNTS[1], {}, LATER)


class Served(BaseHTTPRequestHandler):
    """A test-only loopback host for views.handle (the dashboard is mounted nowhere else)."""
    protocol_version = "HTTP/1.1"

    def answer(self):
        parts = urlsplit(self.path)
        response = views.handle(views.Request(self.command, parts.path,
                                              tuple(parse_qsl(parts.query, keep_blank_values=True))),
                                now=LATER, config=ON, sign_in=self.server.sign_in, sources=self.server.sources)
        self.send_response(response.status)
        for header, value in response.headers:
            self.send_header(header, value)
        self.send_header("Content-Length", str(len(response.body)))
        self.end_headers()
        self.wfile.write(response.body)

    do_GET = do_HEAD = do_POST = answer

    def log_message(self, *args):   # no request lines in the test output
        pass


class OverRealHttp(unittest.TestCase):
    def test_one_kept_alive_connection_through_pages_head_refusal_and_sign_out(self):
        with till_state((NOW, MANY)) as state:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Served)
            server.sign_in, server.sources = SignIn(), {"till": views.TillSource(state, IDENTITY)}
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            self.addCleanup(conn.close)

            def fetch(method, target):
                conn.request(method, target)
                reply = conn.getresponse()
                return reply.status, reply.getheaders(), reply.read()

            status, headers, body = fetch("GET", "/?period=week")
            direct = get("/", (("period", "week"),), server.sources, LATER)
            self.assertEqual((status, body), (200, direct.body))
            self.assertLessEqual(set(views.PRIVATE_HEADERS), set(headers))
            for method, target in (("HEAD", "/sales?period=week"), ("HEAD", "/nope"), ("HEAD", "/?period=zz")):
                with self.subTest(method=method, target=target):
                    self.assertEqual(fetch(method, target)[2], b"")
            blank_form = "/inventory?" + urlencode([("period", "week")] + [(k, "") for k in ("q", "category", "stock",
                                                                                              "visibility", "sort",
                                                                                              "order")])
            self.assertEqual(fetch("GET", blank_form)[0], 200)
            status, headers, _ = fetch("POST", "/")
            self.assertEqual((status, dict(headers)["Allow"]), (405, "GET, HEAD"))
            server.sign_in.session = None                       # signed out: the same connection sees no page
            status, headers, body = fetch("GET", "/?period=week")
            self.assertEqual((status, body), (403, views.DENIED.body))
            self.assertLessEqual(set(views.DENIED.headers), set(headers))
            self.assertEqual(fetch("HEAD", "/inventory")[0::2], (403, b""))
            self.assertEqual(fetch("GET", "/sales")[0::2], (403, views.DENIED.body))


class WarmPeriodSwitches(unittest.TestCase):
    def test_twenty_warm_period_switches_on_each_route_within_two_seconds(self):
        # V07 for every route: at least 19 of 20 warm loads within 2 s, switching period on each load, on a 300-item
        # till with a qualified sales source.
        rows = [item(f"FX-W{i:03d}", f"Fixture Warm {i:03d}", str(i % 11), categories=(f"Cat {i % 6}",))
                for i in range(300)]
        with till_state(*sales_page.pulls(extra=rows)) as state:
            sources = {"till": views.TillSource(state, IDENTITY), "sales": sales_page.Sales(figures.qualified())}
            for path in sorted(views.ROUTES):
                get(path, (("period", "month"),), sources, figures.NOW)
                times = []
                for i in range(20):
                    start = time.perf_counter()
                    response = get(path, (("period", periods.KEYS[i % len(periods.KEYS)]),), sources, figures.NOW)
                    times.append(time.perf_counter() - start)
                    self.assertEqual(response.status, 200)
                with self.subTest(path=path):
                    self.assertGreaterEqual(sum(t < 2.0 for t in times), 19)


if __name__ == "__main__":
    unittest.main()
