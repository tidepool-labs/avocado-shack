"""Read-only presentation of reconciled sales (AGE-596 T016). A gap cannot supply a zero."""
from datetime import time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from html import escape

from . import access, coverage, movement, periods, sales, sales_source
from .display import dates, intervals, money, number, table, when

LABELS = {"net": "Net item sales", "orders": "Completed orders", "average": "Average sale",
          "merchandise": "Merchandise sales", "discounts": "Discounts", "refunds": "Merchandise refunds",
          "units": "Units sold", "returned_units": "Units returned", "net_units": "Net units"}
EMPTY = "Not available"


def read(grant, sources, now):
    """The console supplies only a till. No approved sales feed means an explicit refusal."""
    access.require(grant)
    reader = sources.get("sales")
    projection = sales_source.current() if reader is None else reader.projection()
    q = projection.qualification
    if projection.refused is not None or not q.source or q.currency != "USD" or q.as_of is None:
        return None
    if q.as_of > now or any(end > q.as_of for _, end in q.spans):
        return None
    return projection


def source(projection, now):
    q = projection.qualification
    state = coverage.freshness(q.as_of, now, q.ceiling)
    return (f'<p class="note">Sales source · {escape(q.source)} · last update {when(q.as_of)} '
            f'({state}). Money in US dollars.</p>')


def summary(grant, projection, key, now):
    access.require(grant)
    if projection is None:
        msg = "<p>Not available: no qualified sales source. The till snapshot records stock counts.</p>"
    else:
        net = sales.figures(projection, sales.bounds(key, projection, now), now)["net"]
        msg = (f"<p>Net item sales · <strong>{_value(net.name, net.value, net.coverage)}</strong></p>"
               f"<p>{dates(net.coverage)}</p>{source(projection, now)}")
    return (f'<section class="card" aria-label="Sales"><h2>Sales</h2>{msg}'
            f'<a href="sells?period={key}&amp;view=sales">View sales</a></section>')


def _format(name, value):
    if name in sales.UNIT_FIGURES:
        return ", ".join(f"{number(n)} {escape(unit)}" for unit, n in value) or "0"
    return str(value) if name == "orders" else money(value)


def _value(name, value, cov):
    if cov is None:
        return "Not applicable"
    if value is None:
        return escape(cov.reason or EMPTY) if coverage.quotable(cov) else EMPTY
    return _format(name, value) + (" (partial)" if cov.gaps else "")


def _change(f):
    if f.prior_coverage is None:
        return "Not applicable"
    if f.value is None or f.prior is None or f.coverage.gaps or f.prior_coverage.gaps:
        return "Not compared"
    changes = f.comparison if f.name in sales.UNIT_FIGURES else [(None, f.comparison)]
    values = []
    for unit, comparison in changes:
        if comparison.state != "compared":
            return "Not compared · different basis"
        diff = comparison.change
        value = f"{number(diff)} {escape(unit)}" if unit else _format(f.name, diff)
        percent = comparison.percent
        change = "no positive baseline" if percent is None else f"{percent.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}%"
        values.append(("+" if diff >= 0 else "") + f"{value} ({change})")
    return ", ".join(values) or "No units in either period"


def _figures(figures):
    rows = []
    for name in sales.FIGURES:
        f = figures[name]
        span = dates(f.coverage)
        if f.prior_coverage:
            span += "<br>Earlier · " + dates(f.prior_coverage)
        rows.append((LABELS[name], _value(name, f.value, f.coverage), _value(name, f.prior, f.prior_coverage),
                     _change(f), span))
    return (table("Sales figures", ("Measure", "This period", "Earlier", "Change", "Coverage (Pacific)"), rows)
            + "<p>Net item sales exclude tax, tips and fees. Average sale divides net item sales by completed orders.</p>")


