"""AGE-2036: the playbook executors. Each takes a playbook's CHECKED fields and the request context and returns one plan:

  {"ops": [...]}                     editor operations, drafted and previewed by the conversation (same code every time)
  {"ops": [...], "listing": {...}}   the same, shown as the listing card (product.add)
  {"reply": "..."}                   nothing to change (a known gap is said plainly)
  {"till": "<fixed till sentence>"}  handed to the till desk, which keeps its own session, caps and code
  {"till_read": "<till question>"}   a read of the till's saved copy
  {"command": ("verb", None)}        a fixed chat command (undo, status, stop, resume, help)

Executors never write, approve or publish anything.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from hass.content_model import MAX_NOTICE_DAYS

PLACEHOLDER = "Producer not identified"
NO_PRICE_EDIT = ("I can't change the website price of a product that is already listed yet, so nothing changed. "
                 "To change the till price, say: change the price of {name} on the till to {price}.")
NO_NAME_EDIT = "I can't rename a product that is already on the website yet, so nothing changed."
# A permanent removal needs a direct request in the current turn, including the same item and the till.
PERMANENT = r"(?:permanently|for good|forever|for ever)"
NOT_PERMANENT = ("Clover can't bring back a deleted item. I can take {item} off the till instead: hidden and not for sale, "
                 "and undo brings it back. Say take {item} off the till. To delete it for good, say delete {item} from the "
                 "till permanently.")


def _product(ctx, pid):
    return next((p for p in ctx["content"].products if p.get("id") == pid), {})


def product_add(f, ctx):
    sha = ctx["photos"][f["photo"] - 1]
    unit = f.get("unit", "each")
    brand = f.get("brand") or PLACEHOLDER
    alt = f.get("image_alt") or f["name"]
    args = {"name": f["name"], "brand": brand, "category": f["category"], "description": f["description"],
            "photo": sha, "imageAlt": alt, "sellingPrice": f["price"] + (" per lb" if unit == "lb" else " each")}
    listing = {"name": f["name"], "maker": None if brand == PLACEHOLDER else brand, "description": f["description"],
               "shelf": f["category"], "photo": sha, "image_alt": alt, "availability": f.get("availability"),
               "intake": {"simple": True, "price": f["price"], "sold_by": "pound" if unit == "lb" else "item",
                          "cost": f.get("cost"), "qty": f.get("qty"), "supplier_private": f.get("supplier"),
                          "inventory_requested": bool(f.get("till_too"))}}
    # AGE-4148: the other photos of this one product (its nutrition panel, the back of the pack) stay with this draft as
    # supporting photos. They are never a draft of their own, and the website product shows only the chosen photo. They
    # are an explicit list (a narrowed pair, a saved card), else the rest of the message that brought the chosen photo;
    # never an earlier product's photo still in the request.
    supporting = ctx.get("supporting")
    if supporting is None:
        batch = ctx.get("batch") or []
        supporting = batch if sha in batch else []
    if supporting := [s for s in dict.fromkeys(supporting) if s != sha]:
        listing["supporting_photos"] = supporting
    return {"ops": [{"op": "product.add", "args": args}], "listing": listing}


def product_hide(f, ctx):
    return {"ops": [{"op": "product.hide", "args": {"id": f["product"]}}]}


def product_availability(f, ctx):
    return {"ops": [{"op": "product.set_availability", "args": {"id": f["product"], "available": f["available"]}}]}


def price_change(f, ctx):
    name = _product(ctx, f["product"]).get("name") or "it"
    return {"reply": NO_PRICE_EDIT.format(name=name, price="$" + f["price"])}


def product_text(f, ctx):
    if f.get("description"):
        return {"ops": [{"op": "product.edit", "args": {"id": f["product"], "description": f["description"]}}]}
    return {"reply": NO_NAME_EDIT if f.get("name") else "What should the new description say?"}


def product_photo(f, ctx):
    sha = ctx["photos"][f["photo"] - 1]
    alt = f.get("image_alt") or _product(ctx, f["product"]).get("name") or "Product photo"
    return {"ops": [{"op": "product.set_photo", "args": {"id": f["product"], "photo": sha, "imageAlt": alt}}]}


def store_hours(f, ctx):
    return {"ops": [{"op": "store.set_hours", "args": {"hours": f["hours"]}}]}


def _coming(day, today):
    """The day itself, or for a past one the same day this or next year if that is near: over New Year the model writes the old year."""
    if day and day < today.isoformat():
        for year in (today.year, today.year + 1):
            try:
                near = date.fromisoformat(day).replace(year=year)
            except ValueError:  # February 29
                continue
            if 0 <= (near - today).days <= MAX_NOTICE_DAYS:
                return near.isoformat()
    return day


def store_notice(f, ctx):
    banner = f.get("kind") == "banner"
    if f["action"] == "clear":
        return {"ops": [{"op": "store.clear_banner" if banner else "store.clear_notice", "args": {}}]}
    if not f.get("text"):
        return {"reply": "What should the notice say?"}
    today = ctx["today"]
    start, until = _coming(f.get("start"), today), _coming(f.get("until"), today) or (today + timedelta(days=7)).isoformat()
    if banner:
        return {"ops": [{"op": "store.set_banner", "args": {"text": f["text"], "start": start or today.isoformat(), "end": until}}]}
    args = {"text": f["text"], "until": until}
    if start and start > today.isoformat():
        args["from"] = start
    return {"ops": [{"op": "store.set_notice", "args": args}]}


def store_special(f, ctx):
    from hass import weekly
    if f["action"] == "clear":
        if not weekly.CLEAR.fullmatch(ctx.get("said", "")):
            return {"reply": "Please say “clear expired deals” to remove just the finished deals."}
        return {"ops": [{"op": "specials.clear_expired", "args": {}}]}
    if f["action"] == "remove":
        if not f.get("special"):
            return {"reply": "Which special should I take down?"}
        return {"ops": [{"op": "specials.remove", "args": {"id": f["special"]}}]}
    if not (f.get("title") and f.get("deal")):
        return {"reply": "What is the special? For example: avocados, 3 for $5, until Sunday."}
    today = ctx["today"]
    if not f.get("end"):
        return {"reply": weekly.ASK_END}
    f = {**f, "start": _coming(f.get("start"), today), "end": _coming(f["end"], today)}
    args = {"title": f["title"], "deal": f["deal"], "end": f["end"]}
    said = ctx.get("said", "")
    if weekly.PRICE.fullmatch(f["deal"]) or re.search(r"\$|\d +for\b", said, re.I):
        typed = weekly.read(said, today)
        if not isinstance(typed, dict) or any(typed.get(k) != v for k, v in args.items()):
            return {"reply": weekly.ASK_ONE}
        link = weekly.product(f["title"], ctx["content"].products) or {}
        if "reply" in link:
            return link
        return {"ops": [{"op": "specials.add", "args": {**args, **link}}]}
    if f["deal"] not in said or f["title"].casefold() not in said.casefold():
        return {"reply": weekly.ASK_ONE}
    if f["end"] not in weekly.mentioned_days(said, today):
        return {"reply": weekly.ASK_END}
    if f.get("start") and f["start"] > today.isoformat():
        args["start"] = f["start"]
    if f.get("product"):
        args["product"] = f["product"]
    return {"ops": [{"op": "specials.add", "args": args}]}


def store_letter(f, ctx):
    from hass import newsletter
    # Model output, even with a matching cue, is never evidence of the letter's actual words.
    if not f or f != ctx.get("source_letter") or newsletter.problem(f.get("paragraphs")):
        return {"reply": newsletter.ASK}
    return {"ops": [{"op": newsletter.OP, "args": f}]}


def store_faq(f, ctx):
    if f["action"] == "remove":
        return {"ops": [{"op": "store.remove_faq", "args": {"question": f["question"]}}]}
    if not f.get("answer"):
        return {"reply": "What should the answer say?"}
    return {"ops": [{"op": "store.set_faq", "args": {"question": f["question"], "answer": f["answer"]}}]}


def store_page(f, ctx):
    target, text = f["target"], f["text"]
    if target in ("intro", "story"):
        return {"ops": [{"op": "store.set_" + target, "args": {"text": text}}]}
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()] or [text]
    args = {"page": target, "paragraphs": paragraphs}
    if f.get("title"):
        args["title"] = f["title"]
    return {"ops": [{"op": "store.set_page", "args": args}]}


def _delete_request(said, item):
    """A mention of permanence (even 'not permanently') is insufficient. Never splice in an earlier target."""
    text = " ".join(said.casefold().split()).rstrip(".!")
    name = re.escape(" ".join(item.casefold().split()))
    target = rf"(?:the )?{name}"
    where = r"(?:from|off) (?:the )?(?:till|clover|register|cash register|pos|inventory)"
    verb = r"(?:delete|remove)"
    request = rf"(?:permanently {verb} {target} {where}|{verb} {target} (?:{where} {PERMANENT}|{PERMANENT} {where}))"
    return re.fullmatch(rf"(?:please )?{request}(?: please)?", text)


def till(f, ctx):
    """One of the till desk's own fixed sentences (docs/hass/CLOVER.md section 5): the desk keeps its session, caps and code."""
    kind, item = f["kind"], f["item"]
    if kind == "take_off":
        return {"till": f"take {item} off the till"}
    if kind == "delete":   # AGE-2237: a permanent delete only on his own word for it; otherwise offer the undoable take-off
        said = ctx.get("said") or ""
        if _delete_request(said, item):
            return {"till": f"delete {item} from the till permanently"}
        if re.search(rf"\b{PERMANENT}\b", said, re.I):
            return {"reply": "Nothing changed. Taking an item off the till can be undone. Deleting it for good cannot. "
                             "Which item, if any, do you want to take off the till?"}
        return {"reply": NOT_PERMANENT.format(item=item)}
    if kind == "price":
        return {"till": f"change the price of {item} to {f['price']}"} if f.get("price") else {"reply": "What should the till price be?"}
    if kind == "received":
        return {"till": f"received {f['count']} {item}"} if f.get("count") is not None else {"reply": "How many came in?"}
    if kind == "set":
        return {"till": f"set {item} to {f['count']}"} if f.get("count") is not None else {"reply": "How many are there now?"}
    parts = [item, *([f["price"]] if f.get("price") else []), *([f["category"]] if f.get("category") else [])]
    return {"till": ("new hidden item: " if f.get("hidden") else "new item: ") + ", ".join(parts)}


def till_read(f, ctx):
    """AGE-2149: the question, his words for the item, and the website product's brand + name when he is talking about a
    listed product (the till often names it differently from the website, e.g. a shorter name without the pasta shape)."""
    p = _product(ctx, f["product"]) if f.get("product") else {}
    brand = p.get("brand") if p.get("brand") != PLACEHOLDER else None
    also = [" ".join(x for x in (brand, p.get("name")) if x)] if p.get("name") else []
    return {"till_read": f["question"], "item": f.get("item") or "", "also": also}


def control(f, ctx):
    return {"command": ({"stop": "pause"}.get(f["command"], f["command"]), None)}


EXECUTORS = {fn.__name__: fn for fn in (product_add, product_hide, product_availability, price_change, product_text, product_photo,
                                        store_hours, store_notice, store_special, store_letter, store_faq, store_page, till, till_read, control)}
