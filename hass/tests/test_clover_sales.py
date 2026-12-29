"""AGE-7674: Clover orders as dashboard sales events. Invented orders, a FAKE key, no network.
Run: python3 -B -m unittest hass.tests.test_clover_sales

The expected totals are written by hand. Believable bugs caught: a refund counted with its tax; a refund booked to the sale's day; a weighed
line counted at the price of one pound; a gift card counted as sales; an open or test order counted; a customer, card or employee field let
through; a range Clover would cut short; an order missed because a register changed another one between two pages; a part of a line that came
back counted as the whole line; a missing weight taken for one piece; a money path or a write reachable with the sales key.
"""
import json
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

from hass.clover import client as cl
from hass.clover import sales
from hass.clover.credential import Token
from hass.owner_dashboard import sales_source
from hass.owner_dashboard.periods import Range
from hass.tests.test_clover_client import BASE, FAKE_TOKEN, MID, NoNetwork
from hass.clover.transport import ReplayTransport


def ms(*at):
    return int(datetime(*at, tzinfo=timezone.utc).timestamp() * 1000)


START, END = ms(2026, 12, 2, 8), ms(2026, 12, 4, 8)      # Pacific Dec 2 and Dec 3
DEC2 = Range(datetime(2026, 12, 2, 8, tzinfo=timezone.utc), datetime(2026, 12, 3, 8, tzinfo=timezone.utc))
DEC3 = Range(datetime(2026, 12, 3, 8, tzinfo=timezone.utc), datetime(2026, 12, 4, 8, tzinfo=timezone.utc))
AS_OF = datetime(2026, 12, 4, 8, tzinfo=timezone.utc)
NOW = AS_OF + timedelta(minutes=5)


def line(lid, price, gross=None, net=None, **more):
    gross = price if gross is None else gross
    return {"id": lid, "item": {"id": "FAKEITEM00001"}, "name": "Invented", "price": price, "priceWithModifiers": gross,
            "priceWithModifiersAndItemAndOrderDiscounts": gross if net is None else net, "isRevenue": True, "exchanged": False, "refunded": False, **more}


def order(oid, at, *lines, state="PAID", refunds=None, **more):
    return {"id": oid, "currency": "USD", "clientCreatedTime": at, "modifiedTime": at + 60_000, "paymentState": state, "testMode": False, "total": 99999,
            "employee": {"id": "FAKESTAFF"}, "note": "PRIVATE-NOTE", "lineItems": {"elements": list(lines)},
            **({"refunds": {"elements": refunds}} if refunds is not None else {}), **more}


def refund(rid, at, amount, tax=0, tip=0, **more):
    return {"id": rid, "clientCreatedTime": at, "amount": amount, "taxAmount": tax, "tipAmount": tip, **more}


def shop():
    return [order("O1", ms(2026, 12, 2, 18), line("L1", 1000, 1200, 1100), line("L2", 399, 599, unitQty=1500, unitName="lb")),
            order("O2", ms(2026, 12, 2, 20), line("L3", 500), state="PARTIALLY_REFUNDED",
                  refunds=[refund("R1", ms(2026, 12, 3, 20), 545, tax=45, lineItems={"elements": [{"id": "L3"}]})]),
            order("O3", ms(2026, 12, 3, 18), line("L4", 250), line("L5", 2000, isRevenue=False)),
            order("O4", ms(2026, 12, 3, 19), line("L6", 700), state="OPEN"),
            order("O5", ms(2026, 12, 3, 19), line("L7", 700), testMode=True)]


def totals(orders, window):
    qual = sales_source.Qualification(sales.SOURCE, "USD", frozenset(sales_source.COMPONENTS), ((DEC2.start, DEC3.end),), AS_OF, timedelta(hours=2))
    projection = sales_source.normalize(sales.records(orders), qual)
    assert projection.refused is None, projection.refused
    return {c: sales_source._measure(projection, c, window, "fresh")[0] for c in sales_source.COMPONENTS}


def query(by="clientCreatedTime"):
    return f"{BASE}/orders?expand=lineItems,refunds&limit=100&filter={by}>={START}&filter={by}%3C{END}"


