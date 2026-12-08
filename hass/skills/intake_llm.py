"""HASS-LLM-INTAKE-1 (G, 2026-11-30): the AI model reads the owner's listing messages; code keeps every rail.

G asked to switch Hass's listing intake to the AI model instead of the word rules. For an item.add listing request each owner
turn (his words, the product photo, its label reading and a short catalog summary) goes to the Codex model Hass already uses
(host.json ``interpreter.model``, through G's Codex sign-in in Hermes: ``hass.cloud_codex.Runner``; no new keys). The model
answers with one strict JSON object. Code then validates every field and keeps the rails: the editor's own checks (twins,
holds, photo safety, wording limits), the rendered preview card, publication only on the exact ``yes <code>``, STOP, undo,
and the private fields (cost, quantity, supplier) that never reach the listing. A model answer that is missing, malformed or
unusable never loops: the owner gets one specific question (or a plain "nothing changed").

Cost and quantity may be sent to the cloud model on this route only (G-DECISIONS 2026-11-19 20:11: till data to the cloud
model = YES, via Hass's Codex OAuth route only).

Switch: ``HASS_LLM_INTAKE`` (default on). ``HASS_LLM_INTAKE=0`` brings the previous word-rule intake back unchanged; so does a
Conversation without ``intake_brain`` (every older test and fixture).
"""
import base64
import json
import os
import re
from decimal import Decimal, InvalidOperation

from hass.content_model import CATEGORIES, FORBIDDEN_TEXT, INVISIBLE_RE, TEXT_LIMITS

FLAG = "HASS_LLM_INTAKE"
INTENTS = ("new_listing", "edit_listing", "question", "shelf_check", "other")
LISTING = ("name", "brand", "category", "description", "price", "unit", "availability")
PRIVATE = ("cost", "quantity", "supplier")
UNITS = {"each": "item", "lb": "pound"}
AVAILABILITY = ("yes", "no", "limited")
MAX_TURNS = 12  # the owner's latest turns of this request the model sees
MAX_REPLY = 400
MAX_CATALOG = 60
MONEY_WORDS = re.compile(r"[$€£]|\b(?:prices?|costs?|dollars?|bucks?|usd|cents?|paid|bought)\b", re.I)
NOT_READ = "Sorry, I couldn't read that just now, so nothing changed. Please send it again in a few words."
QUESTIONS = {"name": "What should the product be called?",
             "photo": "Please send a product photo for this listing.",
             "price": "What price should it sell for? For example: $2 each."}
QUESTION_FALLBACK = "I can help with this listing. Tell me what to change, or reply yes with its code to publish it."
MAX_PHOTOS = 4  # media.MAX_PHOTOS_PER_MESSAGE
SEVERAL = ("Are these {n} different products? If so, please send each one in its own message with its price, and I'll make "
           "a card for each. If it's one product, just tell me.")

