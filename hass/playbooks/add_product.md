# Add a product to the website

```json
{"name": "add_product", "version": "1.2.0", "executor": "product_add",
 "tests": ["milk-two-sides", "towels-two-shots", "glue-dollar-sign", "private-cost-qty", "salt-bucks", "photo-only-then-price", "edit-price", "cf-yes-once"],
 "fields": {
  "name": {"type": "text", "required": true, "max": 60, "ask": "What should the product be called?"},
  "brand": {"type": "text", "max": 60},
  "category": {"type": "enum", "required": true, "choices": ["fruit", "vegetables", "dairy", "eggs", "meat", "pantry", "drinks", "bread", "flowers", "general"]},
  "description": {"type": "text", "required": true, "max": 300},
  "price": {"type": "money", "required": true, "ask": "What price should it sell for? For example: $4 each."},
  "unit": {"type": "enum", "choices": ["each", "lb"]},
  "photo": {"type": "photo", "required": true, "ask": "Please send a photo of the product."},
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
Several photos in one message: decide if they show ONE product from different sides (front, back, nutrition panel), or
DIFFERENT products. For one product, set `photo` to the clearest front photo and read the label facts from all of them.
For different products, do not run this playbook. Use ask_owner to ask whether he wants one card for each (one short
question).
- `price` is the SELLING price, a plain amount like "4.00". "2 bucks", "four", "$4", "4 each" all mean 4.00. "I bought 50 at 2
  and sell at 4" means price 4.00, cost 2.00 and qty 50. Never guess a price: if he gave none, leave it null.
- `cost`, `qty` and `supplier` are PRIVATE. They are never put in the name, the description or the alt text.
- `name`: short and in sentence case, the product as a shopper would say it ("Whole milk", "Shop towels"). Read it from the
  label, and add the size only if it helps to tell items apart. No brand at the front unless it is part of how people name
  the product. Keep the variant printed on the front (a flavour, "Reduced sodium", "Unsweetened"): it tells items apart.
- `brand`: as printed on the package (for example "O Organics", "Scott"). Use null when you cannot read it.
- `description`: 2-3 warm, casual sentences about what it is and how people use it. It must not contain prices, money
  words, health, organic, origin ("local", "farm"), award or "free-from" claims, or package specs. If the label shows
  such a claim, leave it out.
- `category`: pick the closest shelf from the choices, or "general" for non-food.
- `image_alt`: a few words saying what the photo shows ("Carton of whole milk").
- `till_too`: true when he also asked to add it to the till or the inventory (Clover).
- A waiting card for this product is in `open_request`. If he changes something ("make it 2.50", "call it Gorilla wood glue"),
  return this playbook again with ALL the fields, keeping the earlier values he did not change.

## Examples
1. Front and back photos + "Got 50 of these at 2 each, selling them for 4 each" -> one card, price 4.00, cost 2.00 and qty 50 private.
2. Photo + "salt, 2 bucks" -> price 2.00. Photo + "sell these for four each" -> price 4.00.
3. Photo + "slat for 3 dollers pls put it on the sight" -> price 3.00 (typos are fine).
4. A photo with no words -> ask_owner: the selling price. Then "5 bucks" -> this playbook with price 5.00.
5. Two different products in one message -> ask_owner (one card each?), never one card for both.
6. Photo + "add 100 of these to the inventory, sell at 2" -> this playbook: price 2.00, qty 100 private, till_too true.
7. "figs are $6 now" (figs are listed) -> NOT this playbook: `change_price`.
8. "New item" with the front label and the Nutrition Facts panel of one jar and no price -> ask_owner with this playbook
   and every field read from the labels (`photo` = the front, the name with its variant such as "Reduced sodium", brand,
   category, description, image_alt); "say" asks only the selling price. The panel photo is a supporting photo of the same
   card, never a card of its own. Never ask him to describe a photo or say where it goes.

## Preview, apply, readback, undo, status
Preview: the listing card. It is the real product page rendered privately, with the photo, name, brand, description and
price. The caption gives `Reply yes <code> to post it.` and the preview deadline. Cost and quantity stay private.
Apply: `product.add` through the editor (the same as every listing). After his yes the release engine publishes it.
Readback: the served product page shows the name and price.
Undo: `undo <code>` takes the product off again (history.revert).
Status: name the item, say whether it is on the website now, and say what he needs to do next (usually reply yes and the
code).

## Change log
- 1.2.0 2026-12-13: example 8, several photos of one new item and no price ask only the price; the front variant stays in
  the name (AGE-4148).
- 1.1.0 2026-12-08: Brief 12 sections (Use when, Does NOT do, Examples, linked tests).
- 1.0.0 2026-12-08: first version (AGE-2036).