class Register:
    """Clover's order list as it is at each request: filtered by the asked range, cut at `limit`. `between` runs after every answer."""

    def __init__(self, orders, between=lambda register: None):
        self.orders, self.between, self.seen = orders, between, []

    def __call__(self, request):
        asked = parse_qs(urlsplit(request.url).query)
        by, low = asked["filter"][0].split(">=")
        high = asked["filter"][1].split("<")[1]
        rows = [o for o in self.orders if int(low) <= o[by] < int(high)]
        first = int(asked.get("offset", ["0"])[0])
        body = json.dumps({"elements": rows[first:first + int(asked["limit"][0])]}).encode()
        self.seen.append((int(low), int(high), len(rows)))
        self.between(self)
        return cl.Response(200, {}, body)


def client(recorded, **kw):
    transport = ReplayTransport(recorded)
    return sales.SalesClient(MID, Token(FAKE_TOKEN), transport, min_interval=0, sleep=lambda s: None, **kw), transport


class RecordTests(unittest.TestCase):
    def test_the_totals_of_two_days_by_hand(self):
        each, lb = "each", "lb"
        self.assertEqual(totals(shop(), DEC2), {"merchandise": 2299, "discounts": 100, "refunds": 0, "orders": 2,
                                                "units": ((each, Decimal(2)), (lb, Decimal("1.5"))), "returned_units": ()})
        self.assertEqual(totals(shop(), DEC3), {"merchandise": 250, "discounts": 0, "refunds": 500, "orders": 1,   # 545 less 45 tax, on its own day
                                                "units": ((each, Decimal(1)),), "returned_units": None})   # Clover never says how much came back

    def test_nothing_about_people_or_cards_comes_along(self):
        orders = shop()
        orders[0].update(customers={"elements": [{"id": "C1", "firstName": "PRIVATE-NAME"}]}, payments={"elements": [{"cardTransaction": {"last4": "4242"}}]})
        got = sales.records(orders)
        self.assertLessEqual(set().union(*got), sales_source.FIELDS)
        for private in ("PRIVATE", "4242", "FAKESTAFF", "Invented", "99999"):
            self.assertNotIn(private, repr(got))

    def test_an_amount_that_is_not_proven_makes_its_total_unavailable(self):
        at = ms(2026, 12, 2, 18)
        for bad in (line("L", 399, 399, unitQty=1500, unitName="lb"),          # is the weight in it, or not?
                    line("L", 500, 400), line("L", 500, 500, 600), line("L", 500, exchanged=True), line("L", 500, priceWithModifiers=None),
                    line("L", 500, 500, 400, discountAmount=50, orderLevelDiscountAmount=0)):
            got = totals([order("O1", at, bad), order("O2", at, line("L9", 100))], DEC2)
            self.assertEqual((got["merchandise"], got["discounts"], got["orders"]), (None, None, 2))
        for bad in (refund("R", at, 500, taxAmount=None), refund("R", at, 40, tax=45)):
            self.assertIsNone(totals([order("O1", at, line("L", 500), state="REFUNDED", refunds=[bad])], DEC2)["refunds"])
        gift = order("O1", at, line("L", 500), line("G", 2000, isRevenue=False), state="PARTIALLY_REFUNDED", refunds=[refund("R", at, 2000)])
        self.assertIsNone(totals([gift], DEC2)["refunds"])                       # the gift card's money, or the goods'?
        self.assertIsNone(totals([order("O1", at, state="CREDITED")], DEC2)["refunds"])
        voided = order("O1", at, line("L", 500), refunds=[refund("R", at, 500, voided=True)])
        self.assertEqual(totals([voided], DEC2)["refunds"], 0)

    def test_how_much_came_back_is_never_guessed(self):
        at, named = ms(2026, 12, 2, 18), {"lineItems": {"elements": [{"id": "L"}]}}
        pound = line("L", 400, 600, unitQty=1500, unitName="lb")
        for sold, amounts in ((pound, (200,)), (pound, (200, 200)), (pound, (600,)), (pound, (600, 600)), (line("L", 500), (100,)), (line("L", 500), (500, 500))):
            with self.subTest(sold=sold["price"], amounts=amounts):
                orders = [order("O1", at, sold, state="PARTIALLY_REFUNDED", refunds=[refund(f"R{n}", at + n * sales.DAY_MS, a, **named) for n, a in enumerate(amounts)])]
                for window, amount in zip((DEC2, DEC3), amounts):   # a second refund on the next day
                    got = totals(orders, window)
                    self.assertEqual((got["returned_units"], got["refunds"]), (None, amount))
                self.assertEqual(totals(orders, DEC2)["units"], ((("lb", Decimal("1.5")),) if sold is pound else (("each", Decimal(1)),)))

    def test_a_missing_weight_is_not_one_piece(self):
        for qty in ({}, {"unitQty": None}, {"unitQty": 0}):
            got = totals([order("O1", ms(2026, 12, 2, 18), line("L", 399, 399, unitName="lb", **qty))], DEC2)
            self.assertEqual((got["units"], got["merchandise"], got["orders"]), (None, None, 1))

    def test_an_order_it_does_not_understand_refuses_them_all(self):
        at = ms(2026, 12, 2, 18)
        good = order("O1", at, line("L1", 500))
        for change, word in (({"paymentState": "SOMETHING-NEW"}, "paymentState"), ({"paymentState": None}, "paymentState"), ({"testMode": None}, "testMode"),
                             ({"clientCreatedTime": "1"}, "clientCreatedTime"), ({"lineItems": None}, "lineItems"), ({"isVat": True}, "isVat"),
                             ({"paymentState": "REFUNDED"}, "refunds"), ({"lineItems": {"elements": [line("L", 5, isRevenue=None)]}}, "isRevenue"),
                             ({"lineItems": {"elements": [line("L", 5, unitQty=-1)]}}, "unitQty")):
            with self.subTest(word=word, change=change), self.assertRaises(sales.Unreadable) as caught:
                sales.records([good, {**good, "id": "O2", **change}])
            self.assertEqual(str(caught.exception), word)


