"""AGE-7833: a picture whose label nobody compared with the real pack never leaves the skill. Standard library only."""
import csv
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "skills/product-render"
sys.path.insert(0, str(HERE / "scripts"))
import release  # noqa: E402  skills/product-render/scripts/release.py; here because CI runs tests/, and the picture tests need opencv

VERSION = "v"


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "style.json").write_text(json.dumps({"version": VERSION}))

    def picture(self, item, **note):
        data = item.encode()
        (self.dir / f"p/{item}.webp").parent.mkdir(exist_ok=True)
        (self.dir / f"p/{item}.webp").write_bytes(data)
        note = {"result": "pass", "fails": [], "style": VERSION, "photo_sha256": "a" * 64, "picture_sha256": hashlib.sha256(data).hexdigest(), **note}
        (self.dir / f"p/{item}.json").write_text(json.dumps(note))

    def record(self, *rows, columns=release.COLUMNS):
        with (self.dir / "labels.csv").open("w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(columns)
            w.writerows(rows)
        return self.dir / "labels.csv"

    def held(self, *rows):
        return release.sort_out(self.dir / "p", release.read_record(self.record(*rows)), VERSION)

    def test_only_compared_labels_and_loose_goods_go_out(self):
        for item in ("same", "real", "loose", "wrong", "missing", "unread", "absent"):
            self.picture(item)
        ready, held = self.held(("same", "", "same", "a" * 64, "IMG_1"), ("real", "", "real photo", "a" * 64, ""), ("loose", "", "no label", "a" * 64, ""),
                                ("wrong", "", "wrong words", "a" * 64, "IMG_1"), ("missing", "", "words missing", "a" * 64, "IMG_1"), ("unread", "", "cannot tell", "a" * 64, "IMG_1"))
        self.assertEqual([p.stem for p in ready], ["loose", "real", "same"])
        self.assertEqual(set(held), {"wrong", "missing", "unread", "absent"})
        self.assertIn("nobody compared", held["absent"])

    def test_a_comparison_counts_for_its_own_photo_only(self):
        self.picture("x", photo_sha256="b" * 64)
        self.assertIn("another photo", self.held(("x", "", "same", "a" * 64, "IMG_1"))[1]["x"])

    def test_same_needs_the_real_photo_it_was_compared_with(self):
        self.picture("x")
        self.assertIn("which real photo", self.held(("x", "", "same", "a" * 64, " "))[1]["x"])

    def test_failed_old_style_or_changed_pictures_are_held(self):
        self.picture("failed", result="held", fails=["edge"])
        self.picture("old", style="floating-0")
        self.picture("changed")
        (self.dir / "p/changed.webp").write_bytes(b"other")
        _, held = self.held(*((i, "", "no label", "a" * 64, "") for i in ("failed", "old", "changed")))
        self.assertEqual({k: v.split()[0] for k, v in held.items()}, {"failed": "the", "old": "made", "changed": "the"})

    def test_the_command_copies_ready_pictures_only_and_refuses_a_double_record(self):
        self.picture("good")
        self.picture("bad")
        args = ["--pictures", str(self.dir / "p"), "--into", str(self.dir / "out"), "--style", str(self.dir / "style.json"), "--record"]
        self.assertEqual(release.main([*args, str(self.record(("good", "", "no label", "a" * 64, "")))]), 0)
        self.assertEqual([p.name for p in (self.dir / "out").iterdir()], ["good.webp"])
        self.assertEqual(release.main([*args, str(self.record(("bad", "", "wrong words", "a" * 64, "I"), ("bad", "", "same", "a" * 64, "I")))]), 2)
        self.assertEqual(release.main([*args, str(self.record(columns=("item", "result")))]), 2)

    def test_the_shipped_record_is_readable_and_knows_the_wrong_ones(self):
        rows = release.read_record(HERE / "labels.csv")
        self.assertEqual({rows[f"photo-product-{n}"]["result"] for n in ("031", "032", "033", "070", "125")}, {"wrong words"})
        self.assertFalse([i for i, r in rows.items() if r["result"] in release.GOOD and len(r["photo_sha256"]) != 64])


if __name__ == "__main__":
    unittest.main()
