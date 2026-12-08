# Add a product to the website

```json
{"name": "add_product", "executor": "product_add",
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

When: the owner sends a photo of a product, usually with a price, and wants it on the website. Examples: "Got 50 of these
at 2 each, selling them for 4 each" with front and back photos; "salt, 2 bucks"; "$4" with a photo; "sell these for
four each"; "slat for 3 dollers pls put it on the sight"; a photo with no words (then ask the price); "frozen turkey, sell at
25" after a photo.

Several photos in one message: decide if they show ONE product from different sides (front, back, nutrition panel), or
DIFFERENT products. For one product, set `photo` to the clearest front photo and read the label facts from all of them.
For different products, do not run this playbook. Use ask_owner to ask whether he wants one card for each (one short
question).

How to fill:
- `price` is the SELLING price, a plain amount like "4.00". "2 bucks", "four", "$4", "4 each" all mean 4.00. "I bought 50 at 2
  and sell at 4" means price 4.00, cost 2.00 and qty 50. Never guess a price: if he gave none, leave it null.
- `cost`, `qty` and `supplier` are PRIVATE. They are never put in the name, the description or the alt text.
- `name`: short and in sentence case, the product as a shopper would say it ("Whole milk", "Shop towels"). Read it from the
  label, and add the size only if it helps to tell items apart. No brand at the front unless it is part of how people name
  the product.
- `brand`: as printed on the package (for example "O Organics", "Scott"). Use null when you cannot read it.
- `description`: 2-3 warm, casual sentences about what it is and how people use it. It must not contain prices, money
  words, health, organic, origin ("local", "farm"), award or "free-from" claims, or package specs. If the label shows
  such a claim, leave it out.
- `category`: pick the closest shelf from the choices, or "general" for non-food.
- `image_alt`: a few words saying what the photo shows ("Carton of whole milk").
- `till_too`: true when he also asked to add it to the till or the inventory (Clover).
- A waiting card for this product is in `open_request`. If he changes something ("make it 2.50", "call it Gorilla wood glue"),
  return this playbook again with ALL the fields, keeping the earlier values he did not change.

Preview: the listing card. It is the real product page rendered privately, with the photo, name, brand, description and
price. Underneath is one line, `Reply yes <code> to post it.`, and cost and quantity are shown as private.
Apply: `product.add` through the editor (the same as every listing). After his yes the release engine publishes it.
Readback: the served product page shows the name and price.
Undo: `undo <code>` takes the product off again (history.revert).
Status: name the item, say whether it is on the website now, and say what he needs to do next (usually reply yes and the
code).
