---
name: product-render
description: Use when a product photo goes on the site. Floats it.
---
# Product photo, floating on the page colour

One photo in, one picture out: the product alone on the site's page colour, no photo box, nothing added. On plain paper the photo's own soft shadow fades out close round it. The label comes from the photo and is never redrawn.

A photo from the shelf (tilted, half covered, shop light) cannot become such a picture. For those there is a second way with stricter rules: "Studio pictures" below.

**The photo must be a real one.** This tool only promises that the picture's label is the same as in the photo it was given. The site's old product pictures (`photo-product-NNN`) were made by an image model and some of their labels are wrong: 070 says Boca Roots, the real tray says Jayleaf. For a labelled pack, use a real photo from the shop, or compare every readable word with one before release. `labels.csv` holds what was compared.

The standard is version `floating-3`, chosen in five blind review rounds (AGE-7674). [PRODUCT-RENDER-STYLE.md](PRODUCT-RENDER-STYLE.md) says what each value is for.

## Run

From the repository root, with the Python and the model from Set-up. JPEG, PNG or WebP photos; the result is named after the photo's file name, so name the photo after the item (`photo-product-013.jpg`). Export HEIC as JPEG first.

    python3 -B skills/product-render/scripts/render.py --out OUT PHOTO [PHOTO ...]
    python3 -B skills/product-render/scripts/render.py --out OUT --list FILE     # one path per line, from the current folder

Each photo gives `OUT/<name>.webp` and `OUT/<name>.json` (style version, hashes of photo, model and picture, every measurement). Exit 0: all passed. Exit 1: at least one was held; its `.json` says why (`fails`) and there is no picture; an older one of that name is removed. Exit 2: wrong use or the model is missing.

For a whole photo drop that `hass/intake_batch.py` has read (its `report.json`): one picture per draft, from the first of its photos that passes.

    python3 -B skills/product-render/scripts/from_intake.py --report WORK/report.json --inbox PHOTOS --out OUT --page pictures.html

The page shows each draft with its picture, or the reason for every photo that was held. A second run makes only what is new. Exit 1: some drafts have no picture yet. With `pillow-heif` installed it opens iPhone photos too. Nothing is published; the gate below still applies.

Release only through the gate:

    python3 -B skills/product-render/scripts/release.py --pictures OUT [--into FOLDER]

Without `--into` it only counts. It prints a `held` line with the reason for each item that stays, copies the ready ones, and ends with `ready N, held N`; exit 0 when something is ready, 1 when nothing is, 2 when the record is unusable. It copies a picture only when its checks passed, its bytes are unchanged, its style is the current one, and `labels.csv` says `same` (with the real photo it was compared with), `real photo` or `no label` for exactly this source photo. `no label` means someone looked and saw no print, not that the item is fruit: a bouquet, a melon and a net of shallots carry stickers.

