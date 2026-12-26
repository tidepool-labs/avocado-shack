"""AGE-596 V01 and V07. Test real private pages with the route, source and period combinations.

A root-relative link can leave /admin/, a script can bypass a chart's text alternative and an
unnamed table or a hidden focus ring can make a phone user miss a subtotal. Render with and
without trusted sources. All records below are invented. Browser timing is an offline release
check and is independent of CI worker speed.
"""
import os
import re
import socket
import subprocess
import unittest
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from functools import lru_cache
from html.parser import HTMLParser
from unittest import mock
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from hass.clover import cache
from hass.content_model import REPO_ROOT
from hass.owner_dashboard import periods, views
from hass.owner_dashboard.access import Session
from hass.tests import test_owner_dashboard_margin as costs
from hass.tests import test_owner_dashboard_sales_figures as figures
from hass.tests.owner_dashboard_fixtures import IDENTITY, every_status_rows, item, till_state
from hass.tests.test_owner_dashboard_sales_page import NOW, ON

MONEY = re.compile(r"\$\d[\d,]*\.\d\d")
VOID = frozenset("area base br col embed hr img input link meta source track wbr".split())
# 70 till items (two pages), every count status, categories and a shared name.
MANY = every_status_rows() + [item(f"FX-M{i:03d}", f"Fixture Many {i:03d}", str(i % 9), categories=(f"Cat {i % 4}",))
                              for i in range(60)]
INVENTORY_VIEWS = ((("q", "fixture many 01"),), (("stock", "low"), ("visibility", "visible")), (("page", "2"),),
                   (("sort", "count"), ("order", "desc")), (("category", "Pantry"),))


class Owner:
    def verify(self, request):
        return Session("fixture-reader", NOW + timedelta(days=7))


def get(path, query, sources, now):
    sources = dict(sources)
    if state := sources.pop("state", None):
        sources["till"] = views.ConsoleTillSource(state, IDENTITY, history=path in ("/item", "/sells"))
    return views.handle(views.Request("GET", path, tuple(query)), now=now, config=ON, sign_in=Owner(), sources=sources)


@contextmanager
def scenarios():
    earlier = NOW - timedelta(hours=1)
    prior = [dict(r, stock="12") if r["stock"] is not None else r for r in MANY]
    with till_state((earlier, prior), (NOW, MANY)) as state:
        # Only the console's private copy exists. A page using the original cache would lose the items.
        copy = cache.console_path(state)
        copy.parent.mkdir(mode=0o700)
        cache.path_for(state).rename(copy)
        till = {"state": state}
        reports = dict(till, sales=mock.Mock(projection=figures.qualified), costs=mock.Mock(book=costs.book))
        yield (("counts", till, NOW + timedelta(minutes=1)),
               ("withheld", till, NOW + timedelta(days=3)),
               ("reports", reports, NOW + timedelta(minutes=1)),
               ("no sources", {}, NOW))


def requests(sources):
    for key in periods.KEYS:
        for path in sorted(views.ROUTES):
            if path == "/item" and not sources:
                continue
            extra = (("key", "FX-FIVE"),) if path == "/item" else ()
            yield path, (("period", key),) + extra
        for name in ("sales", "margin"):
            yield "/sells", (("period", key), ("view", name))
    for extra in INVENTORY_VIEWS:
        yield "/inventory", (("period", "week"),) + extra


def served():
    """(label, Response) for every route, period and inventory view in every scenario."""
    with scenarios() as cases:
        return [(f"{name} {path}?{urlencode(query)}", get(path, query, sources, now))
                for name, sources, now in cases for path, query in requests(sources)]