SYSTEM = (
    "You are Hass, the digital store manager for Avocado Shack, a small shop. The owner (G or Mike) texts you product photos "
    "and words to put products on the shop website.\n"
    "Right now you are helping with ONE product listing. You can: start a new listing from a photo and/or words, change the "
    "listing being drafted (name, brand, category, description, selling price, unit, availability), or answer a short "
    "question about it. You never publish anything yourself: the shop's code shows the owner a preview card and publishes "
    "only when he replies yes with the card's code.\n"
    "Rules:\n"
    "- Read the whole conversation (oldest first, latest last) and the current draft. The latest message wins.\n"
    "- Fill only what the owner said or what the photo/label clearly shows. Never invent facts. Never add health, origin, "
    "organic, local or award claims unless the owner said them.\n"
    "- The selling price is public. What he paid (cost), how many he has (quantity) and the supplier are PRIVATE: put them "
    "only in \"private\", never in the name or description.\n"
    "- \"I bought 30 at $1 and will sell at $2\" means cost 1.00, quantity 30, price 2.00.\n"
    "- Words like \"create/add/make a new listing\" or \"put this on the website\" are intent new_listing, not a question.\n"
    "- intent: new_listing = start or fill a new listing; edit_listing = change the listing being drafted; question = he asks "
    "something and changes nothing; shelf_check = he reports he counted or checked the stock on the shelf; other = anything "
    "else. For question, shelf_check and other, nothing in the listing changes: just answer in reply_text.\n"
    "- One product per listing; a name like \"Pancake & Waffle Mix\" is one product.\n"
    "- category must be one of: {categories}.\n"
    "- name at most {name_max} characters; brand at most {brand_max}; description one or two plain sentences, at most "
    "{desc_max} characters, with no prices or money words.\n"
    "- reply_text: plain, short and friendly (one or two sentences), no technical words, no codes. If something required is "
    "missing (name, selling price, or a photo when there is none), ask only for that.\n"
    "- Several photos can arrive together in one message (photos_sent_together > 1; the images come in that order, photo 1 "
    "first). Decide whether they show ONE product from different sides (front, back, side, nutrition or ingredient panel), "
    "DIFFERENT products, or something that is not a product (for example the shop itself for the home page). For one "
    "product make one listing, pick the clearest front photo as listing_photo, and use the other sides only to read label "
    "facts. Otherwise set same_product false, intent other, and ask one short question in reply_text.\n"
    "Answer ONLY with one JSON object, no other text, with exactly these keys:\n"
    "{{\"reply_text\": string, \"intent\": \"new_listing\"|\"edit_listing\"|\"question\"|\"shelf_check\"|\"other\", "
    "\"listing\": {{\"name\": string|null, \"brand\": string|null, \"category\": string|null, \"description\": string|null, "
    "\"price\": \"2.00\"|null, \"unit\": \"each\"|\"lb\"|null, \"availability\": \"yes\"|\"no\"|\"limited\"|null}}, "
    "\"private\": {{\"cost\": \"1.00\"|null, \"quantity\": integer|null, \"supplier\": string|null}}, "
    "\"missing_fields\": [string]}}, plus, only when photos_sent_together > 1, "
    "\"photos\": {{\"same_product\": true|false, \"listing_photo\": integer}} (1 = the first photo).\n"
    "\"listing\" is the whole listing as it should be after the latest message (keep earlier values unless he changed them); "
    "use null for anything unknown.")


def flag_on(env=None) -> bool:
    value = (os.environ if env is None else env).get(FLAG, "1")
    return str(value).strip().lower() not in ("0", "off", "false", "no")


def active(conv) -> bool:
    """True when the model reads listing turns: the switch is on and the host gave this Conversation a brain."""
    return flag_on() and getattr(conv, "intake_brain", None) is not None


def instructions() -> str:
    limits = TEXT_LIMITS["product"]
    return SYSTEM.format(categories=", ".join(CATEGORIES), name_max=limits["name"], brand_max=limits["brand"],
                         desc_max=min(300, limits["description"]))


class Brain:
    """``brain(payload, image_bytes_or_None) -> checked answer dict or None``. One Codex call through Hermes per turn."""

    def __init__(self, model, effort="low", timeout=20, runner=None, profile=None):
        self.model, self.effort = model, effort if effort in ("low", "medium") else "low"
        self.timeout = max(5, min(20, int(timeout)))
        self.runner, self.last_error, self.profile = runner, None, profile

    def __call__(self, payload, image=None):
        if self.runner is None:
            from hass.cloud_codex import Runner
            self.runner = Runner()
        shots = image if isinstance(image, list) else [image] if image else []  # AGE-2033: every photo of one message
        images = ["data:image/jpeg;base64," + base64.b64encode(shot).decode("ascii") for shot in shots if shot]
        request = {"model": self.model, "effort": self.effort, "instructions": instructions(),
                   "text": json.dumps(payload, ensure_ascii=False, sort_keys=True), "images": images, "timeout": self.timeout}
        said = self.runner({**request, "profile": self.profile} if self.profile else request)  # AGE-1713: Claude via that profile
        if not (isinstance(said, dict) and said.get("ok") is True and isinstance(said.get("text"), str)):
            self.last_error = said.get("code") if isinstance(said, dict) else "hermes"
            return None
        self.last_error = None
        out = parse(said["text"])
        if out is None:
            self.last_error = "invalid"
        return out


def brain_for(itp):
    """The host's brain for an ``interpreter`` block on api codex; None otherwise (the word-rule intake stays)."""
    if not isinstance(itp, dict) or itp.get("api") != "codex" or not isinstance(itp.get("model"), str):
        return None
    return Brain(itp["model"], itp.get("effort", "low"), profile=itp.get("anthropicProfile"))


