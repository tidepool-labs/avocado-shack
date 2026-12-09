# Change a product's photo

```json
{"name": "change_photo", "version": "1.1.0", "cues": "photo|pic|image|card|shot|use this|this one", "executor": "product_photo",
 "tests": ["pasta-picture-card", "pasta-handset-1208", "ms-photo-change-no-photo"],
 "fields": {
  "product": {"type": "product", "required": true, "ask": "Which product is this photo for?"},
  "photo": {"type": "photo", "required": true, "ask": "Please send the new photo."},
  "image_alt": {"type": "text", "max": 120}}}
```

## Use when
- The owner sends a photo and says it is a new picture for a product that is ALREADY LISTED: "new photo for the figs",
  "use this picture for the honey".
- After photos of a listed product, "send me the picture card for the website": the preview IS that product's website
  card with the new photo.

## Does NOT do
- A photo of a product that is not on the list: `add_product`.
- New words for a listed product: `change_text`.

## How to fill
`product` is the id from `shop.products`. `photo` is the photo number in this request (1 = first). `image_alt` is a few
words on what the photo shows.

## Examples
1. Photo + "new photo for the figs" -> product = figs, photo = 1.
2. Two photos of a listed pasta box, then "Can u send me the picture card for the website?" -> product = that pasta, photo 1.
3. "new photo for the figs" with no photo -> ask_owner: please send the photo.
4. Photo + "new item, $5" for a product not listed -> NOT this playbook: `add_product`.

## Preview, apply, readback, undo, status
Preview: that product's own website card (the item view) with the new photo, and `Reply yes <code>`.
Apply: `product.set_photo`, using the same house-style photo cleanup as every listing.
Readback: the served product page shows the new picture.
Undo: `undo <code>`.

## Change log
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