def _plot(points, grain, labels):
    """A small overview above the exact table. Zero is a tick. Missing time has no bar."""
    amounts = [p.net for p in points if p.net is not None]
    if not any(amounts) or not 2 <= len(points) <= 72:
        return ""
    high, low = max(0, *amounts), min(0, *amounts)
    unit = Decimal(100) / (high - low)
    zero = high * unit
    width = len(points) * 12
    marks = [f'<line x1="0" y1="{zero:.3f}" x2="{width}" y2="{zero:.3f}"/>']
    for index, point in enumerate(points):
        x = index * 12 + 2
        if point.net is None:
            marks.append(f'<path class="gap" d="M{x} 45l8 10m0 -10l-8 10"/>')
            continue
        if point.net == 0:
            marks.append(f'<line class="quiet" x1="{x}" x2="{x + 8}" y1="{zero:.3f}" y2="{zero:.3f}"/>')
            continue
        height = abs(point.net) * unit
        y = zero if point.net < 0 else zero - height
        kind = "negative" if point.net < 0 else "positive"
        marks.append(f'<rect class="{kind}" x="{x}" y="{y:.3f}" width="8" height="{height:.3f}" rx="1"/>')
    partial = " · partial" if any(p.net is None or p.coverage.gaps for p in points) else ""
    return (f'<figure class="trend"><figcaption>Net item sales by {grain}{partial}</figcaption>'
            f'<svg aria-hidden="true" focusable="false" viewBox="0 -4 {width} 108" preserveAspectRatio="none">'
            + "".join(marks) + '</svg>'
            + f'<div><span>{labels[0]}</span><span>{labels[-1]}</span></div></figure>')


def _chart(points, grain, net):
    """Show the actual covered part of each bucket. The length of a bar repeats its written amount."""
    if net.value is None:
        return "<p>Sales chart unavailable.</p>"
    shown = [p.net for p in points if p.net is not None]
    scale = max((abs(value) for value in shown), default=0)
    rows = []
    for p in points:
        label = p.bucket.local.strftime({"hour": "%H:%M %Z", "day": "%a %Y-%m-%d", "month": "%b %Y"}[grain])
        if p.net is None:
            rows.append((label, "Gap", EMPTY, intervals((p.bucket,))))
            continue
        kind = "neg" if p.net < 0 else "pos"
        meter = (f'<meter class="{kind}" min="0" max="{scale}" value="{abs(p.net)}" aria-hidden="true"></meter>'
                 if p.net else "")
        count = EMPTY if p.orders is None else _value("orders", p.orders, p.coverage)
        rows.append((label, _value("net", p.net, p.coverage) + meter, count,
                     dates(p.coverage)))
    description = "Partial subtotal" if net.coverage.gaps else "Total"
    plot = _plot(points, grain, [row[0] for row in rows])
    key = "Below the line is negative. A dash means zero and a cross means a gap. " if plot else ""
    return (f"<p>{description} · <strong>{money(net.value)}</strong> in net item sales.</p>" + plot +
            f'<p class="note">{key}The table gives exact times and amounts for the covered intervals.</p>' +
            table(f"Net item sales by {grain}", ("Pacific", "Net item sales", "Orders", "Coverage"), rows))


def _reached(spans, by):
    """Hours or weekdays touched by *any part* of these UTC intervals, including the repeated hour."""
    seen = set()
    size = 24 if by == "hour" else 7
    for span in spans:
        cursor = span.start
        while cursor < span.end and len(seen) < size:
            local = cursor.astimezone(periods.PACIFIC)
            seen.add(local.hour if by == "hour" else local.weekday())
            cursor = cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return seen


def _profile(result, day=None):
    title, column = ("By hour of day", "Hour (Pacific)") if result.by == "hour" else ("By weekday", "Weekday")
    if result.state != "shown":
        return f"<p>{title} · {escape(result.reason or EMPTY)}</p>"
    counted = _reached(result.coverage.spans, result.by)
    missed = _reached(result.coverage.gaps, result.by)
    rows = []
    for slot in result.slots:
        i = slot.index
        label = f"{i:02d}:00" if result.by == "hour" else sales.WEEKDAYS[i]
        if i not in counted:
            missing = "Gap" if i in missed else "Outside period"
            if result.by == "hour" and day and periods.local_instant(day, time(i)).astimezone(periods.PACIFIC).hour != i:
                missing = "Not applicable · clocks moved forward"
            rows.append((label, missing, ""))
            continue
        partial = " (partial)" if i in missed else ""
        rows.append((label, money(slot.net) + partial, EMPTY if slot.orders is None else str(slot.orders) + partial))
    return table(title, (column, "Net item sales", "Orders"), rows)


def _ranking(result, names):
    caption = ("Items" if result.by == "item" else "Categories") + " by net item sales"
    if result.state != "shown":
        return f"<p>{caption} · {escape(result.reason or EMPTY)}</p>"
    rows = [(escape(names.get(r.key, "Item outside current list") if result.by == "item" else r.key),
             money(r.net) + (" (partial)" if result.coverage.gaps else ""), str(r.lines)) for r in result.rows]
    body = table(caption, ("Highest to lowest", "Net item sales", "Lines"), rows) if rows else f"<p>{caption} · no lines.</p>"
    if result.unattributed_lines:
        body += (f"<p>Included in net item sales but missing an item link · {result.unattributed_lines} "
                 f"lines worth {money(result.unattributed_cents)}.</p>")
    return body


