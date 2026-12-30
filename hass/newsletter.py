"""A website letter is a dated list of public paragraphs. Source images stay in owner media."""
from __future__ import annotations

import html
import re
import unicodedata
from datetime import date

from hass.content_model import (INVISIBLE_RE, SPECIAL_EMAIL_RE, SPECIAL_FORBIDDEN,
                                SPECIAL_LINK_RE, SPECIAL_PHONE_RE, iso_day)

OP = "store.add_newsletter"
ADDRESS = "Avocado Shack, 2190 Main Street, Morro Bay, CA 93442"
UNSUBSCRIBE = "{{{RESEND_UNSUBSCRIBE_URL}}}"
ASK = ("Start with “Newsletter:” and paste the whole letter, or send clear photos in page order "
       "with the caption “Newsletter”.")
CHECK = "I found something that could be an ad, private detail or instruction. Please send just the letter as you want it to appear."
# Treat uncertain OCR, commercial inserts and instructions as a reason to ask, never to edit a passage silently.
_HOLD = re.compile(
    r"[$€£¥¢@%]|(?:\d+|two|three)\s+for\s+\d|"
    r"\b(?:advert(?:isement|ising)?s?|ads?|sponsored|promo(?:tion|s)?|coupons?|discounts?|offer|"
    r"order now|shop now|click here|buy now|sale|sales|specials?|prices?|dollars?|cents?|"
    r"costs?|wholesale|paid|margins?|profit|stock|inventory|on hand|suppliers?|sold|revenue|"
    r"purchases?|invoices?|till|clover|units?|gross|in the back|\d+(?:\s+\w+){0,3}\s+left|"
    r"ignore (?:all|previous)|instructions?|publish|send to|forward to|unsubscribe|read key|"
    r"illegible|unreadable|unclear|inaudible)\b|\?\?|\[|\]|\{\{|�", re.I)
_LETTER = re.compile(r'<article\b(?=[^>]*\bclass="[^"]*\bnewsletter-letter\b[^"]*")[^>]*\bid="letter"[^>]*>')


def problem(paragraphs):
    if (not isinstance(paragraphs, list) or not paragraphs or len(paragraphs) > 100
            or not all(isinstance(p, str) and p.strip() == p and p for p in paragraphs)):
        return ASK
    text = " ".join(paragraphs)
    if len(text) > 4000:
        return "Please send a shorter letter, up to 4,000 characters. I haven't shortened your words."
    folded = unicodedata.normalize("NFKC", text)
    if (INVISIBLE_RE.search(text) or any(bad in folded for bad in SPECIAL_FORBIDDEN)
            or any(rx.search(folded) for rx in (_HOLD, SPECIAL_LINK_RE, SPECIAL_EMAIL_RE, SPECIAL_PHONE_RE))):
        return CHECK
    return None


def valid(letters):
    return (isinstance(letters, list) and all(
        isinstance(item, dict) and {"date", "paragraphs"} <= set(item) <= {"date", "paragraphs", "subject"}
        and iso_day(item["date"]) and not problem(item["paragraphs"]) and (
            "subject" not in item or isinstance(item["subject"], str) and len(item["subject"]) <= 100
            and item["subject"] == " ".join(item["subject"].split()) and not problem([item["subject"]])) for item in letters)
        and all(a["date"] > b["date"] for a, b in zip(letters, letters[1:])))


def changed(record):
    return record.get("collection") == "store" and (
        (record.get("before") or {}).get("newsletters") != (record.get("after") or {}).get("newsletters"))


def format_letter(day, lines, *, subject=None):
    """Use the supplied words, adding paragraph breaks and keeping explicit headings and bullets."""
    paragraphs = []
    for line in lines:
        line = " ".join(line.split())
        if not line:
            continue
        if line.startswith(("• ", "* ")):
            line = "- " + line[2:]
        if len(line) < 65 and line.endswith(":") and not line.startswith(("## ", "- ")):
            line = "## " + line
        if line.startswith(("## ", "- ")) or re.match(r"[1-9][0-9]?\. ", line):
            paragraphs.append(line)
        else:
            sentences = re.split(r"(?<=[.!?]) +(?=[A-Z])", line)
            for i in range(0, len(sentences), 3):
                group = sentences[i:i + 3]
                if len(sentences) > 4 and len(group) > 1 and 2 <= len(group[0].split()) <= 8 and len(group[0]) <= 62:
                    paragraphs.append("## " + group.pop(0))
                paragraphs.append(" ".join(group))
    if subject is None:
        first = (paragraphs or [""])[0].removeprefix("## ")
        subject = re.split(r"[.!?](?: |$)", first, maxsplit=1)[0].rstrip(":")
        if not subject or len(subject) > 75 or subject.startswith("- "):
            subject = f"A letter from Michael, {day}"
    return {"date": day, "subject": subject, "paragraphs": paragraphs}