pages = lru_cache(maxsize=1)(served)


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
    return ((node.tag == "a" and "href" in node.attrs) or node.tag in ("button", "select", "textarea", "summary")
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
        if node.tag in ("a", "button", "summary") and not node.text():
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
    first = stops[:4]
    if len(first) != 4 or any(not any(a.tag == "nav" and name(a) == "Dashboard pages"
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
                'Overview</a><a href="inventory">Inventory</a><a href="sells">Sales</a><a href="account">Account</a></nav><h1>T</h1>{}</main>'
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
        self.assertTrue({tag for tag, _ in kinds} >= {"a", "input", "select", "button", "div", "summary"})
        for tag, classes in sorted(kinds):
            with self.subTest(tag=tag, classes=classes):
                self.assertTrue(f"{tag}:focus-visible" in selectors
                                or any(f".{c}:focus-visible" in selectors for c in classes))
        self.assertRegex(views.CSS, r"\.table-scroll \{ overflow-x: auto;")
        self.assertEqual(focus_selectors("a:focus-visible { outline: 0; } b:focus-visible { outline: 3px solid; }"),
                         {"b:focus-visible"})


class NothingFromElsewhere(unittest.TestCase):
    def test_rendering_every_page_opens_no_socket_or_process(self):
        with ExitStack() as stack:
            for owner, attr in ((socket.socket, "connect"), (socket.socket, "connect_ex"),
                                (socket, "create_connection"), (socket, "getaddrinfo"),
                                (subprocess, "Popen"), (os, "system")):
                trap = stack.enter_context(mock.patch.object(owner, attr, side_effect=AssertionError(attr)))
                stack.callback(trap.assert_not_called)
            self.assertEqual({response.status for _, response in served()}, {200})

    def test_the_package_ships_only_code_templates_and_known_local_assets(self):
        package = REPO_ROOT / "hass" / "owner_dashboard"
        files = sorted(p for p in package.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        self.assertTrue(files)
        for path in files:
            with self.subTest(file=str(path.relative_to(REPO_ROOT))):
                if path.suffix == ".js":
                    self.assertIn(path.name, ("link.js", "passkey.js", "private-page.js"))
                    continue
                self.assertIn(path.suffix, (".py", ".html", ".css"))
                if path.suffix != ".py":
                    text = path.read_text(encoding="utf-8").lower()
                    for outside in ("http:", "https:", "//", "url(", "@import", "@font-face", "<script", "<link"):
                        self.assertNotIn(outside, text)


class LinksLeadToPages(unittest.TestCase):
    MOUNTS = ("http://127.0.0.1:8080/", "http://127.0.0.1:8080/admin/")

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

    def test_links_and_forms_stay_in_the_console_and_keep_the_period(self):
        for label, response in pages():
            target = label.rsplit(" ", 1)[1]
            for mount in self.MOUNTS:
                base = urlsplit(mount).path
                for url in self.links(response.body, mount + target[1:]):
                    parts = urlsplit(url)
                    self.assertTrue(url.startswith(mount) and parts.path.startswith(base), url)
                    path = "/" + parts.path[len(base):]
                    if path == "/account":
                        self.assertFalse(parts.query)
                        continue
                    pairs = parse_qsl(parts.query, keep_blank_values=True)
                    self.assertIn(path, views.ROUTES)
                    self.assertEqual(len(dict(pairs)), len(pairs))
                    self.assertTrue(dict(pairs).keys() <= views.ROUTES[path][1])
                    self.assertIn(dict(pairs).get("period"), periods.KEYS)
                    if path == "/item":
                        self.assertTrue(dict(pairs).get("key"))

    def test_every_offered_item_and_filter_opens_an_actual_page(self):
        mount = self.MOUNTS[1]
        with scenarios() as cases:
            _, sources, now = cases[0]
            targets = set()
            for path, query in requests(sources):
                if dict(query)["period"] == "week":
                    body = get(path, query, sources, now).body
                    targets.update(self.links(body, mount + path[1:]))
            for target in sorted(targets):
                parts = urlsplit(target)
                path = "/" + parts.path[len(urlsplit(mount).path):]
                if path != "/account":
                    query = parse_qsl(parts.query, keep_blank_values=True)
                    self.assertEqual(get(path, query, sources, now).status, 200, target)


if __name__ == "__main__":
    unittest.main()