def _rounded(value):
    rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return "under 0.01" if value > 0 and rounded == 0 else number(rounded)


def _slow(result):
    if result.state != "shown":
        return f"<h3>Slow movers</h3><p>Unavailable · {escape(result.reason or EMPTY)}</p>"
    basis = "Partial sales coverage" if result.coverage.gaps else "Sales coverage"
    parts = ["<h3>Slow movers</h3>",
             f'<p>Gross units per 24 hours over {_rounded(result.days)} covered days. '
             'Lowest rate first within each unit. Only items currently available and counted are compared.</p>',
             f'<p class="note">{basis} · {dates(result.coverage)}</p>']
    if result.rows:
        parts.append(table("Slow movers", ("Item", "Unit", "Sold", "Per day"),
                           [(escape(r.name), escape(r.unit), number(r.units), _rounded(r.per_day)) for r in result.rows]))
    if not result.rows and not result.unsold and not result.uncertain:
        parts.append("<p>No eligible items in this snapshot.</p>")
    for reason, group in (("No recorded sales linked to these items in the covered dates", result.unsold),
                          ("Item history or units could not be verified throughout the covered dates", result.uncertain)):
        if group:
            parts.append(f"<details><summary>{reason}</summary><ul>"
                         + "".join(f"<li>{escape(name)}</li>" for _, name in group) + "</ul></details>")
    return "".join(parts)


_WHY = {"no-sales-source": "No sales source", "units-not-reconciled": "Units did not reconcile",
        "history-incomplete": "Incomplete history", "unit-uncertain": "Unit uncertain", "no-demand": "No linked sales",
        "no-count": "No count", "counts-not-quoted": "Count withheld"}


def _runway(view, projection, now):
    window = movement.demand_window(now)
    found = movement.runways(view, projection, now)
    estimates, others = [], {}
    for item in view.items:
        if not item.actionable:
            continue
        row = found[item.key]
        if row.state == "estimate":
            estimates.append((escape(item.name), f"{number(item.on_hand)} {escape(item.unit)}",
                              _rounded(row.per_day), _rounded(row.days)))
        else:
            reason = "Out of stock" if row.state == "out" else _WHY[row.reason]
            others.setdefault(reason, []).append(item.name)
    parts = ["<h3>Days of stock left · estimate</h3>",
             f"<p>Current count divided by average daily units sold over the 28 completed Pacific days "
             f"from {intervals((window,))}. Returns do not reduce demand.</p>"]
    if estimates:
        parts.append(table("Estimated days left", ("Item", "Count", "Units per day", "Days left"), estimates))
    else:
        parts.append("<p>No estimate available.</p>")
    for why, items in sorted(others.items()):
        parts.append(f"<details><summary>{why} · {len(items)}</summary><ul>"
                     + "".join(f"<li>{escape(name)}</li>" for name in items) + "</ul></details>")
    return "".join(parts)


def _demand(view, projection, span, now):
    if view is None or view.state != "shown" or not view.counts_quoted:
        return "<h3>Slow movers and stock estimates</h3><p>Unavailable without a usable till snapshot.</p>"
    return (_slow(movement.slow_movers(view, projection, span.current, now))
            + _runway(view, projection, now))


def render(grant, sources, view, key, now):
    projection = read(grant, sources, now)
    if projection is None:
        return ("<p>No qualified sales source is connected. Sales, slow movers and days of stock left "
                "need reconciled sales records.</p>"
                f'<p><a href="sells?period={key}">See changes in till counts</a></p>')
    stamp = source(projection, now)
    span = sales.bounds(key, projection, now)
    figures = sales.figures(projection, span, now)
    net = figures["net"]
    if not coverage.quotable(net.coverage):
        return stamp + "<p>The sales update time cannot be verified. Figures are withheld.</p>"
    names = {i.key: i.name for i in view.items} if view and view.state == "shown" else {}
    day = now.astimezone(periods.PACIFIC).date() if key == "today" else None
    return "\n".join((
        stamp, '<details><summary>Sales figures and comparison</summary>' + _figures(figures) + '</details>',
        _chart(sales.series(projection, span, now) if net.value is not None else (), span.grain, net),
        _demand(view, projection, span, now),
        f'<p class="note">Ranking and timing coverage · {dates(net.coverage)}</p>',
        *(_ranking(sales.ranking(projection, span.current, now, by), names) for by in sales.RANK_BY),
        *(_profile(sales.profile(projection, span.current, now, by), day) for by in sales.PROFILE_BY)))