`skills/product-render/labels.csv` has one row per item: `item` (the picture's name), `product`, `result`, `photo_sha256` (of the source photo, `sha256sum PHOTO`), `compared_with` (the real photo, needed for `same`). For a studio picture `photo_sha256` holds the master's sha256. To add or change an item: look at the picture next to the real pack, read every word, then write the row. `real photo` is for a photo taken of the pack itself. Everything else (`wrong words`, `words missing`, `cannot tell`, `not compared`) stays held.

Before a release a person or an independent reviewer looks at every new picture at full size for the points under "What it does not check". The gate cannot do that.

Same photo, same `style.json`, same model file: same picture bytes on the versions named in Set-up. Change the look only in `style.json`, and give it a new `version`.

## Set-up

- Python 3.12 in a venv of its own: `pip install numpy==2.5.5 opencv-python-headless==5.1.0.95 Pillow==13.0.0 onnxruntime==1.32.0`. It needs `numpy`, `opencv-python-headless`, `Pillow` and `onnxruntime`. Other versions may change bytes.
- The outline model: BiRefNet (MIT), `onnx-community/BiRefNet-ONNX`, `onnx/model.onnx`, sha256 in `scripts/matte.py`. A different file is refused. Point `PRODUCT_RENDER_MODEL` at it. It runs on the CPU, needs about 8 GB of memory and takes 20 to 60 seconds for a photo it has not seen; outlines are kept in `PRODUCT_RENDER_CACHE`.

## Plain paper or a busy place

The skill measures how plain the background is (`plain` in the `.json`: studio pictures 0.74 and up, shop photos 0; from 0.5 it counts as plain, `plain_from` in `style.json`). On plain paper it matches the paper to the page and lets the photo's own soft shadow fade out. In a busy place (a shelf, a kitchen) it keeps the goods only and takes edge colours from the goods. Clear plastic and glass show what is behind them, so they need plain paper; no check enforces that.

## Studio pictures

For a real shop photo that is tilted, badly lit or partly behind a tag. An image model turns it into a straight studio picture once. That picture, the **master**, is kept; everything after it is calculated.

    python3 -B skills/product-render/scripts/studio.py --out OUT --lock LOCK.json [NAME ...]

`LOCK.json`: `{"products": {NAME: {"master": path, "master_sha256": digest, "size": 1.0, "loose": false, "width": 1.0, "clear": false}}}`. Same master, same `studio.json`, same model file: same picture bytes. A master that is not the locked one stops the whole run (exit 2). `size` is only for two sizes of one product, `loose` for goods without a pack (berries, shallots), `width` corrects a master's proportion, `clear` is for clear boxes with round corners. Then release through the gate above; the row in `labels.csv` carries the sha256 of the **master** in `photo_sha256`, and only `same` or `no label` counts.

This script never calls an image model. A master is made by `make()` in `scripts/studio_master.py`: read the pack, draw, finish, measure the width, two readers, keep or try again with the faults named. The caller hands in the image model and the reader (its docstring says how); the module holds no key and opens no connection. A record with `width_measured: false` (round packs, photos without lens data, little print) needs a person's look at the proportion. The rules it keeps, each learned from a wrong picture; 5, 7 and packs of one kind in 6 are still for a person:

1. Start from an original shop photo of that product, never from a prepared or older picture of it.
2. First read the pack at full size and write down each word, and each place nobody can read. The model gets both lists. What no photo shows is not drawn as words.
3. A quantity that no photo shows clearly means: no picture. Never guess it, never blur it.
4. A reader who did not make the picture compares it with the photo, enlarged: words, capital and small letters (`oz` is not `OZ`: compare the height with the digits), the kind of letters of each line a customer reads (serif for plain letters is a false label), seals, number of pieces, shape. A second one looks only for print the photo does not show.
5. Readers are wrong too. Before believing or refusing a fault, enlarge the clearest photo of the same print, also on another box of the same maker.
6. Set the width by calculation from the photo's own **print**, never from the pack's outline: a photo from above or a shelf tag makes the outline too wide, and readers do not notice (once 21 packs were 2 to 13 percent off, one 19). Match details between picture and photo; for a flat front the lens data in the photo give the true proportion from any angle. Round seals must be round. Packs of one kind get one proportion.
7. A QR code must say the same in the photo and in the master.
8. A fold that swallows a digit stays, or 1901 becomes 191.
9. Never make a kept master again. A new one only for a refused picture or a better photo.
10. A pack that shows a real person one could recognise: first ask whether that person agrees. Until the answer is yes, no studio picture and no release.
11. Loose goods are the same pieces in the same places, or it is another picture: a model likes to arrange a basket of berries anew. Three shallots worked, berries did not. The same goes for loose leaves in a clear box: the model fills the gaps between the stems, six of six tries were refused for it. Pasta, granola and chips behind a window came out as in the photo.

## What it checks

| Check | Holds the picture when |
|---|---|
| frame_edge (full size, 430, 390 and 180 px) | the outer frame differs from the page colour by more than 1 level of 255 |
| label_detail | fine print is less than 0.85 alike in its weakest 1 percent of windows |
| colour_mean, colour_worst, cast | the product's colour moved by more than 2.0 on average or 8.0 at worst (Lab), or one colour more than 10 percent against another |
| light_change | the product is more than 25 percent lighter or darker than in the photo |
| size_in_frame | the product fills less than 60 or more than 94 percent |
| dark_added | something dark was added under the product |
| lost_product | more than 0.3 percent of the product is in the photo but not in the picture: a part of the model's outline, a clearly coloured or dark piece at least 9 px thick with a sharp edge, or fine dark lines (print). A shadow fades out and has none of these. In front of a busy background only the first can be measured |
| outline_width (busy place) | the soft edge is wider than 4 px on average: the outline is not sure |
| extra_pieces (busy place) | a second thing was cut out too |
| before anything else | the goods, or a neighbour, run out of the photo; the short side is under 700 px |

## What it does not check

- Something thin right behind the pack that sticks to its outline (a frame's edge above a pasta box). Look at the picture.
- Whether the words are right for the item. Read the label against the listing's title yourself.
- A pale part cut away from a pale product (a white tub), or a strip thinner than 9 px. Look at the picture.
- Leftover grey under or around clear plastic, roots and leaves. Look at the picture.
- How natural the photo's own shadow looks.

## When a photo is held

- "runs out of the photo" or "the outline is not sure": take the photo again, with space all round and nothing right behind or beside the pack. Do not repair it with an image model outside "Studio pictures": that is how the old pictures got wrong words.
- "fine print differs from the photo": the print of the goods alone is compared, what stands behind them does not count. Look at the words in both; do not raise the limit.
- A pass in front of a shelf or a kitchen is not proof that the whole pack is there: only an unsure outline is caught (`outline_width`), a clean bite is not. Compare photo and picture each time.
- "a part of the product was cut away": compare photo and picture. Do not raise the limit to get one photo through.
- "the photo is only N px": ask for a larger photo. Never enlarge it first.

## Tests

    python3 -B -m unittest discover -s skills/product-render/tests     # pictures and photo drops; needs numpy and opencv, not run in CI
    python3 -B -m unittest tests/test_product_render_release.py          # the release gate; runs in CI

Each picture test makes one fault (changed print, changed colour, visible box, added shadow, missing part, busy background, goods cut off by the photo) and expects the matching check to find it.
