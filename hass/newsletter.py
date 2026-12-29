"""A website letter is a dated list of public paragraphs. Source images stay in owner media."""
from __future__ import annotations

import html
import re
import unicodedata
from datetime import date

from hass.content_model import (INVISIBLE_RE, SPECIAL_EMAIL_RE, SPECIAL_FORBIDDEN,
                                SPECIAL_LINK_RE, SPECIAL_PHONE_RE, iso_day)

OP = "store.add_newsletter"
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
    r"illegible|unreadable|unclear|inaudible)\b|\?\?|\[|\]|�", re.I)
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
        isinstance(item, dict) and set(item) == {"date", "paragraphs"} and iso_day(item["date"])
        and not problem(item["paragraphs"]) for item in letters)
        and all(a["date"] > b["date"] for a, b in zip(letters, letters[1:])))


def changed(record):
    return record.get("collection") == "store" and (
        (record.get("before") or {}).get("newsletters") != (record.get("after") or {}).get("newsletters"))


def _articles(letters):
    articles = []
    for index, item in enumerate(letters):
        day = date.fromisoformat(item["date"])
        anchor = f"letter-{day}" if index else "letter"
        paragraphs = "".join(f"<p>{html.escape(p, quote=False)}</p>" for p in item["paragraphs"])
        articles.append(
            f'<article class="newsletter-letter" id="{anchor}" aria-labelledby="date-{day}" data-letter="{day}">'
            f'<div class="letter-byline"><p class="label">FROM MICHAEL</p><h2 id="date-{day}">'
            f'<time datetime="{day}">{day:%B %-d, %Y}</time></h2></div>'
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
