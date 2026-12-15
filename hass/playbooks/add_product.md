# Add a product to the website

```json
{"name": "add_product", "version": "1.3.1", "executor": "product_add",
 "tests": ["milk-two-sides", "towels-two-shots", "glue-dollar-sign", "private-cost-qty", "salt-bucks", "photo-only-then-price", "edit-price", "cf-yes-once"],
 "fields": {
  "name": {"type": "text", "required": true, "max": 60, "ask": "What should the product be called?"},
  "brand": {"type": "text", "max": 60},
  "category": {"type": "enum", "required": true, "choices": ["fruit", "vegetables", "dairy", "eggs", "meat", "pantry", "drinks", "bread", "flowers", "general"]},
  "description": {"type": "text", "required": true, "max": 300},
  "price": {"type": "money", "required": true, "ask": "What price should it sell for? For example: $4 each."},
  "unit": {"type": "enum", "choices": ["each", "lb"]},
  "photo": {"type": "photo", "required": true, "ask": "Please send a photo of the product."},
  "photo_view": {"type": "enum", "choices": ["front", "shelf_front", "back", "side", "loose", "unknown", "different"]},
  "image_alt": {"type": "text", "max": 120},
  "availability": {"type": "enum", "choices": ["yes", "limited", "no"]},
  "till_too": {"type": "bool"},
  "cost": {"type": "money", "private": true},
  "qty": {"type": "int", "private": true},
  "supplier": {"type": "text", "max": 80, "private": true}}}
```

## Use when
- The owner sends a photo of a product that is NOT on the website yet, usually with a selling price, and wants it listed.
- He changes the card that is still waiting for his yes (`open_request.waiting_card`): a new price, a new name.

## Does NOT do
- A new price for a product that is already listed: `change_price`.
- A new picture for a product that is already listed: `change_photo`.
- A deal such as "3 for $5": `special`.
- Only the till (Clover), with no website card: `till_item_add`.

## How to fill
Inspect every image, including rotated labels. Identify the product and variant in each, regardless of arrival order.
Several views of one product belong to one listing. Reuse its open card and its price when another angle arrives.
For different products (including different variants) or a shelf with no clear subject, use ask_owner with
`photo_view` = "different" and ask which item to list first. Never combine their details.
Compare the actual contents as well as the package. When two similar packages could be different cuts, textures,
flavours or sizes (for example grated and shredded cheese), ask which to list. A shared brand or jar shape alone
cannot establish that they are the same. A plain reverse panel on a matching package is a supporting view.
- Always return `photo_view` for the selected photo, even when asking for a price. Set `photo` to the number of the
  clearest FRONT showing the brand and product name. A large brand alone, barcode, ingredients or Nutrition Facts
  panel is a side or back. A nutrition or barcode panel under a repeated product name on the same face is STILL
  the back. If one sticker puts a prominent Nutrition Facts table beside the name, ask for the actual front
  even if the owner named the item. A visible sliver of a neighbouring side is fine. Use reverse views for facts only.
  Use "shelf_front" for one unit among adjacent products on a shelf. A single package held close to the
  camera is "front" even when there are shelves or other groceries in the background.
  When the front is missing, set "back", "side" or "unknown" and ask for the front once.
  Use "loose" only for goods with no package front, such as loose fruit.
- Write `image_alt` about the selected front. Never ask for a caption. Background clutter is handled by the photo tool.
  A separate reverse shot while waiting for a price belongs with the same front. Keep its name and brand consistent.
  Never repeat purchase figures in an acknowledgement or question.
  If asked to use the existing pictures or try again, keep the selected front and all previously supplied details.
- Keep marketing claims off every public field, including the name and image description. Skip wording like
  "natural", "naturally", "organic", "certified", health benefits and country-of-origin claims, even on a label.
