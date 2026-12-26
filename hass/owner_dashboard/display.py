"""Formatting shared by the private shop pages. A repeated wall time needs its offset."""
from datetime import timedelta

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
