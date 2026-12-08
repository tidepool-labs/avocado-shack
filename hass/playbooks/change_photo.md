# Change a product's photo

```json
{"name": "change_photo", "executor": "product_photo",
 "fields": {
  "product": {"type": "product", "required": true, "ask": "Which product is this photo for?"},
  "photo": {"type": "photo", "required": true, "ask": "Please send the new photo."},
  "image_alt": {"type": "text", "max": 120}}}
```

When: the owner sends a photo and says it is a new picture for a product that is ALREADY LISTED. Examples: "new photo for
the figs", "use this picture for the honey".
A photo of a product that is not on the list is `add_product`.

How to fill: `product` is the id from `shop.products`. `photo` is the photo number in this message (1 = first).
`image_alt` is a few words on what the photo shows.

Preview: the rendered product page with the new photo, and `Reply yes <code>`.
Apply: `product.set_photo`, using the same house-style photo cleanup as every listing.
Readback: the served product page shows the new picture.
Undo: `undo <code>`.