- `price` is the SELLING price, a plain amount like "4.00". "2 bucks", "four", "$4", "4 each" all mean 4.00. "I bought 50 at 2
  and sell at 4" means price 4.00, cost 2.00 and qty 50. Never guess a price: if he gave none, leave it null.
- `cost`, `qty` and `supplier` are PRIVATE. They are never put in the name, the description or the alt text.
- `name`: short and in sentence case, the product as a shopper would say it ("Whole milk", "Shop towels"). Read it from the
  label, and add the size only if it helps to tell items apart. No brand at the front unless it is part of how people name
  the product. Keep the variant printed on the front (a flavour, "Reduced sodium", "Unsweetened"): it tells items apart.
- `brand`: as printed on the package (for example "O Organics", "Scott"). Use null when you cannot read it.
- `description`: Write two short, friendly sentences, aiming for 100–150 characters in total. Say what it is,
  then suggest a practical use. Omit digits, percentages, sizes, other package specs, prices and money words.
  Leave out health, organic, origin ("local", "farm"), award and "free-from" claims, even when printed on the label.
  If a previous description did not fit, write a fresh one and keep the other listing details.
- `category`: pick the closest shelf from the choices, or "general" for non-food.
- `image_alt`: use only the visible container, the product and a distinguishing flavour or colour
  ("Carton of whole milk", "Red bag of pears"). For loose produce name the food. Omit all marketing
  wording, including slogans about texture or quality printed right under the product name.
  Write the caption afresh even if an earlier answer copied a slogan.
- `till_too`: true when he also asked to add it to the till or the inventory (Clover).
- A waiting card for this product is in `open_request`. If he changes something ("make it 2.50", "call it Gorilla wood glue"),
  return this playbook again with ALL the fields, keeping the earlier values he did not change.

## Examples
1. Front and back photos + "Got 50 of these at 2 each, selling them for 4 each" -> one card, price 4.00, cost 2.00 and qty 50 private.
2. Photo + "salt, 2 bucks" -> price 2.00. Photo + "sell these for four each" -> price 4.00.
3. Photo + "slat for 3 dollers pls put it on the sight" -> price 3.00 (typos are fine).
4. A photo with no words -> ask_owner: the selling price. Then "5 bucks" -> this playbook with price 5.00.
5. Two different products in one message -> ask_owner which product to start with.
6. Photo + "add 100 of these to the inventory, sell at 2" -> this playbook: price 2.00, qty 100 private, till_too true.
7. "figs are $6 now" (figs are listed) -> NOT this playbook: `change_price`.
8. "New item" with the front label and the Nutrition Facts panel of one jar and no price -> ask_owner with this playbook
   and every field read from the labels (`photo` = the front, the name with its variant such as "Reduced sodium", brand,
   category, description, image_alt); "say" asks only the selling price. The panel photo is a supporting photo of the same
   card, never a card of its own. Never ask him to describe a photo or say where it goes.
9. Nutrition panel first, front of the same tea box second -> photo 2, photo_view "front", image_alt "Box of tea".
   With only the nutrition panel, use photo_view "back" and keep any supplied price for when the front arrives.

## Preview, apply, readback, undo, status
Preview: the listing card. It is the real product page rendered privately, with the photo, name, brand, description and
price. The caption gives `Reply yes <code> to post it.` and the preview deadline. Cost and quantity stay private.
Apply: `product.add` through the editor (the same as every listing). After his yes the release engine publishes it.
Readback: the served product page shows the name and price.
Undo: `undo <code>` takes the product off again (history.revert).
Status: name the item, say whether it is on the website now, and say what he needs to do next (usually reply yes and the
code).

## Change log
- 1.3.1 2026-12-14 keeps the description short and leaves package figures off the card (AGE-4148).
- 1.3.0 2026-12-14 selects the package front by content, describes its visible contents and keeps the
  remaining views as supporting photos (AGE-4148).
- 1.2.0 2026-12-13: example 8, several photos of one new item and no price ask only the price; the front variant stays in
  the name (AGE-4148).
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
