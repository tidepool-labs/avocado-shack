"""Pictures for a photo drop: the first good photo of a product wins, a product without one is listed with the reason, nothing is made twice.

No model file needed: the renderer is replaced. Needs the picture packages, like test_product_render.py."""
import fcntl
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import from_intake as fi  # noqa: E402
import render  # noqa: E402

ST = render.load_style()


def product(*photos, first=None, name="Preserves <b>", **kw):
    return {"photos": list(photos), "verdict": "not on the till", "draft": {"name": name, "maker": "Smith & Co", "maker_known": False, "size": "10 oz", "photo": first or photos[0], "check": ["Organic"]}, **kw}


class FromIntake(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.inbox, self.out = self.dir / "in", self.dir / "out"
        self.inbox.mkdir()
        self.asked = []
        b = io.BytesIO()
        Image.new("RGBA", (40, 40), (200, 30, 30, 255)).save(b, "WEBP")
        self.webp = b.getvalue()

    def photos(self, **said):
        for name, words in said.items():
            (self.inbox / f"{name}.jpg").write_bytes(words.encode())

    def render(self, data, st, model, cache=None):
        words = data.decode()
        self.asked.append(words)
        if words.startswith("held"):
            raise render.Held("too small")
        fails = ["the goods are cut off by the photo"] if words.startswith("bad") else []
        return self.webp, {"style": st["version"], "photo_sha256": render.sha(data), "picture_sha256": render.sha(self.webp), "fails": fails, "background": "busy" if "busy" in words else "plain"}

    def run_all(self, *products):
        # A fresh intake binds the bytes of each view. An explicit map replays a saved report.
        products = json.loads(json.dumps(products))
        for item in products:
            if item.get("draft") and "photo_sha256" not in item["draft"]:
                item["draft"]["photo_sha256"] = {n: render.sha((self.inbox / n).read_bytes()) for n in item["photos"]
                                                if Path(n).name == n and (self.inbox / n).is_file()}
        (self.dir / "report.json").write_text(json.dumps({"products": list(products), "unusable": []}))
        return self.run_report()

    def run_report(self, *, model=b"m", style=None):
        if model is None:
            (self.dir / "model").unlink(missing_ok=True)
        else:
            (self.dir / "model").write_bytes(model)
        args = ["--report", self.dir / "report.json", "--inbox", self.inbox, "--out", self.out, "--page", self.dir / "p.html", "--model", self.dir / "model"]
        if style is not None:
            args += ["--style", style]
        with mock.patch.object(fi.matte, "MODEL_SHA", render.sha(b"m")), mock.patch.object(render, "render", self.render), mock.patch("builtins.print"):
            code = fi.main([str(a) for a in args])
        return code, (self.dir / "p.html").read_text(), sorted(p.name for p in self.out.glob("*.webp"))

    def test_the_front_comes_first_and_the_first_good_photo_wins(self):
        self.photos(a="held a", b="good b", c="good c")
        code, page, made = self.run_all(product("a.jpg", "b.jpg", "c.jpg", first="a.jpg"))
        self.assertEqual((code, self.asked, len(made)), (0, ["held a", "good b"], 1))
        self.assertIn("Picture from b.jpg", page)
        self.assertIn("a.jpg: too small", page)

    def test_screenshot_names_hold_even_when_the_same_bytes_have_a_saved_picture(self):
        capture = "Screenshot_20261226-0930"
        self.photos(a="good panel", b="good pack", **{capture: "good panel"})
        code, _, made = self.run_all(product("a.jpg"))
        self.assertEqual((code, len(made)), (0, 1))
        self.asked.clear()
        code, page, made = self.run_all(product(capture + ".jpg"))
        self.assertEqual((code, len(made), self.asked), (1, 0, []))
        self.assertIn("screenshot", page)
        code, page, made = self.run_all(product(capture + ".jpg", "b.jpg"))
        self.assertEqual((code, len(made), self.asked), (0, 1, ["good pack"]))
        self.assertIn("screenshot", page)
        self.assertIn("Picture from b.jpg", page)

    def test_a_failed_label_never_falls_through_to_the_code_panel(self):
        self.photos(a="good barcode", b="held label", c="good label", d="good neighbour")
        jam = product("a.jpg", "b.jpg", "c.jpg", first="b.jpg")
        jam["draft"].update(picture_photos=["b.jpg", "c.jpg"], check_front=False)
        neighbour = product("d.jpg", name="Honey")
        neighbour["draft"].update(picture_photos=["d.jpg"], check_front=True)
        code, page, made = self.run_all(jam, neighbour)
        self.assertEqual((code, len(made), self.asked), (0, 2, ["held label", "good label", "good neighbour"]))
        self.assertIn("Picture from c.jpg", page)
        self.assertEqual(page.count("Check that the picture shows the front"), 1)
        jam["draft"]["photo_sha256"] = {"a.jpg": render.sha(b"good barcode"), "b.jpg": render.sha(b"held label"), "c.jpg": render.sha(b"good label")}
        self.photos(c="replacement product")
        self.asked.clear()
        code, page, made = self.run_all(jam, neighbour)
        self.assertEqual((code, len(made), self.asked), (1, 1, ["held label"]))
        self.assertIn("c.jpg: the photo changed", page)
        jam["draft"].pop("photo_sha256")
        self.photos(c="bad label")
        self.asked.clear()
        code, page, made = self.run_all(jam, neighbour)
        self.assertEqual((code, len(made), self.asked), (1, 1, ["held label", "bad label"]))
        for text in ("No picture yet", "b.jpg: too small", "c.jpg: the goods are cut off", "a.jpg: for identification only"):
            self.assertIn(text, page)

    def test_reordering_the_same_pair_keeps_the_picture(self):
        self.photos(a="good barcode", b="good label")
        jam = product("a.jpg", "b.jpg", first="b.jpg")
        jam["draft"].update(picture_photos=["b.jpg"], check_front=False)
        made = self.run_all(jam)[2]
        jam["photos"].reverse()
        self.assertEqual(self.run_all(jam)[2], made)
        self.assertEqual(self.asked, ["good label"])

    def test_a_broken_list_of_picture_views_does_not_replace_saved_work(self):
        self.photos(a="good old", b="good label", c="good other")
        saved = self.run_all(product("a.jpg"))[2]
        jam = product("b.jpg", "c.jpg")
        for views in ([], None, "b.jpg", ["c.jpg", "b.jpg"], ["b.jpg", "a.jpg"], ["b.jpg", "b.jpg"], ["b.jpg", {}]):
            with self.subTest(views=views):
                jam["draft"].update(picture_photos=views, check_front=False)
                code, page, made = self.run_all(jam)
                self.assertEqual((code, made, page.count("<article>")), (2, saved, 0))
        self.assertEqual(self.asked, ["good old"])

    def test_a_product_without_a_good_photo_is_listed_with_every_reason(self):
        self.photos(a="held a", b="bad b", c="good c")
        code, page, made = self.run_all(product("a.jpg", "b.jpg"), product("c.jpg", name="Honey"))
        self.assertEqual((code, len(made)), (1, 1))
        for words in ("No picture yet", "a.jpg: too small", "b.jpg: the goods are cut off", "2 drafts, 1 with a picture"):
            self.assertIn(words, page)

    def test_a_second_run_makes_only_what_is_new_or_changed(self):
        self.photos(a="good a", b="good b")
        both = product("a.jpg"), product("b.jpg", name="Honey")
        self.run_all(*both)
        self.run_all(*both)
        self.assertEqual(self.asked, ["good a", "good b"])
        next(self.out.glob("*honey*.webp")).write_bytes(b"damaged")
        self.photos(a="good a, taken again")
        self.run_all(*both)
        self.assertEqual(self.asked[2:], ["good a, taken again", "good b"])
        self.photos(a="bad now")                                      # its old picture must not stay behind
        self.assertEqual(len(self.run_all(*both)[2]), 1)

    def test_a_picture_goes_when_its_product_is_no_draft_of_this_report_any_more(self):
        self.photos(a="good a", b="good b", c="good c")
        jam, honey, figs = product("a.jpg"), product("b.jpg", name="Honey"), product("c.jpg", name="Figs")
        mine = lambda: sorted(p.name[:-12] for p in self.out.glob("*.json"))  # noqa: E731
        self.run_all(jam, honey, figs)
        self.assertEqual(len(mine()), 3)
        (self.out / "other.json").write_text('{"somebody": "else"}')
        renamed = product("b.jpg", name="Wildflower honey")
        _, _, made = self.run_all({**jam, "draft": None}, renamed)        # one is a question now, one has another name, one is gone
        self.assertEqual(made, [f"{fi.name_of(renamed)}.webp"])
        self.assertEqual(sorted(p.name for p in self.out.glob("*.json")), sorted([f"{fi.name_of(renamed)}.json", "other.json"]))
        _, page, made = self.run_all()
        self.assertEqual((made, "0 drafts" in page), ([], True))

    def test_report_after_interrupted_intake_is_not_a_current_draft(self):
        self.photos(a="good a")
        self.run_all(product("a.jpg", name="Marmalade"))
        progress = self.dir / "progress.json"
        report = self.dir / "report.json"
        original = report.read_bytes()
        written = {p.name: p.stat().st_mtime_ns for p in self.out.iterdir()}
        complete = {"state": "finished", "report_sha256": render.sha(original)}
        for bad in ('{', '[]', '{"state":"reading"}', '{"state":"finished"}',
                    json.dumps({**complete, "state": "reading"}), json.dumps({**complete, "report_sha256": "different"})):
            with self.subTest(progress=bad):
                progress.write_text(bad)
                code, page, _ = self.run_report()
                self.assertEqual(code, 2)
                self.assertNotIn("Marmalade", page)
                self.assertIn("intake report", page)
        for state in ("waiting", "finished"):
            progress.write_text(json.dumps({**complete, "state": state}))
            code, page, _ = self.run_report()
            self.assertEqual(code, 0)
            self.assertIn("Marmalade", page)
        # A different, even valid, report is not covered by the earlier completion.
        report.write_text('{"products":[]}')
        self.assertEqual(self.run_report()[0], 2)
        self.assertEqual({p.name: p.stat().st_mtime_ns for p in self.out.iterdir()}, written)
        self.assertEqual(self.asked, ["good a"])

    def test_busy_intake_does_not_publish_or_withdraw_an_old_report(self):
        self.photos(a="good a")
        self.run_all(product("a.jpg", name="Marmalade"))
        page = self.dir / "p.html"
        before = page.stat().st_mtime_ns
        with (self.dir / "run.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.run_report()[0], 75)
            self.assertEqual(before, page.stat().st_mtime_ns)
        # An intake work folder missing its progress is not a standalone export.
        self.assertEqual(self.run_report()[0], 2)
        self.assertNotIn("Marmalade", page.read_text())
        self.assertEqual(len(list(self.out.glob("*.webp"))), 1)

    def test_a_failed_intake_lock_open_cannot_validate_an_old_digest(self):
        self.photos(a="good a")
        self.run_all(product("a.jpg", name="Marmalade"))
        progress = {"state": "finished", "report_sha256": render.sha((self.dir / "report.json").read_bytes())}
        (self.dir / "progress.json").write_text(json.dumps(progress))
        lock = self.dir / "run.lock"
        lock.touch()
        real_open = os.open

        def readonly(path, flags, *args, **kw):
            if Path(path) == lock and flags & os.O_RDWR:
                raise PermissionError("read only")
            return real_open(path, flags, *args, **kw)

        self.asked.clear()
        with mock.patch.object(fi, "picture", side_effect=AssertionError("used the previous report")):
            with mock.patch.object(os, "open", readonly):
                self.assertEqual(self.run_report()[0], 2)
            lock.unlink()
            lock.symlink_to(self.dir / "report.json")
            self.assertEqual(self.run_report()[0], 2)
        self.assertEqual(len(list(self.out.glob("*.webp"))), 1)

    def test_one_run_at_a_time_for_a_folder_and_for_a_page(self):
        self.photos(a="good a")
        self.run_all(product("a.jpg"))
        state = lambda: [(p.name, p.stat().st_mtime_ns) for p in sorted([*self.out.iterdir(), self.dir / "p.html"])]  # noqa: E731
        before = state()
        other = self.dir / "other"
        other.mkdir()
        self.photos(a="bad now")                                          # this run would take the picture away and rewrite the page
        for out, page in ((self.out, other / "x.html"), (other, self.dir / "p.html")):
            with fi.only_run(out, page):
                self.assertEqual(self.run_all(product("a.jpg"))[0], 75)
            self.assertEqual(state(), before)
        self.assertEqual(self.asked, ["good a"])
        self.assertEqual(self.run_all(product("a.jpg"))[0], 1)            # free again

    def test_a_changed_check_makes_the_picture_again_and_a_busy_photo_asks_for_a_look(self):
        self.photos(a="good busy a")
        _, page, _ = self.run_all(product("a.jpg"))
        self.assertIn("look whether a part of the pack is missing", page)
        self.assertIn("look whether a part of the pack is missing", self.run_all(product("a.jpg"))[1])      # also when it was made earlier
        self.assertEqual(len(self.asked), 1)
        with mock.patch.object(fi, "rules", lambda style: "tighter"):
            self.run_all(product("a.jpg"))
        self.assertEqual(len(self.asked), 2)
        self.photos(a="good a")
        self.assertNotIn("look whether a part", self.run_all(product("a.jpg"))[1])

    def test_old_questions_and_replaced_views_cannot_stand_in_for_the_product(self):
        self.photos(a="good old", b="good spare", c="good other")
        first = product("a.jpg", "b.jpg")
        first["draft"]["photo_sha256"] = {"a.jpg": render.sha(b"good old"), "b.jpg": render.sha(b"good spare")}
        self.run_all(first)
        self.photos(a="different product")
        pending = {**product("c.jpg", name="Honey"), "verdict": "ask"}
        code, page, made = self.run_all(first, pending)
        self.assertEqual((code, self.asked, len(made)), (0, ["good old", "good spare"], 1))
        self.assertIn("a.jpg: the photo changed", page)
        self.assertIn("Picture from b.jpg", page)
        first["draft"]["photo_sha256"] = {}
        code, page, made = self.run_all(first)
        self.assertEqual((code, made), (1, []))
        self.assertIn("read the photos again", page)

    def test_bad_picture_note_is_never_a_pass_or_a_batch_failure(self):
        self.photos(a="good a", b="good b")
        jam, honey = product("a.jpg"), product("b.jpg", name="Honey")
        self.run_all(jam)
        note = self.out / (fi.name_of(jam) + ".json")
        note.write_text("{")
        foreign = self.out / "foreign.json"
        foreign.write_text("{")
        self.assertEqual(self.run_all(jam, honey)[0], 0)
        self.assertEqual(self.asked, ["good a", "good a", "good b"])
        current = json.loads(note.read_text())
        note.write_text(json.dumps({**current, "result": "fail", "fails": ["changed print"]}))
        self.assertEqual(self.run_all(jam, honey)[0], 0)
        self.assertEqual(self.asked[-2:], ["good b", "good a"])
        self.assertEqual(foreign.read_text(), "{")

    def test_saved_picture_needs_a_known_background_to_skip_checks(self):
        self.photos(a="good busy a", b="good b")
        jam, honey = product("a.jpg", name="Jam"), product("b.jpg", name="Honey")
        code, page, made = self.run_all(jam, honey)
        self.assertEqual((code, len(made), self.asked), (0, 2, ["good busy a", "good b"]))
        _, busy_card, plain_card = page.split("<article>")
        warning = "look whether a part of the pack is missing"
        self.assertIn(warning, busy_card)
        self.assertNotIn(warning, plain_card)

        saved = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.out.iterdir()}
        self.asked.clear()
        self.assertEqual(self.run_report(), (0, page, made))
        self.assertEqual(self.asked, [])
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.out.iterdir()}, saved)

        note = self.out / f"{fi.name_of(jam)}.json"
        original = json.loads(saved[note][0])
        missing = {k: v for k, v in original.items() if k != "background"}
        for damaged in (missing, *({**original, "background": value} for value in (None, "unknown", ["busy"]))):
            with self.subTest(background=damaged.get("background", "missing")):
                note.write_text(json.dumps(damaged))
                self.asked.clear()
                self.assertEqual(self.run_report(), (0, page, made))
                self.assertEqual(self.asked, ["good busy a"])
                self.assertEqual(note.read_bytes(), saved[note][0])

        note.write_text(json.dumps(missing))
        with mock.patch.object(self, "render", side_effect=render.Held("too small")) as held:
            code, page, made = self.run_report()
        self.assertEqual((code, made, held.call_count), (1, [f"{fi.name_of(honey)}.webp"], 1))
        self.assertFalse(note.exists())
        self.assertIn("a.jpg: too small", page)
        self.assertIn("No picture yet", page)
        self.assertIn("Picture from b.jpg", page)
        self.assertIn("2 drafts, 1 with a picture", page)

    def test_a_new_report_withdraws_old_cards_before_the_first_picture_and_counts_remaining(self):
        self.photos(a="good a", b="good b", c="good c")
        a, b, c = product("a.jpg", name="Marmalade"), product("b.jpg", name="Honey"), product("c.jpg", name="Chutney")
        self.run_all(a, b, c)
        page = self.dir / "p.html"
        a.update(draft=None, verdict="ask")
        before = self.out / (fi.name_of(b) + ".webp")
        stamp = before.stat().st_mtime_ns
        original = fi.picture
        snapshots = []

        def stop(product, *args):
            snapshots.append(page.read_text())
            if len(snapshots) == 2:
                raise KeyboardInterrupt
            return original(product, *args)

        with mock.patch.object(fi, "picture", stop), self.assertRaises(KeyboardInterrupt):
            self.run_all(a, b, c)
        self.assertEqual(len(snapshots), 2)
        self.assertTrue(all("Marmalade" not in s for s in snapshots))
        self.assertIn("2 remaining", snapshots[0])
        self.assertIn("1 remaining", snapshots[1])
        self.assertIn("Honey", snapshots[1])
        self.assertNotIn("Chutney", snapshots[1])
        code, final, made = self.run_report()
        self.assertEqual((code, len(made), final.count("<article>")), (0, 2, 2))
        self.assertNotIn("Marmalade", final)
        self.assertNotIn("remaining", final)
        self.assertEqual(before.stat().st_mtime_ns, stamp)
        self.assertEqual(self.asked, ["good a", "good b", "good c"])

    def test_each_successful_picture_is_encoded_for_the_page_once_per_pass(self):
        self.photos(a="good a", b="good b", c="good c", d="held d")
        with mock.patch.object(fi, "thumb", wraps=fi.thumb) as encode:
            code, page, made = self.run_all(*(product(n + ".jpg") for n in "adbc"))
        self.assertEqual((code, len(made), encode.call_count), (1, 3, 3))
        self.assertEqual(page.count("<article>"), 4)
        self.assertIn("d.jpg: too small", page)
        self.assertIn("4 drafts, 3 with a picture", page)

    def test_setup_failure_withdraws_cards_but_retains_saved_pairs_for_recovery(self):
        self.photos(a="good a")
        self.run_all(product("a.jpg", name="Marmalade"))
        report = self.dir / "report.json"
        source = report.read_bytes()
        style = self.dir / "private-style.json"

        def files():
            return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.out.iterdir()}

        saved = files()
        for model, text, reason in ((None, None, "model"), (b"wrong", None, "model"),
                                    (b"m", None, "style"), (b"m", "{", "style"), (b"m", "null", "style"),
                                    (b"m", '{"page":"#fff8ec"}', "style"),
                                    (b"m", json.dumps({**ST, "limits": {}}), "style"),
                                    (b"m", json.dumps({**ST, "near": {**ST["near"], "fade": 0}}), "style"),
                                    (b"m", json.dumps({**ST, "clear": {**ST["clear"], "reach": 0.5}}), "style")):
            with self.subTest(problem=reason, style=text):
                if text is not None:
                    style.write_text(text)
                # The current batch withdrew the product. Setup cannot clear its saved pair or leave it visible.
                report.write_text('{"products":[]}')
                rc, page, _ = self.run_report(model=model, style=style if reason == "style" else None)
                self.assertEqual(rc, 2)
                self.assertIn(reason, page)
                self.assertIn("noindex", page)
                self.assertNotIn("Marmalade", page)
                self.assertNotIn(str(self.dir), page)
                self.assertEqual(files(), saved)
                report.write_bytes(source)
                rc, page, _ = self.run_report()
                self.assertEqual(rc, 0)
                self.assertIn("Marmalade", page)
                self.assertEqual(files(), saved)
                self.assertEqual(self.asked, ["good a"])

    def test_setup_runs_under_the_page_lock_before_using_even_a_cached_picture(self):
        self.photos(a="good a")
        _, previous, _ = self.run_all(product("a.jpg", name="Marmalade"))
        with fi.only_run(self.out, self.dir / "p.html"):
            self.assertEqual(self.run_report(model=None)[:2], (75, previous))
        with mock.patch.object(render, "load_style", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_report()
        page = (self.dir / "p.html").read_text()
        self.assertNotIn("Marmalade", page)
        self.assertIn("preparing", page)
        self.assertEqual(self.run_report(model=b"wrong")[0], 2)
        self.assertEqual(self.run_report()[0], 0)
        self.assertEqual(self.asked, ["good a"])

    def test_invalid_reports_hide_old_cards_and_keep_pictures_for_recovery(self):
        self.photos(a="good a")
        self.run_all(product("a.jpg", name="Marmalade"))
        report = self.dir / "report.json"
        source = report.read_bytes()
        saved = {p.name: p.read_bytes() for p in self.out.iterdir()}
        twice = json.loads(source)["products"] * 2
        for damaged in (None, '{"products":[', '{}', '{"products":{}}', '{"products":[null]}',
                        '{"products":[{"verdict":"linked","draft":{"photo":"a.jpg"}}]}',
                        json.dumps({"products": twice}), '{"products":[{"verdict":"linked","draft":null}]}'):
            with self.subTest(report=damaged):
                if damaged is None:
                    report.unlink()
                else:
                    report.write_text(damaged)
                code, page, _ = self.run_report()
                self.assertEqual(code, 2)
                self.assertIn("intake report", page)
                self.assertNotIn("Marmalade", page)
                self.assertEqual({p.name: p.read_bytes() for p in self.out.iterdir()}, saved)
        report.write_bytes(source)
        self.assertEqual(self.run_report()[0], 0)
        self.assertEqual(self.asked, ["good a"])

    def test_invalid_photo_name_cannot_interrupt_refresh_or_remove_the_previous_good_picture(self):
        self.photos(a="good a")
        self.run_all(product("a.jpg", name="Marmalade"))
        before = {p.name: p.read_bytes() for p in self.out.iterdir()}
        report = self.dir / "report.json"
        report.write_text(json.dumps({"products": [product("bad\0name.jpg")], "unusable": []}))
        code, page, _ = self.run_report()
        self.assertEqual(code, 2)
        self.assertIn("intake report", page)
        self.assertEqual({p.name: p.read_bytes() for p in self.out.iterdir()}, before)

    def test_a_file_name_says_the_maker_once_and_stays_the_same(self):
        one = product("a.jpg", name="Gorilla Wood Glue")
        one["draft"]["maker"] = "Gorilla"
        self.assertRegex(fi.name_of(one), r"^gorilla-wood-glue-10-oz-[0-9a-f]{6}$")
        self.assertEqual(fi.name_of(one), fi.name_of(json.loads(json.dumps(one))))
        self.assertRegex(fi.name_of(product("a.jpg", name="Fig jam")), r"^smith-co-fig-jam-10-oz-")
        self.assertNotEqual(fi.name_of(product("a.jpg")), fi.name_of(product("b.jpg")))      # two products with the same words keep two files

    def test_only_drafts_get_a_picture_and_a_name_cannot_leave_the_folder(self):
        (self.dir / "secret.jpg").write_bytes(b"good secret")
        self.photos(a="good a")
        code, page, made = self.run_all({"photos": ["a.jpg"], "verdict": "linked", "draft": None}, product("../secret.jpg", "gone.jpg"))
        self.assertEqual((code, self.asked, made), (1, [], []))
        self.assertIn("not there any more", page)

    def test_the_page_is_private_and_escapes_what_a_label_says(self):
        self.photos(a="good a")
        _, page, _ = self.run_all(product("a.jpg"))
        self.assertNotIn("Preserves <b>", page)
        self.assertIn("Preserves &lt;b&gt;", page)
        self.assertIn("The maker is new", page)
        self.assertEqual((self.dir / "p.html").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
