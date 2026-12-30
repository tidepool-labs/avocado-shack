"""A change from the chat on a website with the public shelf: which files it may touch, through the real release pipeline."""
import json
import shutil
import tempfile
from datetime import date
from pathlib import Path
from unittest import mock

from hass import live_policy, publish_live as p, shelf, sitegen
from hass.content_model import REPO_ROOT, load_and_validate
from hass.ops import Op, Touched, load_registry
from hass.tests import test_publish_live as pl
from hass.tests.test_editor import _req, git

FOOD, OTHER = "photo-product-016", "photo-product-017"


class ShelfReleaseTests(pl.ReleaseCase):
    """The fixture site is built by sitegen from the writer's commit, as on the live host. Only the writer's own checks are left out."""

    locals().update(dict.fromkeys(name for name in dir(pl.ReleaseCase) if name.startswith("test_")))  # those ran in their own module

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        work = tempfile.TemporaryDirectory(prefix="hass-shelf-")
        cls.addClassCleanup(work.cleanup)
        cls.source = Path(work.name).resolve()
        shutil.copytree(REPO_ROOT / "storefront-mockup", cls.source / "storefront-mockup")
        shutil.copytree(REPO_ROOT / "hass/templates", cls.source / "hass/templates")
        site, home = cls.source / "storefront-mockup", cls.source / "hass/templates/home"
        for rel in sitegen.SHELF_ASSETS:
            (site / rel).parent.mkdir(parents=True, exist_ok=True)
            (site / rel).write_bytes(b"shelf fixture")
        (home.parent / shelf.ITEM).write_text('<html><head><meta charset="utf-8"><title>[[item.title]]</title></head><body>'
                                              '{{front.bannerHtml}}[[item.stage]]<h1>[[item.title]]</h1><p>[[item.description]]</p>'
                                              '[[item.maker]]{{store.addressLine}}</body></html>', encoding="utf-8")
        (home.parent / "index.html").write_text(
            '<html><head><meta charset="utf-8"><title>Shop</title></head><body>{{store.heroImageHtml}}{{store.hoursStatusHtml}}'
            "<!-- shelf food --><!-- shelf produce --><!-- makers --></body></html>", encoding="utf-8")

    def open(self):
        live = super().open()
        live.registry = load_registry()
        return live

    def fixture_build(self, commit, today, cid, label, checks=False, writes=None):
        with tempfile.TemporaryDirectory() as folder:
            for name in ("store", "products", "makers", "community"):
                rel = f"hass/content/{name}.json"
                (Path(folder) / f"{name}.json").write_bytes((writes or {}).get(rel) or git(self.repo.wt, "show", f"{commit}:{rel}").encode())
            content = load_and_validate(Path(folder), self.source / "storefront-mockup")
        return sitegen.publish_files(content, self.source, today=date.fromisoformat(today))

    def rows(self, name="products", commit="HEAD"):
        data = json.loads(git(self.repo.wt, "show", f"{commit}:hass/content/{name}.json"))
        return data["makers"] if name == "makers" else data[name] if name in data else data

    def food(self, key=FOOD):
        return next(row for row in self.rows() if row["id"] == key)

    def page(self, row):
        return shelf.address(row).lstrip("/") + "index.html"

    def cuts(self, row):
        data = (self.source / "storefront-mockup" / row["image"]).read_bytes()
        return {f"assets/shelf/{p.sha(data)[:16]}-{width}.webp" for width in (shelf.ON_SHELF, shelf.ALONE)}

    def cut(self, row):
        """Give the picture its two cuts, as the writer's release does, and publish them."""
        for rel in self.cuts(row):
            target = self.source / "storefront-mockup" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(rel.encode())
            self.addCleanup(target.unlink)
        p.sitegen.write_files(self.fixture_build(self.repo.head(), self.live.day(), "seed", "base"), self.site)
        git(self.site, "add", "-A"); git(self.site, "commit", "-q", "-m", "cuts"); git(self.site, "push", "-q", "origin", "main")
        self.anchor()

    def anchor(self):
        p.journal.atomic(self.hostdir / "publish.json", dict(anchor_site_commit=git(self.site, "rev-parse", "HEAD"),
            anchor_build_today=self.live.day(), anchor_seq=0, anchor_at=self.now.isoformat()))

    def send(self, op, **args): return self.release((op, args))

    def release(self, *ops):
        """One owner change through apply, pipeline and the live check. Returns (state, changed files, removed files)."""
        draft = p.editor.prepare(_req(*ops), state=str(self.repo.state), registry=self.live.registry)
        self.assertEqual(draft["result"], "ok", draft)
        entries = len(self.live.books.journals())
        self.apply(draft["draft"]); self.settle()
        self.assertEqual(len(self.live.books.journals()), entries + 1, "the change never became a release")
        self.now += p.timedelta(seconds=61)
        entry = self.entry()
        return entry["state"], set(entry.get("manifest") or ()), set(entry.get("removed") or ())

    def put(self, change):
        """A change no owner operation makes here in one step (a new food, another picture, a hike idea); only the release is on trial."""
        self.live.registry = {**self.live.registry, "test.put": Op("test.put", {}, lambda content, args, ctx: change(content))}
        with mock.patch.object(live_policy, "check", return_value=[]):
            return self.send("test.put")

    def test_a_food_changes_its_own_page_and_leaves_with_its_pictures_and_comes_back(self):
        row = self.food()
        self.cut(row)
        self.assertEqual(self.send("product.edit", id=FOOD, description="Sweet navel oranges."), ("live", {self.page(row), "catalog-products.js"}, set()))
        lists = {"index.html", "catalog-products.js", "wares.js", "sitemap.xml"}
        state, changed, removed = self.send("product.hide", id=FOOD)
        self.assertEqual((state, changed, removed), ("live", lists, {self.page(row), row["image"], *self.cuts(row)}))
        state, changed, gone = self.send("product.restore", id=FOOD)
        self.assertEqual((state, changed, gone), ("live", lists | removed, set()))

    def test_an_undo_brings_the_page_back(self):
        row = self.food()
        self.send("product.hide", id=FOOD)
        state, changed, removed = self.send("history.revert", changeId=self.entry()["change_id"])
        self.assertEqual((state, removed), ("live", set()))
        self.assertIn(self.page(row), changed)

    def test_a_new_food_and_another_picture_bring_their_own_files(self):
        before, image = self.food(OTHER), self.food("photo-product-019")["image"]
        self.cut(before)
        row = {**self.food(), "id": "photo-product-899", "name": "Fixture oranges"}

        def add(content):
            content.products.append(row)
            return [Touched("products", row["id"], None, dict(row))]
        state, changed, removed = self.put(add)
        self.assertEqual((state, removed), ("live", set()))
        self.assertEqual(changed, {"index.html", "catalog-products.js", "wares.js", "sitemap.xml", self.page(row)})

        def picture(content):
            target = next(r for r in content.products if r["id"] == OTHER)
            target["image"] = image
            return [Touched("products", OTHER, before, dict(target))]
        state, changed, removed = self.put(picture)
        self.assertEqual((state, removed), ("live", {before["image"], *self.cuts(before)}))
        self.assertEqual(changed, {"index.html", "catalog-products.js", "wares.js", self.page(before)})

    def test_the_hours_reach_the_list_and_a_hike_idea_its_page(self):
        self.assertEqual(self.send("store.set_hours", hours=["Monday–Saturday 9am–6pm", "Closed Sunday"]), ("live", {"index.html", "wares.js"}, set()))

        def idea(content):
            row = content.community["routeIdeas"][0]
            before = dict(row)
            row["title"] += " again"
            return [Touched("routeIdeas", row["id"], before, dict(row))]
        state, changed, removed = self.put(idea)
        self.assertEqual((state, removed), ("live", set()))
        self.assertLessEqual(changed, {"index.html", "hike/index.html", "community.json"})

    def test_a_maker_changes_the_pages_of_its_foods_while_the_live_check_can_read_them_all(self):
        foods = {}
        for row in self.rows():
            if row.get("producerKey") and (self.site / self.page(row)).is_file():
                foods.setdefault(row["producerKey"], []).append(self.page(row))
        few = next(key for key, pages in foods.items() if len(pages) in (2, 3, 4, 5))
        self.assertEqual(self.send("maker.edit", key=few, story="A small family kitchen near the coast."), ("live", {"producers.js", *foods[few]}, set()))
        many = max(foods, key=lambda key: len(foods[key]))
        with mock.patch.object(p, "PROOF_FILES", len(foods[many])):  # its pages and producers.js are one more than that
            self.stopped("maker.edit", key=many, story="Another fixture story.")
            with mock.patch.object(p.LiveEditor, "stop_reason", return_value=None):  # pipeline counts for itself
                pushes = self.push_calls
                self.assertEqual(self.send("maker.edit", key=many, story="Another fixture story.")[0], "not-published")
                self.assertEqual(self.push_calls, pushes)

    def stopped(self, *ops, words="many pages at once", **args):
        """Refused in plain words before anything is saved, so the next change can go."""
        ops = ops if args == {} else ((ops[0], args),)
        draft = p.editor.prepare(_req(*ops), state=str(self.repo.state), registry=self.live.registry)["draft"]
        writer, entries = self.repo.head(), len(self.live.books.journals())
        out = self.apply(draft)
        self.assertEqual((out["result"], self.repo.head(), len(self.live.books.journals())), ("refused", writer, entries), out)
        self.assertIn(words, out["reason"])

    def test_a_banner_on_every_page_is_stopped_before_it_is_saved_and_blocks_nothing(self):
        day = sitegen.shop_today().isoformat()
        self.stopped("store.set_banner", text="Avocado week", start=day, end=day)
        self.assertEqual(self.send("product.edit", id=FOOD, description="Sweet navel oranges.")[0], "live")

    def test_a_change_the_website_does_not_show_is_stopped_before_it_is_saved_and_blocks_nothing(self):
        def sold_out(content, args, ctx):
            row = next(r for r in content.products if r["id"] == FOOD)
            before = dict(row)
            row["available"] = "no"
            return [Touched("products", FOOD, before, dict(row))]
        self.live.registry = {**self.live.registry, "test.put": Op("test.put", {}, sold_out)}
        with mock.patch.object(live_policy, "check", return_value=[]):
            self.stopped(("test.put", {}), words="the website does not show that")
        self.assertEqual(self.send("product.edit", id=FOOD, description="Sweet navel oranges.")[0], "live")

    def test_several_foods_leave_and_come_back_together_only_while_the_live_check_can_prove_it(self):
        both = [("product.hide", {"id": key}) for key in (FOOD, OTHER)]  # two pages and two pictures
        with mock.patch.object(p, "PROOF_FILES", 3):
            self.stopped(*both)
        with mock.patch.object(p, "PROOF_FILES", 4):
            self.assertEqual(self.release(*both)[::2], ("live", {f for key in (FOOD, OTHER) for f in (self.page(self.food(key)), self.food(key)["image"])}))
        back = [("product.restore", {"id": key}) for key in (FOOD, OTHER)]  # the same four files and four lists
        with mock.patch.object(p, "PROOF_FILES", 7):
            self.stopped(*back)
        with mock.patch.object(p, "PROOF_FILES", 8):
            self.assertEqual(self.release(*back)[0], "live")

    def test_several_new_pictures_go_out_only_while_the_live_check_can_prove_every_old_one_gone(self):
        rows, image = [self.food(FOOD), self.food(OTHER)], self.food("photo-product-019")["image"]
        for row in rows:
            self.cut(row)

        def pictures(content):
            for row in rows:
                next(r for r in content.products if r["id"] == row["id"])["image"] = image
            return [Touched("products", row["id"], row, {**row, "image": image}) for row in rows]
        self.live.registry = {**self.live.registry, "test.put": Op("test.put", {}, lambda content, args, ctx: pictures(content))}
        with mock.patch.object(live_policy, "check", return_value=[]):
            with mock.patch.object(p, "PROOF_FILES", 5):  # two old pictures with two cuts each
                self.stopped(("test.put", {}))
            with mock.patch.object(p, "PROOF_FILES", 6):
                self.assertEqual(self.release(("test.put", {}))[::2], ("live", {f for row in rows for f in (row["image"], *self.cuts(row))}))

    def refuse(self, path):
        """A change of one food whose build also changes `path` is not published."""
        real = self.live.build
        self.live.build = lambda commit, *a, **kw: {**(files := real(commit, *a, **kw)), path: files.get(path, b"") + repr((commit, sorted(kw.get("writes") or ()))).encode()}
        p.sitegen.write_files(self.live.build(self.repo.head(), self.live.day(), "seed", "base"), self.site)
        git(self.site, "add", "-A"); git(self.site, "commit", "-q", "-m", "seed"); git(self.site, "push", "-q", "origin", "main")
        self.anchor()
        self.stopped("product.edit", words="more of the website than it should", id=FOOD, description="Sweet navel oranges.")
        with mock.patch.object(p.LiveEditor, "stop_reason", return_value=None):
            pushes = self.push_calls
            self.assertEqual(self.send("product.edit", id=FOOD, description="Sweet navel oranges.")[0], "not-published")
            self.assertEqual(self.push_calls, pushes)

    def test_the_page_of_another_food_may_not_ride_along(self): self.refuse(self.page(self.food(OTHER)))

    def test_the_picture_of_another_food_may_not_ride_along(self): self.refuse("assets/shelf/0123456789abcdef-480.webp")

    def test_a_file_of_the_whole_site_may_not_ride_along(self): self.refuse("robots.txt")