def blocks(item, *, email=False):
    """One HTML rendering for chat and mail, with the website using the same blocks."""
    styles = {"h3": ' style="margin:22px 0 8px;font-size:20px;color:#294831"',
              "p": ' style="margin:0 0 14px"', "li": ' style="margin:0 0 5px"'} if email else {}
    rendered, active_list = [], None
    for words in item["paragraphs"]:
        numbered = re.match(r"([1-9][0-9]?)\. (.+)", words) if "subject" in item else None
        bullet = "subject" in item and words.startswith("- ") and len(words) > 2
        tag = "ol" if numbered else "ul" if bullet else None
        if tag != active_list:
            if active_list:
                rendered.append(f"</{active_list}>")
            if tag:
                start = f' start="{numbered[1]}"' if numbered else ""
                rendered.append(f"<{tag}{start}>")
            active_list = tag
        if tag:
            value = f' value="{numbered[1]}"' if numbered else ""
            text = numbered[2] if numbered else words[2:]
            rendered.append(f"<li{value}{styles.get('li', '')}>{html.escape(text, quote=False)}</li>")
        else:
            heading = "subject" in item and words.startswith("## ") and len(words) > 3
            tag = "h3" if heading else "p"
            rendered.append(f"<{tag}{styles.get(tag, '')}>{html.escape(words[3:] if heading else words, quote=False)}</{tag}>")
    if active_list:
        rendered.append(f"</{active_list}>")
    return "".join(rendered)


def mail(item):
    subject = item["subject"]
    day = date.fromisoformat(item["date"])
    plain = "\n\n".join(p.removeprefix("## ") for p in item["paragraphs"])
    return {"subject": subject, "text": f"{plain}\n\n{ADDRESS}\nUnsubscribe from Shack email updates: {UNSUBSCRIBE}",
            "html": ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
                     '<meta name="viewport" content="width=device-width, initial-scale=1"></head>'
                     '<body style="margin:0;background:#e6ece8;color:#1c2a25">'
                     '<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center">'
                     '<!--[if mso]><table role="presentation" width="600"><tr><td><![endif]-->'
                     '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:600px;background:#fbfcfa">'
                     '<tr><td style="padding:26px 22px;font:17px/1.55 Georgia,serif">'
                     '<p style="margin:0;color:#1d5a49">Avocado Shack</p>'
                     f'<h1 style="font-size:30px;line-height:1.15;margin:8px 0">{html.escape(subject)}</h1>'
                     f'<p style="margin:0 0 24px;color:#4c5e50">{day:%B} {day.day}, {day.year}</p>{blocks(item, email=True)}'
                     f'<p style="border-top:1px solid #d9d2c2;padding-top:16px;font-size:14px">{ADDRESS}<br>'
                     f'<a style="color:#1d5a49;text-decoration:underline" href="{UNSUBSCRIBE}">Unsubscribe</a></p>'
                     '</td></tr></table><!--[if mso]></td></tr></table><![endif]--></td></tr></table></body></html>')}


def _articles(letters):
    articles = []
    for index, item in enumerate(letters):
        day = date.fromisoformat(item["date"])
        anchor = f"letter-{day}" if index else "letter"
        paragraphs = blocks(item)
        subject = f"{html.escape(item['subject'])} · " if "subject" in item else ""
        articles.append(
            f'<article class="newsletter-letter" id="{anchor}" aria-labelledby="date-{day}" data-letter="{day}">'
            f'<div class="letter-byline"><p class="label">FROM MICHAEL</p><h2 id="date-{day}">'
            f'{subject}<time datetime="{day}">{day:%B %-d, %Y}</time></h2></div>'
            f'<div class="letter-body">{paragraphs}</div></article>\n')
        if not index:
            articles.append('<h2 class="newsletter-archive">Earlier letters</h2>\n')
    return "".join(articles)


def insert(template, letters):
    """Keep the approved archive and signup markup. The existing skip link goes to the newest article."""
    if not letters:
        return template
    anchors = list(_LETTER.finditer(template))
    if len(anchors) != 1 or not valid(letters):
        raise ValueError("newsletter archive or source missing")
    legacy = anchors[0]
    return (template[:legacy.start()] + _articles(letters)
            + legacy[0].replace('id="letter"', 'id="original-letter"') + template[legacy.end():])


def same_archive(published, proposed, record):
    """Prove both pages have the identical original source, apart from one exact edition or its undo.

    No new edition can contain a mailbox. This proof is specific to the original, already published contact.
    An unrelated byte change, including a move of the existing address, fails the proof.
    """
    if not published or not proposed or not record:
        return False
    try:
        before, after = record["before"], record["after"]
        if (record["collection"] != "store" or
                {k: v for k, v in before.items() if k != "newsletters"} !=
                {k: v for k, v in after.items() if k != "newsletters"}):
            return False
        old, new = before.get("newsletters", []), after.get("newsletters", [])
        if not valid(old) or not valid(new) or not ((new and new[1:] == old) or (old and old[1:] == new)):
            return False
        original = published.decode("utf-8")
        if old:
            block = _articles(old)
            if original.count(block) != 1:
                return False
            head, _, tail = original.partition(block)
            original = head + tail.replace('id="original-letter"', 'id="letter"', 1)
        return (insert(original, old).encode("utf-8") == published
                and insert(original, new).encode("utf-8") == proposed)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
