"""AGE-2149: the simple path's till lookup, read only, from the till desk's saved copy; when ONE item answers, the desk reads that
item again first (chat.TillDesk.one_now). Never a write.

G's 12-08 handset test: "How many in stock?" about a listed pasta got "I can't find anything like that in the till."
twice, because the till desk only matches a name exactly or one holding EVERY word asked, and the till names that item
more briefly than the website does. Here the words of what he asked AND of the website product he is talking about (its name and brand)
are matched against the till's item names, and the items sharing the most words are quoted with their counts. A failed
lookup says what was searched and what he can do next.
"""
from __future__ import annotations

import re

from hass import voice
from hass.clover import chat as till_chat, reads
from hass.clover.mapper import format_money, format_quantity, norm_name

STOP = frozenset("the and for with our some any box bag jar pack can bottle item items".split())
MAX_SHOWN = 3


def words(text) -> set:
    """The comparable words of a name: 3+ letters, no filler, a plain plural taken as its singular."""
    out = set()
    for w in re.findall(r"[^\W_]+", norm_name(text or "")):
        if len(w) >= 3 and w not in STOP:
            out.add(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def matches(terms, items) -> list:
    """The till items sharing the most words with the search terms (visible ones first; hidden only when none is visible)."""
    want = set().union(*(words(t) for t in terms if t)) if terms else set()
    if not want:
        return []
    for pool in ([i for i in items if not i.hidden], [i for i in items if i.hidden]):
        scored = [(len(want & words(i.name)), i) for i in pool]
        best = max((s for s, _ in scored), default=0)
        if best:
            return sorted((i for s, i in scored if s == best), key=lambda i: norm_name(i.name))
    return []


def count(item, short=False) -> str:
    if item.stock is None:
        return "no count" if short else "the till keeps no count for it"
    if item.stock < 0:
        q = format_quantity(item.stock)
        return f"{q} (below zero, count not kept)" if short else f"the till shows {q}, below zero, so its count isn't being kept up to date"
    return f"{format_quantity(item.stock)} in the till"


def price(item) -> str:
    if item.price_type == "VARIABLE":
        return "no fixed price, it is typed at the register"
    if item.price_cents is None:
        return "I can't confirm the price because the till is missing the amount"
    amount = format_money(item.price_cents)
    if item.price_type == "PER_UNIT":
        unit = (item.unit_name or "").strip()
        if not unit:
            return "I can't confirm how it rings up because the till is missing the unit"
        return f"{amount} per {unit} on the till"
    return f"{amount} each on the till"


def _line(item, short=False, say=count) -> str:
    said = price(item) if say is price else count(item, short)
    return f"{voice.quote(item.name)}: {said}" + (" (hidden on the till)" if item.hidden else "")


NEXT = "If that's not it, tell me the name the till uses and I'll look again."


def answer(desk, question, item, also, now) -> str:
    """The reply to a till question. `item` is what he asked about (the model's words), `also` the website product's
    name and brand when the request is about a listed product."""
    if question == "low" or not (item or also):
        return desk.answer(("low",), now)
    snapshot, reachable = desk._snapshot()
    if snapshot is None:
        return till_chat.NEVER_READ if reachable else till_chat.DOWN_NO_DATA
    searched, say = item or also[0], price if question == "price" else count
    found = (reads.exact(item, snapshot) if item else []) or matches([item, *also], snapshot.items)
    note = ""
    if len(found) == 1:
        saved = found[0]
        snapshot, reachable = desk.one_now(saved, snapshot, reachable, now)
        found = [i for i in snapshot.items if i.id == saved.id]
        note = reads.changed(searched, saved, snapshot, voice.quote)
    state, label = reads.freshness(snapshot, now, reachable)
    if state == "too-old":
        return label
    if not found:
        body = (f"I looked in the till (Clover) for {voice.quote(searched)} and found nothing with those words. "
                "If the till calls it something else, tell me that name and I'll look again.")
    elif len(found) == 1 and (note or norm_name(found[0].name) == norm_name(searched)):
        body = note + _line(found[0], say=say) + "."
    elif len(found) == 1:
        body = f"I looked in the till (Clover) for {voice.quote(searched)}. The closest is {_line(found[0], say=say)}. {NEXT}"
    else:
        more = f" And {len(found) - MAX_SHOWN} more." if len(found) > MAX_SHOWN else ""
        body = (f"I looked in the till (Clover) for {voice.quote(searched)}. Closest: "
                + "; ".join(_line(i, short=True, say=say) for i in found[:MAX_SHOWN]) + "." + more + " " + NEXT)
    return reads._wrap(state, label, body)
