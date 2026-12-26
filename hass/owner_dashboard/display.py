"""Formatting shared by the private shop pages. A repeated wall time needs its offset."""
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from html import escape

from hass.clover.mapper import format_money

from .periods import PACIFIC


def when(moment):
    local = moment.astimezone(PACIFIC)
    precision = "microseconds" if local.microsecond else "seconds" if local.second else "minutes"
    return f"{local.date()} {local.time().isoformat(timespec=precision)} {local:%Z}"


def intervals(spans):
    return ", ".join(f"{when(s.start)} to {when(s.end)}" for s in spans)


def duration(parts):
    """Elapsed time without rounding an uncovered part of a period away."""
    elapsed = sum((p.end - p.start for p in parts), timedelta())
    hours, rest = divmod(elapsed // timedelta(seconds=1), 3600)
    minutes, secs = divmod(rest, 60)
    words = [f"{value}{unit}" for value, unit in ((hours, "h"), (minutes, "m"), (secs, "s")) if value]
    return " ".join(words) or "under 1s"


def money(cents):
    rounded = int(Decimal(cents).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return ("-" if rounded < 0 else "") + format_money(abs(rounded))


def number(amount):
    if not amount:
        return "0"
    text = format(amount, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def table(caption, headers, rows):
    """The first field labels its row. Callers supply HTML cells, escaping source text at the point of use."""
    head = "".join(f'<th scope="col">{escape(name)}</th>' for name in headers)
    body = "".join(f'<tr><th scope="row">{label}</th>' + "".join(f"<td>{v}</td>" for v in cells) + "</tr>"
                   for label, *cells in rows)
    return (f'<div class="table-scroll" role="region" aria-label="{escape(caption)}" tabindex="0">'
            f'<table class="report"><caption>{escape(caption)}</caption><thead><tr>{head}</tr></thead>'
            f'<tbody>{body}</tbody></table></div>')


def dates(cov):
    if not cov.spans:
        return escape(cov.reason or "No coverage")
    parts = intervals(cov.spans)
    if cov.gaps:
        parts += ". Gaps from " + intervals(cov.gaps)
    return parts
