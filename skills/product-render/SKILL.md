---
name: product-render
description: Use when a product photo goes on the site. Floats it.
---
# Product photo, floating on the page colour

One photo in, one picture out: the product alone on the site's page colour, no photo box, a soft shadow at its foot. The label comes from the photo and is never redrawn.

**The photo must be a real one.** This tool only promises that the picture's label is the same as in the photo it was given. The site's old product pictures (`photo-product-NNN`) were made by an image model and some of their labels are wrong: 070 says Boca Roots, the real tray says Jayleaf. For a labelled pack, use a real photo from the shop, or compare every readable word with one before release.

STATUS: the shadow values in `style.json` are a placeholder until the independent review of round 2 picks the standard (AGE-7674). Do not release pictures made with version `floating-1`.

## Run

    python3 -B skills/product-render/scripts/render.py --out OUT PHOTO [PHOTO ...]
    python3 -B skills/product-render/scripts/render.py --out OUT --list FILE     # one path per line

Each photo gives `OUT/<name>.webp` and `OUT/<name>.json` (style version, hashes of photo, model and picture, every measurement). Exit 0: all passed. Exit 1: at least one was held; its `.json` says why and no picture is written. Exit 2: wrong use or the model is missing.

Same photo, same `style.json`, same model file: same bytes. Change the look only in `style.json`, and give it a new `version`.

## Set-up

- Python with `numpy`, `opencv-python-headless`, `Pillow` and `onnxruntime`. Proven with numpy 2.5.5, OpenCV 5.1.0.95, Pillow 13.0.0, onnxruntime 1.32.0. Other versions may change bytes.
- The outline model: BiRefNet (MIT), `onnx-community/BiRefNet-ONNX`, `onnx/model.onnx`, sha256 in `scripts/matte.py`. A different file is refused. Point `PRODUCT_RENDER_MODEL` at it. It runs on the CPU, needs about 8 GB of memory and takes 20 to 60 seconds for a photo it has not seen; outlines are kept in `PRODUCT_RENDER_CACHE`.

## What it checks

| Check | Holds the picture when |
|---|---|
| frame_edge (full size, 430, 390 and 180 px) | the outer frame differs from the page colour by more than 1 level of 255 |
| label_detail | fine print is less than 0.85 alike in its weakest 1 percent of windows |
| colour_mean, colour_worst | the product's colour moved by more than 2.0 on average or 8.0 at worst (Lab) |
| size_in_frame | the product fills less than 60 or more than 93 percent |
| shadow | the added shadow is missing or above the style's own cap |
| lost_product | more than 0.3 percent of the product is in the photo but bare page in the picture. Only pieces at least 9 px thick with a sharp outer edge count; a shadow fades out |

## What it does not check

- Whether the words are right for the item. Read the label against the listing's title yourself.
- A pale part cut away from a pale product (a white tub), or a strip thinner than 9 px. Look at the picture.
- Leftover grey under or around clear plastic, roots and leaves. Look at the picture.
- How natural the shadow looks. The check only knows that it is there.

## When a photo is held

- "the background is not plain pale paper": clean it first with `hass/photo_polish.py`, then run again.
- "a part of the product was cut away": compare photo and picture. Do not raise the limit to get one photo through.
- "the photo is only N px": ask for a larger photo. Never enlarge it first.

## Tests

    python3 -B -m unittest discover -s skills/product-render/tests

Each test makes one fault (changed print, changed colour, visible box, missing shadow, missing part) and expects the matching check to find it.