class ClientTests(NoNetwork):
    def test_no_customer_staff_card_or_free_text_at_read_boundary(self):
        source = shop()
        private = {"customer": "PRIVATE", "employee": "PRIVATE", "note": "PRIVATE",
                   "payments": {"elements": [{"cardTransaction": "PRIVATE"}]}, "futureField": "PRIVATE"}
        for order_row in source:
            order_row.update(private)
            for detail in order_row["lineItems"]["elements"]:
                detail.update(private)
                detail["item"].update(private)
            for refund_row in order_row.get("refunds", {}).get("elements", []):
                refund_row.update(private)
                refund_row["lineItems"]["elements"][0].update(private)
        reader, transport = client({query(): (200, {}, {"elements": source, **private})})
        rows = reader.orders(START, END)
        self.assertNotIn("PRIVATE", repr(rows))
        self.assertNotIn("Invented", repr(rows))
        self.assertEqual(sales.records(rows), sales.records(shop()))
        self.assertEqual(len(transport.seen), 1)
        self.assertEqual(parse_qs(urlsplit(transport.seen[0].url).query)["expand"], ["lineItems,refunds"])

    def test_direct_query_cannot_request_extra_data(self):
        reader, transport = client({})
        ok = {"expand": "lineItems,refunds", "limit": 100, "filter": ["modifiedTime>=1", "modifiedTime<9"]}
        self.assertEqual(reader.build("GET", "/orders", ok).method, "GET")
        for change in ({"expand": "lineItems,payments"}, {"expand": "customers"}, {"expand": "employee"},
                       {"filter": ["note>=1", "modifiedTime<9"]}, {"filter": ["modifiedTime>=1", "clientCreatedTime<9"]},
                       {"filter": ["modifiedTime>=1", "modifiedTime<999999999999"]}, {"offset": 1}, {"limit": 1}):
            with self.subTest(change=change), self.assertRaises(cl.CloverRefused):
                reader.build("GET", "/orders", {**ok, **change})
        self.assertFalse(transport.seen)

    def test_unknown_unit_is_not_free_text_or_an_each_sale(self):
        raw = [order("O1", START, line("L", 399, 599, unitQty=1500, unitName="PRIVATE NAME"))]
        rows = client({query(): (200, {}, {"elements": raw})})[0].orders(START, END)
        self.assertNotIn("PRIVATE", repr(rows))
        record, = sales.records(rows)
        self.assertEqual((record["unit"], record["units"]), ("unit", Decimal("1.5")))

    def test_transient_handoff_retains_range_and_drops_both_bodies(self):
        for first in (True, False):
            seen = []

            def transport(request):
                seen.append((request.method, request.url))
                if len(seen) == 1:
                    return cl.Response(503, {}, b"PRIVATE" if first else b"")
                rows = shop()
                if not first:
                    rows[0]["customer"] = {"name": "PRIVATE"}
                return cl.Response(200, {}, json.dumps({"elements": rows}).encode())

            reader = sales.SalesClient(MID, Token(FAKE_TOKEN), transport, min_interval=0, sleep=lambda _: None)
            projected = reader.orders(START, END)
            self.assertEqual(len(seen), 2)
            self.assertEqual(seen[0], seen[1])
            self.assertNotIn("PRIVATE", repr(projected))
            self.assertEqual(sales.records(projected), sales.records(shop()))

    def test_nested_private_data_in_scalar_slot_stops_the_read(self):
        for key in ("price", "id", "unitName", "isRevenue", "unitQty"):
            source = shop()
            source[0]["lineItems"]["elements"][0][key] = {"card": "PRIVATE"}
            with self.subTest(key=key), self.assertRaises(sales.Unreadable) as refused:
                client({query(): (200, {}, {"elements": source})})[0].orders(START, END)
            self.assertEqual(str(refused.exception), key)

    def test_a_range_that_fills_a_page_is_halved(self):
        register = Register(shop())
        reader = sales.SalesClient(MID, Token(FAKE_TOKEN), register, min_interval=0, sleep=lambda s: None, page_size=3)
        self.assertEqual([o["id"] for o in reader.orders(START, END)], ["O1", "O2", "O3", "O4", "O5"])
        kept = sorted(s[:2] for s in register.seen if s[2] < 3)      # the parts that were used cover the range without a gap or an overlap
        self.assertEqual((kept[0][0], kept[-1][1]), (START, END))
        self.assertTrue(all(a[1] == b[0] for a, b in zip(kept, kept[1:])))
        register.orders = [order(f"O{n}", START, line("L", 1)) for n in range(3)]
        with self.assertRaises(sales.Unreadable):   # all in one millisecond: more than a page can't be told from a page
            reader.orders(START, END)

    def test_an_order_changed_while_a_range_is_read_hides_no_other(self):
        for by in sales.TIMES:
            orders = [order(f"O{n}", START + n * 3_600_000, line("L", 100)) for n in range(9)]

            def leaves(register):   # after the first answer an early order is changed (its time moves past the range) or removed
                if len(register.seen) == 1:
                    register.orders[0]["modifiedTime"] = END + 5
                    if by == "clientCreatedTime":
                        del register.orders[0]
            reader = sales.SalesClient(MID, Token(FAKE_TOKEN), Register(orders, leaves), min_interval=0, sleep=lambda s: None, page_size=4)
            with self.subTest(by=by):
                self.assertEqual({o["id"] for o in reader.orders(START, END, by)}, {f"O{n}" for n in range(1, 9)})

    def test_it_asks_for_lines_and_refunds_with_get(self):
        reader, transport = client({query(): (200, {}, {"elements": shop()})})
        self.assertEqual(len(reader.orders(START, END)), 5)
        self.assertEqual({r.method for r in transport.seen}, {"GET"})
        for private in ("customers", "employee", "payment", "card"):
            self.assertNotIn(private, " ".join(r.url for r in transport.seen))

    def test_a_double_order_or_an_ignored_range_is_not_a_complete_range(self):
        orders = shop()
        for answer in ([orders[0], orders[0]], [order("O9", END, line("L", 1))], [order("O9", START - 1, line("L", 1))]):
            with self.assertRaises(sales.Unreadable):
                client({query(): (200, {}, {"elements": answer})})[0].orders(START, END)

    def test_only_orders_only_get_and_only_short_ranges(self):
        reader, transport = client({})
        for path in ("", "/items", "/orders/ABC", "/orders/ABC/payments", "/orders/ABC/line_items", "/payments", "/refunds", "/customers", "/employees", "/orders/"):
            with self.subTest(path=path), self.assertRaises(cl.CloverRefused):
                reader.build("GET", path, {})
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            with self.assertRaises(cl.CloverRefused):
                reader.build(method, "/orders", {})
        self.assertFalse(hasattr(reader, "write"))
        for args in ((END, START), (START, START), (START, START + 32 * sales.DAY_MS), (-1, START), (1.0, 5), (START, END, "createdTime")):
            with self.assertRaises(cl.CloverRefused):
                reader.orders(*args)
        with self.assertRaises(cl.CloverRefused):   # and the item reader still can't see an order
            cl.CloverClient(MID, Token(FAKE_TOKEN), transport).build("GET", "/orders", {})
        self.assertEqual(transport.seen, [])


if __name__ == "__main__":
    unittest.main()