# -- the model's answer: strict shape, then each value checked ---------------------------------------------------------
def _money(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("money")
    text = str(value).strip().lstrip("$").strip()
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise ValueError("money") from None
    if not amount.is_finite() or not Decimal("0") < amount < Decimal("100000"):
        raise ValueError("money")
    return str(amount.quantize(Decimal("0.01")))


def _count(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("count")
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if type(value) is not int or not 0 <= value <= 100000:
        raise ValueError("count")
    return value


def _text(value, limit):
    """A plain text value, or None when it is absent or unusable (too long, markup, money sign, invisible characters):
    that one field is dropped and the rest of the answer still counts."""
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    if not value or len(value) > limit or any(bad in value for bad in FORBIDDEN_TEXT) or INVISIBLE_RE.search(value):
        return None
    return value


def parse(raw):
    """The model's text -> the checked answer, or None (any shape or value problem: never guessed)."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.S)
    if fence:
        text = fence[1]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        got = json.loads(text[start:end + 1])
    except ValueError:
        return None
    if not isinstance(got, dict) or not {"reply_text", "intent", "listing", "private"} <= set(got):
        return None
    listing, private = got.get("listing"), got.get("private")
    if not isinstance(listing, dict) or not isinstance(private, dict) or got["intent"] not in INTENTS:
        return None
    reply = got["reply_text"]
    if not isinstance(reply, str) or not reply.strip():
        return None
    if any(value is not None and not isinstance(value, str) for key, value in listing.items()
           if key in ("name", "brand", "category", "description", "unit", "availability")):
        return None
    limits = TEXT_LIMITS["product"]
    try:
        out = {
            "intent": got["intent"],
            "reply_text": " ".join(reply.split())[:MAX_REPLY],
            "listing": {
                "name": _text(listing.get("name"), limits["name"]),
                "brand": _text(listing.get("brand"), limits["brand"]),
                "category": None,
                "description": _text(listing.get("description"), limits["description"]),
                "price": _money(listing.get("price")),
                "unit": listing.get("unit") if listing.get("unit") in UNITS else None,
                "availability": listing.get("availability") if listing.get("availability") in AVAILABILITY else None,
            },
            "private": {
                "cost": _money(private.get("cost")),
                "quantity": _count(private.get("quantity")),
                "supplier": _text(private.get("supplier"), 80),
            },
            "missing_fields": [m for m in got.get("missing_fields") or [] if isinstance(m, str)][:8],
        }
    except ValueError:
        return None
    category = listing.get("category")
    if isinstance(category, str) and category.strip().lower() in CATEGORIES:
        out["listing"]["category"] = category.strip().lower()
    photos = got.get("photos")
    if isinstance(photos, dict):  # AGE-2033: several photos of one message; an unusable value is simply unknown
        same, pick = photos.get("same_product"), photos.get("listing_photo")
        out["photos"] = {"same_product": same if isinstance(same, bool) else None,
                         "listing_photo": pick if type(pick) is int and 1 <= pick <= MAX_PHOTOS else None}
    return out


# -- what the model sees -----------------------------------------------------------------------------------------------
def payload(slots, question=None, content=None):
    """The owner's turns, the current draft (public and private), the label reading and a short catalog summary."""
    got = slots.get("intake") or {}
    draft = {"name": slots.get("name"), "brand": None if got.get("maker_default") else slots.get("maker"),
             "category": None if got.get("shelf_default") else slots.get("shelf"),
             "description": None if got.get("description_default") else slots.get("description"),
             "price": got.get("price"), "unit": {"item": "each", "pound": "lb"}.get(got.get("sold_by")),
             "availability": slots.get("availability"), "has_photo": bool(slots.get("photo"))}
    private = {"cost": got.get("cost"), "quantity": got.get("qty"), "supplier": got.get("supplier_private")}
    details = got.get("photo_details") if got.get("photo_confirmed") is not False else None
    catalog = []
    for product in (getattr(content, "products", None) or []):
        if isinstance(product, dict) and product.get("status") == "active" and isinstance(product.get("name"), str):
            catalog.append({"name": product["name"], "brand": product.get("brand")})
    out = {"conversation": list(got.get("said") or [])[-MAX_TURNS:], "current_draft": draft, "private_now": private,
           "photo_label_reading": details or None, "last_question_asked": question or None,
           "shop_catalog_sample": catalog[-MAX_CATALOG:], "categories": list(CATEGORIES)}
    shots = photo_set(slots)
    if shots:  # AGE-2033: the images come in this order; each photo's own label reading, and which one is the listing photo
        reads = got.get("photo_reads") or {}
        out["photos_sent_together"] = len(shots)
        out["listing_photo_now"] = shots.index(slots["photo"]) + 1 if slots.get("photo") in shots else None
        out["photo_label_readings_in_order"] = [reads.get(s) or None for s in shots] if reads else None
    return out


def photo_set(slots):
    """AGE-2033: the photos of one several-photo message (sent order) when this listing still uses one of them, else []."""
    shots = (slots.get("intake") or {}).get("photo_set") or []
    return list(shots) if len(shots) > 1 and slots.get("photo") in shots else []


def choose_photo(slots, answer):
    """AGE-2033: the model's pick of the clearest front photo becomes the listing photo, with that photo's own label read
    (the card may quote only the read of its own photo). Returns the slots, unchanged without a usable pick."""
    shots, pick = photo_set(slots), (answer.get("photos") or {}).get("listing_photo")
    if not shots or not pick or pick > len(shots) or shots[pick - 1] == slots.get("photo"):
        return slots
    front = shots[pick - 1]
    got = dict(slots["intake"])
    got["photo_details"] = dict((got.get("photo_reads") or {}).get(front) or {})
    return {**slots, "photo": front, "intake": got}


def different_products(slots, answer) -> bool:
    """AGE-2033: the model says the photos sent together are not all one product."""
    return bool(photo_set(slots)) and (answer.get("photos") or {}).get("same_product") is False


def photo_bytes(media_root, slots):
    """The metadata-free web copy of the owner's own photo (never a generated picture); None when unreadable. For a
    several-photo message (AGE-2033) the list of every photo's copy in the order sent, so the model can compare sides."""
    got = slots.get("intake") or {}
    sha = slots.get("photo")
    if not media_root or not isinstance(sha, str) or got.get("generated_picture"):
        return None
    shots = photo_set(slots)
    if shots:
        sides = [_web(media_root, s) for s in shots]
        if all(sides):
            return sides
    return _web(media_root, sha)


def _web(media_root, sha):
    try:
        from hass import media
        from pathlib import Path
        data = Path(media.web_copy(media_root, sha)["path"]).read_bytes()
        return data if len(data) <= 8 * 1024 * 1024 else None
    except Exception:  # noqa: BLE001 - the label reading still goes in the text
        return None


def unread(slots) -> bool:
    got = slots.get("intake") or {}
    return int(got.get("brain_read") or 0) < len(got.get("said") or [])


def remember(slots, raw):
    """Keep the owner's raw words of this turn for the model, in the request's private slots only (never ``texts``)."""
    raw = (raw or "").replace("\ufffc", "").strip()
    if not raw:
        return slots
    out = dict(slots)
    got = dict(out.get("intake") or {})
    got["said"] = [*(got.get("said") or []), raw][-MAX_TURNS:]
    got["brain_read"] = min(int(got.get("brain_read") or 0), len(got["said"]) - 1)
    out["intake"] = got
    return out


def apply(slots, answer):
    """The checked answer's fields onto the request slots. Only filled values change anything; never a money word in prose."""
    out = dict(slots)
    got = dict(out.get("intake") or {})
    out["intake"] = got
    listing, private = answer["listing"], answer["private"]
    if listing["name"] and listing["name"] != out.get("name"):
        out["name"] = listing["name"]
        if not got.get("generated_picture"):
            out["image_alt"] = listing["name"]
    if listing["brand"] and (listing["brand"] != out.get("maker") or got.get("maker_default")):
        out["maker"] = listing["brand"]
        got.pop("maker_default", None)
    if listing["category"] and (listing["category"] != out.get("shelf") or got.get("shelf_default")):
        out["shelf"] = listing["category"]
        got["category_choice"] = listing["category"]
        got.pop("shelf_default", None)
    description = listing["description"]
    if description and not MONEY_WORDS.search(description) and description != out.get("description"):
        out["description"] = description
        got["description_default"] = False
        got["photo_applied"] = True
    if listing["price"] and listing["price"] != got.get("price"):
        got["price"] = listing["price"]
    if listing["unit"] and UNITS[listing["unit"]] != got.get("sold_by"):
        got["sold_by"] = UNITS[listing["unit"]]
        got.pop("price_unit", None)
    if listing["availability"] and (listing["availability"] != out.get("availability") or got.get("availability_derived")):
        out["availability"] = listing["availability"]
        got["availability_derived"] = False
    if private["cost"] and private["cost"] != got.get("cost"):
        got["cost"] = private["cost"]
    if private["quantity"] is not None and private["quantity"] != got.get("qty"):
        got["qty"], got["qty_unit"] = private["quantity"], "each"
    if private["supplier"] and private["supplier"] != got.get("supplier_private"):
        got["supplier_private"] = private["supplier"]  # private: plan() never reads this key
    return out


def question_for(needed, again=False) -> str:
    if again:
        return "I still need the " + needed + ". " + QUESTIONS[needed]
    return QUESTIONS[needed]
