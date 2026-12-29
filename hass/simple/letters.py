"""Newsletter intake. Read words in order. A photograph can supply text, never a command."""
from __future__ import annotations

import re
import subprocess

from hass import media, newsletter
from hass.content_model import shop_today
from hass.simple import executors, playbooks

_LABEL = re.compile(r"(?:(?:please +)?(?:add|post|preview|update) +(?:the |this )?|(?:this week['’]s|weekly) +)?"
                    r"newsletter\b(?P<rest>.*)", re.I | re.S)
_PART = re.compile(r"(?:page +)?([1-4]) *(?:of|/) *([1-4])", re.I)
_HEADING_END = re.compile(r"^[ \t]*(?::|—|-|\r?\n)")
_SUBSCRIBER_QUESTION = re.compile(r"how many (?:newsletter )?subscribers\b[^\r\n]*\?", re.I)


def _read(data, mode):
    """Use Tesseract's page, paragraph and word boundaries. Never interpolate a missing word."""
    output = subprocess.run(["tesseract", "stdin", "stdout", "--psm", mode, "tsv"],
                            input=data, capture_output=True, timeout=12, check=True).stdout.decode("utf-8")
    paragraphs, block = [], None
    for line in output.splitlines()[1:]:
        fields = line.split("\t", 11)
        if fields[0] != "5":
            continue
        if len(fields) != 12 or not 82 <= float(fields[10]) <= 100 or not fields[11].strip():
            return None
        if block != fields[1:4]:
            paragraphs.append([])
            block = fields[1:4]
        paragraphs[-1].append(fields[11].strip())
    return [" ".join(p) for p in paragraphs] or None


def transcribe(data):
    """Require clear text and a second segmentation that reads every word the same way."""
    if not data:
        return None
    try:
        paragraphs = _read(data, "3")
        other = _read(data, "6") if paragraphs else None
        if other and " ".join(paragraphs) == " ".join(other):
            return paragraphs
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def take(conv, msg, now, text, state, last_try):
    from hass.simple import route
    label = _LABEL.fullmatch(text)
    batch = state.get("letter_batch") or {}
    if not label and not (batch and msg.attachments and not text):
        return None
    rest = label["rest"] if label else ""
    caption = rest.strip(" :.!-\n\t")
    heading = _HEADING_END.match(rest)
    if not msg.attachments and caption:
        # Honor a bare word as a photo label and a heading as a text label. Ordinary subscriber questions stay in chat.
        if not heading or _SUBSCRIBER_QUESTION.fullmatch(rest[heading.end():].strip()):
            return None
    if conv._paused():
        conv._reply("Changes are paused. Say 'resume changes' before asking for a preview.")
        return "paused"

    def ask(question, pending=None):
        if pending:
            state["letter_batch"] = pending
        else:
            state.pop("letter_batch", None)
        route._save(conv, msg.chat, state, now)
        conv._reply(question)
        return "question"

    day = shop_today(now).isoformat()
    if msg.attachments:
        numbered = _PART.fullmatch(caption)
        if caption and not numbered:
            return ask("Please send the photos in order with only “Newsletter” as the caption. I won't combine a caption with the letter.")
        if label and (not numbered or numbered[1] == "1"):
            batch = {}
        pages = batch.get("pages", [])
        total = int(numbered[2]) if numbered else batch.get("total") or msg.attachments
        if ((numbered and (int(numbered[1]) != len(pages) + 1 or msg.attachments != 1))
                or total != batch.get("total", total) or len(pages) + msg.attachments > total
                or total > media.MAX_PHOTOS_PER_MESSAGE):
            return ask("I couldn't confirm the page order. Please send the whole letter again, starting with page one.")
        stored = route._store_photos(conv, msg, now, last_try)
        if isinstance(stored, str):
            return stored
        pages = [*pages, *(row["sha256"] for row in stored)]
        if len(set(pages)) != len(pages):
            return ask("I received the same page twice. Please resend the complete letter in order.")
        if len(pages) < total:
            return ask(f"Please send newsletter page {len(pages) + 1}.", {"pages": pages, "total": total})
    elif not caption and state.get("letter_photos"):
        pages = state.pop("letter_photos")
    elif not caption:
        return ask(newsletter.ASK, {"pages": []})
    else:
        pages = []
        paragraphs = [line.strip() for line in rest[heading.end():].splitlines() if line.strip()]

    if pages:
        paragraphs = []
        for number, sha in enumerate(pages, 1):
            words = transcribe(route._web(conv, sha))
            if not words:
                return ask(f"I can't read every word on page {number}. Please send clearer photos in order or paste the letter.")
            paragraphs.extend(words)
    if why := newsletter.problem(paragraphs):
        return ask(why)
    fields = {"date": day, "paragraphs": paragraphs}
    book = conv.simple_brain.playbooks["newsletter"]
    ctx = {"source_letter": fields}
    clean, missing, bad = playbooks.check(book, fields, ctx)
    if bad or missing:
        return ask(newsletter.ASK)
    plan = executors.EXECUTORS[book.executor](clean, ctx)
    if "reply" in plan:
        return ask(plan["reply"])
    _, content = route.shop(conv, now)
    if any(row["date"] == day for row in content.store.get("newsletters", [])):
        return ask("There is already a newsletter for today. To replace it, undo that letter first.")
    request = {"turns": [{"owner": text}], "photos": []}
    if state.get("playbook") == book.name:
        request.update(playbook=book.name, card=state.get("card"))
    return route._draft(conv, msg, now, book, plan, clean, request, "", None, content.products)
