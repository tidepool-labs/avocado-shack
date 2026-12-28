"""AGE-2036: the playbook folder (hass/playbooks/*.md) as data: load each file, and check a model's filled fields against it.

A playbook file holds one JSON block (the machine part: name, executor, fields) and prose for the model and for people.
``load()`` returns {name: Playbook}. ``check(pb, fields, ctx)`` returns (clean, missing, problems): clean values only, the
required fields still missing (in schema order), and the fields whose values were unusable (dropped, never guessed).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from hass.content_model import FORBIDDEN_TEXT, INVISIBLE_RE, special_text_problem

FOLDER = Path(__file__).resolve().parents[1] / "playbooks"
TYPES = ("text", "deal", "money", "int", "enum", "date", "bool", "product", "photo", "text_list", "special", "letter")
BLOCK = re.compile(r"```json\s*\n(.*?)\n```", re.S)
NAME = re.compile(r"[a-z][a-z0-9_]{1,40}")


@dataclass(frozen=True)
class Playbook:
    name: str
    executor: str
    fields: dict
    text: str  # the whole file: what the model reads
    version: str = "0.0.0"
    tests: tuple = ()  # the owner-chat suite case ids that exercise this playbook (Brief 12 7.1 "Tests")
    cues: str | None = None  # AGE-2239: a regex the owner's quoted words must match for this playbook (None: any words)


# Brief 12 (7.1, 7.4 item 1): every playbook file has these sections; a file without them never loads.
SECTIONS = ("Use when", "Does NOT do", "Examples", "Change log")
MIN_EXAMPLES = 4
VERSION = re.compile(r"\d+\.\d+\.\d+")
ROUTED = re.compile(r"`([a-z][a-z0-9_]{1,40})`")


def section(text: str, title: str) -> str:
    """The body of one '## <title>' section ('' when absent)."""
    m = re.search(rf"^## {re.escape(title)}[^\n]*\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    return m[1].strip() if m else ""


def items(body: str) -> list:
    return [line for line in body.splitlines() if re.match(r"\s*(?:-|\d+\.)\s+\S", line)]


def parse(text: str) -> Playbook:
    """One playbook file's text -> Playbook; ValueError on any shape problem (a bad file never loads half)."""
    m = BLOCK.search(text)
    if not m:
        raise ValueError("no json block")
    spec = json.loads(m[1])
    if not isinstance(spec, dict) or not {"name", "version", "tests", "executor", "fields"} <= set(spec) <= {
            "name", "version", "tests", "executor", "fields", "cues"}:
        raise ValueError("json block keys must be name, version, tests, executor, fields (and optional cues)")
    if not NAME.fullmatch(str(spec["name"])) or not NAME.fullmatch(str(spec["executor"])):
        raise ValueError("bad name or executor")
    if not VERSION.fullmatch(str(spec["version"])):
        raise ValueError("version must be MAJOR.MINOR.PATCH")
    if not (isinstance(spec["tests"], list) and spec["tests"] and all(isinstance(t, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{1,60}", t) for t in spec["tests"])):
        raise ValueError("tests must list the suite case ids")
    cues = spec.get("cues")
    if cues is not None:
        if not isinstance(cues, str) or not cues:
            raise ValueError("cues must be a regex string")
        try:
            re.compile(cues)
        except re.error as exc:  # a bad pattern never loads
            raise ValueError(f"cues: {exc}") from None
    for title in SECTIONS:
        if not section(text, title):
            raise ValueError(f"missing section: {title}")
    if len(items(section(text, "Examples"))) < MIN_EXAMPLES:
        raise ValueError(f"fewer than {MIN_EXAMPLES} examples")
    if "NOT this playbook" not in section(text, "Examples"):
        raise ValueError("Examples need one 'NOT this playbook' case")
    if not items(section(text, "Does NOT do")):
        raise ValueError("Does NOT do lists no case")
    if not items(section(text, "Change log")):
        raise ValueError("Change log lists no version")
    fields = spec["fields"]
    if not isinstance(fields, dict):
        raise ValueError("fields must be an object")
    for key, f in fields.items():
        if not NAME.fullmatch(key) and not re.fullmatch(r"[a-z]", key):
            raise ValueError(f"bad field name {key!r}")
        if not isinstance(f, dict) or f.get("type") not in TYPES:
            raise ValueError(f"field {key}: unknown type")
        if f["type"] == "enum" and not (isinstance(f.get("choices"), list) and f["choices"]):
            raise ValueError(f"field {key}: enum needs choices")
        if set(f) - {"type", "required", "max", "choices", "private", "ask"}:
            raise ValueError(f"field {key}: unknown keys")
    return Playbook(spec["name"], spec["executor"], fields, text.strip(), spec["version"], tuple(spec["tests"]), cues)


def load(folder=FOLDER) -> dict:
    out = {}
    for path in sorted(Path(folder).glob("*.md")):
        if path.name == "README.md":
            continue
        pb = parse(path.read_text("utf-8"))
        if pb.name in out:
            raise ValueError(f"duplicate playbook {pb.name}")
        out[pb.name] = pb
    for pb in out.values():  # "Does NOT do" routes elsewhere only to playbooks that exist
        for other in ROUTED.findall(section(pb.text, "Does NOT do")):
            if other not in out or other == pb.name:
                raise ValueError(f"{pb.name}: Does NOT do names {other!r}, not another playbook")
    return out


# -- field checks: each returns the clean value or raises ValueError ---------------------------------------------------
def money(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("money")
    text = str(value).strip().lstrip("$").strip()
    text = re.sub(r"\s*(?:each|ea|/ea|per item|dollars?|bucks?|usd)$", "", text, flags=re.I)
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise ValueError("money") from None
    if not amount.is_finite() or not Decimal("0") < amount < Decimal("100000"):
        raise ValueError("money")
    return str(amount.quantize(Decimal("0.01")))


def plain(value, limit):
    if not isinstance(value, str):
        raise ValueError("text")
    value = " ".join(value.split())
    if not value or len(value) > limit or any(bad in value for bad in FORBIDDEN_TEXT) or INVISIBLE_RE.search(value):
        raise ValueError("text")
    return value


def _one(f, value, ctx):
    kind = f["type"]
    if kind == "text":
        return plain(value, int(f.get("max", 200)))
    if kind == "deal":  # a special's deal line: the one public text that may carry a price (content_model rule)
        value = " ".join(value.split()) if isinstance(value, str) else value
        if not isinstance(value, str) or len(value) > int(f.get("max", 60)) or special_text_problem(value, deal=True):
            raise ValueError("deal")
        return value
    if kind == "money":
        return money(value)
    if kind == "letter":
        from hass.newsletter import problem
        if problem(value):
            raise ValueError("letter")
        return list(value)
    if kind == "int":
        if isinstance(value, str) and value.strip().isdigit():
            value = int(value.strip())
        if type(value) is not int or not 0 <= value <= 100000:
            raise ValueError("int")
        return value
    if kind == "enum":
        value = value.strip().lower() if isinstance(value, str) else value
        if value not in f["choices"]:
            raise ValueError("enum")
        return value
    if kind == "date":
        return date.fromisoformat(str(value)).isoformat()
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError("bool")
        return value
    if kind == "product":
        if value not in ctx.get("product_ids", ()):
            raise ValueError("product")
        return value
    if kind == "special":
        if value not in ctx.get("special_ids", ()):
            raise ValueError("special")
        return value
    if kind == "photo":  # 1-based index into the photos this request holds
        if type(value) is not int or not 1 <= value <= len(ctx.get("photos", ())):
            raise ValueError("photo")
        return value
    if kind == "text_list":
        if not isinstance(value, list) or not value or len(value) > int(f.get("max", 8)):
            raise ValueError("text_list")
        return [plain(v, 120) for v in value]
    raise ValueError(kind)


def check(pb: Playbook, fields, ctx) -> tuple:
    """(clean, missing, problems). Unknown keys are ignored; a null value is simply absent."""
    clean, missing, problems = {}, [], []
    fields = fields if isinstance(fields, dict) else {}
    for key, f in pb.fields.items():
        value = fields.get(key)
        if value is None or value == "" or value == []:
            if f.get("required"):
                missing.append(key)
            continue
        try:
            clean[key] = _one(f, value, ctx)
        except (ValueError, TypeError):
            problems.append(key)
            if f.get("required"):
                missing.append(key)
    return clean, missing, problems


def question(pb: Playbook, missing) -> str | None:
    """The first missing field's own question, or None when that field has none."""
    for key in missing:
        ask = pb.fields[key].get("ask")
        if ask:
            return ask
    return None
