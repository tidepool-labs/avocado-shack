"""Owner-only cost and margin views. All figures refer to the same pair of source reads."""
from decimal import Decimal, ROUND_HALF_UP
from html import escape

from . import access, coverage, margin, sales, sales_views
from .display import dates, money, table, when


def _percent(ratio):
    if ratio is None:
        return "No positive sales base"
    return f"{(ratio * 100).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}%"


def _totals(got):
    if not got.lines:
        return "<p>No lines in the covered dates. Margin is unavailable.</p>"
    part = "Partial · costed lines only" if got.gaps or got.sales_coverage.gaps else "Whole shop"
    if not got.costed:
        return (f"<p>No matched costs · 0 of {got.lines} lines. "
                f"Uncovered net sales {money(got.uncovered_cents)}. Profit and margin are unavailable.</p>")
    return (f"<p><strong>{part}</strong> · {got.costed} of {got.lines} lines. "
            f"Uncovered net sales {money(got.uncovered_cents)}.</p>"
            f'<ul class="tally"><li>Covered sales<strong>{money(got.revenue_cents)}</strong></li>'
            f"<li>Cost of goods<strong>{money(got.cost)}</strong></li>"
            f"<li>Gross profit<strong>{money(got.profit)}</strong></li>"
            f"<li>Weighted margin<strong>{_percent(got.margin)}</strong></li></ul>")


def _details(got, view):
    names = {i.key: i.name for i in view.items} if view and view.state == "shown" else {}
    parts = []
    if got.items:
        rows = [(escape(names.get(m.item, f"Unlisted item {n}")), m.lines, money(m.revenue_cents),
                 money(m.cost), money(m.profit), _percent(m.margin)) for n, m in enumerate(got.items, 1)]
        parts.append(table("Costed items", ("Item", "Lines", "Net sales", "Cost", "Gross profit", "Margin"), rows))
    if got.gaps:
        parts.append(table("Without a matched cost", ("Reason", "Lines", "Net sales"),
                           [(escape(g.reason), g.lines, money(g.revenue_cents)) for g in got.gaps]))
    return "".join(parts)


def _comparison(got, projection, book, span, now):
    if span.prior is None:
        return "<p>Earlier period · not applicable.</p>"
    earlier = margin.margin(projection, book, span.prior, now)
    result = coverage.compare(got.shop_margin, earlier.shop_margin, got.sales_coverage, earlier.sales_coverage)
    if result.state != "compared":
        return "<p>No comparison. Both periods need full coverage and positive net sales.</p>"
    change = (result.change * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return (f"<p>Earlier · {dates(earlier.sales_coverage)} · {_percent(earlier.shop_margin)}. "
            f"Change of {change:+} percentage points.</p>")


def _report(grant, sources, projection, key, now, *, details=False, view=None):
    access.require(grant)
    if projection is None:
        return "<p>Not available · margin needs qualified sales and dated purchase costs.</p>"
    reader = sources.get("costs")
    book = margin.current_costs() if reader is None else reader.book()
    span = sales.bounds(key, projection, now)
    got = margin.margin(projection, book, span.current, now)
    if got.state == "unavailable":
        return f"<p>Not available · {escape(got.reason)}.</p>"
    stamp = (sales_views.source(projection, now)
             + f'<p class="note">Cost source · {escape(book.qualification.source)} · last update {when(got.cost_as_of)} '
               f'({got.cost_freshness}).</p>')
    html = stamp + f"<p>Sales coverage · {dates(got.sales_coverage)}</p>" + _totals(got)
    if details and got.lines:
        html += (_details(got, view) + _comparison(got, projection, book, span, now)
                 + "<p>Gross profit subtracts cost of goods from covered net sales. Weighted margin divides "
                   "that profit by covered net sales. Each amount is rounded for display.</p>")
    return html


def summary(grant, sources, projection, key, now):
    return ('<section class="card" aria-label="Cost and margin"><h2>Cost and margin</h2>'
            + _report(grant, sources, projection, key, now)
            + f'<a href="sells?period={key}&amp;view=margin">View costs and gaps</a></section>')


def render(grant, sources, view, key, now):
    return _report(grant, sources, sales_views.read(grant, sources, now), key, now, details=True, view=view)
