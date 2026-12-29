"""AGE-7674: the private store of sales events, against a made-up register that keeps working while it is read. No network, a FAKE key.
Run: python3 -B -m unittest hass.tests.test_clover_sales_store

Believable bugs caught: a refund of an order sold before the first day missed; an order that changes while older weeks are read lost, or put back
to its old state; a line taken off an order still counted; a failed run that claims the range it did not read; two runs at once; another till's
sales; the nightly backup refusing the folder; sales read with the inventory key or with the key that can write; an older load that a second
run with a later first day ends for good.
"""
import json
import os
import random
import stat
import unittest
from datetime import datetime, timedelta, timezone

from hass import statebackup
from hass.clover import cache, client as cl, sales, sales_store as store
from hass.clover.config import ConfigProblem, from_settings
from hass.clover.credential import Token
from hass.owner_dashboard import sales_source
from hass.tests.test_clover_cli import CliCase
from hass.tests.test_clover_client import FAKE_TOKEN, MID
from hass.tests.test_clover_sales import Register, line, order, refund
from hass.tests.test_statebackup import BackupTestCase

HOUR = 3_600_000
NOW = datetime(2026, 12, 20, 20, tzinfo=timezone.utc)
SINCE = datetime(2026, 11, 1, 7, tzinfo=timezone.utc)
TILL = cache.Identity("production", MID)
now_ms = store._ms(NOW)


def sold(oid, at, *lines, changed=None, **more):
    return {**order(oid, at, *(lines or (line(f"L{oid}", 100),)), **more), "modifiedTime": at if changed is None else changed}


def reader(register, page_size=100):
    return sales.SalesClient(MID, Token(FAKE_TOKEN), register, "production", min_interval=0, sleep=lambda s: None, page_size=page_size)


class StoreCase(CliCase):
    def sync(self, register, now=NOW, since=SINCE, **kw):
        return store.sync(self.state, TILL, reader(register, kw.pop("page_size", 100)), lambda: now, since, **kw)

    def events(self):
        return {r["event"]: r for r in store.load(self.state, TILL).records}

    @staticmethod
    def truth(register, since=SINCE):
        """What the store must hold, straight from the register: the events of every order that changed since `since`."""
        return {r["event"]: r for o in register.orders if o["modifiedTime"] >= store._ms(since) for r in sales.records([o])}


class SalesStoreTests(StoreCase):
    def test_it_fills_newest_first_and_says_what_it_covers(self):
        register = Register([sold(f"O{n}", now_ms - n * 26 * HOUR - 1) for n in range(1, 60)])
        (low, high), done = self.sync(register, steps=2)
        self.assertEqual((low, high, done), (NOW - timedelta(days=21) + timedelta(minutes=10), NOW, False))
        self.assertEqual(store.load(self.state, TILL).span, (low, high))
        self.assertEqual(self.events(), self.truth(register, NOW - timedelta(days=21)))
        (low, high), done = self.sync(register, since=None)          # `since` is kept
        self.assertEqual((low, high, done), (SINCE, NOW, True))
        self.assertEqual(self.events(), self.truth(register))
        got = store.load(self.state, TILL, NOW - timedelta(days=3), NOW - timedelta(days=1))
        self.assertEqual((sorted(r["order"] for r in got.records), got.as_of), (["O1", "O2"], NOW))
        self.assertEqual(got.span, (SINCE, NOW))
        qual = sales_source.Qualification(sales.SOURCE, "USD", frozenset(sales_source.COMPONENTS), (got.span,), got.as_of, timedelta(hours=2))
        self.assertIsNone(sales_source.normalize(store.load(self.state, TILL).records, qual).refused)   # what comes back out fits the gate

    def test_a_refund_of_an_order_from_before_the_first_day_is_there(self):
        old = store._ms(SINCE) - 60 * 24 * HOUR
        back = now_ms - 5 * HOUR
        register = Register([sold("O1", old, line("L1", 500), state="REFUNDED", changed=back, refunds=[refund("R1", back, 500)])])
        self.sync(register)
        self.assertEqual(self.events()["O1:refund:R1"]["refund_cents"], 500)

    def test_a_register_that_keeps_working_while_it_is_read(self):
        """After any mix of new orders, changes and refunds at any moment of any run, the store equals the register."""
        for seed in range(6):
            with self.subTest(seed=seed):
                for leftover in store.path_for(self.state).parent.glob("*"):
                    leftover.unlink()
                rnd, clock = random.Random(seed), [now_ms]
                orders = [sold(f"O{n}", now_ms - rnd.randrange(1, 48 * 24 * HOUR)) for n in range(40)]

                def works(register):
                    clock[0] += rnd.randrange(1, 5000)
                    if rnd.random() < 0.5:
                        register.orders.append(sold(f"N{len(register.orders)}", clock[0]))
                    else:
                        o = rnd.choice(register.orders)
                        o.update(sold(o["id"], o["clientCreatedTime"], line("X", 300), changed=clock[0], state="PARTIALLY_REFUNDED",
                                      refunds=[refund("R" + o["id"], clock[0], 50)]))
                register = Register(orders, works)
                for _ in range(4):
                    moment = store._when(clock[0]) + timedelta(seconds=1)
                    self.sync(register, now=moment, page_size=5, steps=2)
                register.between = lambda r: None
                self.sync(register, now=store._when(clock[0]) + timedelta(seconds=2))
                self.assertEqual(self.events(), self.truth(register))

    def test_an_older_version_never_replaces_a_newer_and_a_dropped_line_is_gone(self):
        at = now_ms - HOUR
        register = Register([sold("O1", at, line("L1", 100), line("L2", 200))])
        self.sync(register)
        self.assertEqual(set(self.events()), {"O1:L1", "O1:L2"})
        register.orders = [sold("O1", at, line("L1", 100), changed=now_ms + 10_000)]
        self.sync(register, now=NOW + timedelta(minutes=1))
        self.assertEqual(set(self.events()), {"O1:L1"})
        register.orders = [sold("O1", at, line("L1", 100), line("L2", 200), changed=now_ms + 70_000)]
        self.sync(register, now=NOW + timedelta(minutes=2))
        register.orders = [sold("O1", at, line("L9", 900), changed=now_ms + 40_000)]   # an answer that lags
        self.sync(register, now=NOW + timedelta(minutes=3))
        self.assertEqual(set(self.events()), {"O1:L1", "O1:L2"})

    def test_a_run_that_fails_keeps_what_was_read_and_claims_no_more(self):
        register = Register([sold(f"O{n}", now_ms - n * 26 * HOUR - 1) for n in range(1, 40)])

        def fails(r):
            if len(r.seen) == 2:
                r.orders[20]["paymentState"] = "SOMETHING-NEW"
        register.between = fails
        with self.assertRaises(sales.Unreadable):
            self.sync(register)
        got = store.load(self.state, TILL)
        self.assertEqual(got.span[0], NOW - timedelta(days=21) + timedelta(minutes=10))      # O21 is almost 23 days old: three weeks are good
        self.assertEqual(self.events(), self.truth(Register(register.orders[:19])))
        register.orders[20]["paymentState"] = "PAID"
        register.between = lambda r: None
        self.sync(register)
        self.assertEqual(self.events(), self.truth(register))

    def test_two_runs_at_once_and_another_till(self):
        register = Register([sold("O1", now_ms - HOUR)])
        self.sync(register)

        def other(r):   # a second run finishes in the middle of this one
            r.between = lambda r: None
            self.sync(Register(r.orders), now=NOW + timedelta(minutes=5))
        register.between = other
        with self.assertRaisesRegex(store.StoreRefused, "busy"):
            self.sync(register, now=NOW + timedelta(minutes=2))
        self.assertEqual(store.load(self.state, TILL).as_of, NOW + timedelta(minutes=5))
        for call in (lambda i: store.load(self.state, i), lambda i: store.sync(self.state, i, reader(register), lambda: NOW, SINCE)):
            with self.assertRaisesRegex(store.StoreRefused, "identity"):
                call(cache.Identity("production", "FAKEMERCH0002"))

    def test_two_runs_with_different_first_days(self):
        """Whoever asks for the older day, first or in the middle, and whatever happens to his run: later runs without a day go on back to it."""
        near = NOW - timedelta(days=5)
        for outer, inner in ((SINCE, near), (near, SINCE)):
            for ready in (False, True):      # True: nothing new to read, so only the first day moves
                for steps in (0, 1):         # of the run in the middle
                    with self.subTest(outer=outer, ready=ready, steps=steps):
                        for leftover in store.path_for(self.state).parent.glob("*"):
                            leftover.unlink()
                        register = Register([sold(f"O{n}", now_ms - n * 26 * HOUR - 1) for n in range(1, 60)])
                        if ready:
                            self.sync(register, since=near)

                        def cut(r):
                            r.between = lambda r: None
                            self.sync(Register(r.orders), since=inner, steps=steps)   # noqa: B023
                            raise OSError("the first run dies here")
                        register.between = cut
                        try:
                            self.sync(register, since=outer)
                        except (OSError, cl.CloverError, store.StoreRefused):
                            pass
                        register.between = lambda r: None
                        if (outer, ready) == (near, True):   # nothing to read for it: the older day comes from the other one
                            self.sync(register, since=inner, steps=0)
                        self.sync(register, since=near, steps=0)   # and a later day, asked for on purpose, does not end it either
                        span, done = self.sync(register, since=None)
                        self.assertEqual((span, done), ((SINCE, NOW), True))
                        self.assertEqual((store.load(self.state, TILL).span, self.events()), (span, self.truth(register)))

    def test_the_files_are_private_and_hold_no_answer_of_clover(self):
        o = sold("O1", now_ms - HOUR)
        o["customers"] = {"elements": [{"firstName": "PRIVATE-NAME"}]}
        self.sync(Register([o]))
        path = store.path_for(self.state)
        self.assertEqual([stat.S_IMODE(os.stat(p).st_mode) for p in (path, path.parent)], [0o600, 0o700])
        for private in (b"PRIVATE", b"FAKESTAFF", b"Invented", b"99999", FAKE_TOKEN.encode()):
            self.assertNotIn(private, path.read_bytes())
        os.chmod(path, 0o644)
        with self.assertRaises(cache.CacheUnsafe):
            store.load(self.state, TILL)


class SalesCommandTests(StoreCase):
    def setUp(self):
        super().setUp()
        self.now = NOW
        self.sales_file = self.secret_dir / "sales.token"
        fd = os.open(self.sales_file, os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(fd, b"FAKE-SALES-KEY-0002")
        os.close(fd)

    def test_without_its_own_key_nothing_is_read(self):
        register = Register([])
        for action in ("sync", "status"):
            self.assertEqual(self.run_cli("sales", action, transport=register)[:2], (2, {"result": "not-configured"}))
        self.assertEqual((register.seen, store.path_for(self.state).parent.exists()), ([], False))

    def test_the_command_reads_with_the_sales_key_and_prints_no_figure(self):
        self.write_host(self.block(salesTokenFile=str(self.sales_file)))
        register, keys = Register([sold("O1", now_ms - HOUR, line("L1", 98765))]), set()

        def transport(request):
            keys.add(request.headers["Authorization"])
            return register(request)
        self.assertEqual(self.run_cli("sales", "status")[1], {"result": "no-sales"})
        self.assertEqual(self.run_cli("sales", "sync", transport=transport)[:2], (2, {"result": "sales", "problem": "since"}))
        for bad in ("yesterday", "2026-12-24", "1999-01-01"):
            self.assertEqual(self.run_cli("sales", "sync", "--since", bad, transport=transport)[1], {"result": "sales", "problem": "since"})
        code, out, text = self.run_cli("sales", "sync", "--since", "2026-11-01", transport=transport)
        self.assertEqual((code, out), (0, {"result": "ok", "from": "2026-11-01T07:00:00+00:00", "asOf": "2026-12-20T20:00:00+00:00", "older": "done"}))
        self.assertEqual(keys, {"Bearer FAKE-SALES-KEY-0002"})
        status = self.run_cli("sales", "status")
        self.assertEqual({k: status[1][k] for k in ("from", "asOf")}, {k: out[k] for k in ("from", "asOf")})
        text += status[2]
        self.assertNotIn("98765", text)
        self.now = NOW + timedelta(minutes=30)
        down = self.run_cli("sales", "sync", transport=lambda request: cl.Response(401, {}, b""))
        self.assertEqual(down[:2], (1, {"result": "refused-key", "status": "4xx"}))
        register.orders[0]["paymentState"] = "NEW"
        register.orders[0]["modifiedTime"] = now_ms
        self.now = NOW + timedelta(hours=1)
        self.assertEqual(self.run_cli("sales", "sync", transport=transport)[:2], (1, {"result": "bad-data", "field": "paymentState"}))

    def test_the_key_that_can_write_never_reads_sales(self):
        """In both ways to name it; and under a second name in the folder, where only the file itself shows it."""
        both = self.block(writeTokenFile="/keys/write")
        one = self.block(liveApproved=True, writes=True, writeMode="live", singleKeyTestitem=True)
        self.assertEqual(from_settings({**one, "salesTokenFile": "/keys/sales"}).effective_write_token_file, one["tokenFile"])
        for block, key in ((both, "/keys/write"), (both, "/keys/../keys//write"), (one, one["tokenFile"]), (one, one["tokenFile"].replace("/", "//", 1) + "/.")):
            with self.subTest(key=key), self.assertRaises(ConfigProblem) as caught:
                from_settings({**block, "salesTokenFile": key})
            self.assertEqual(caught.exception.fields, ("salesTokenFile",))
        write = self.secret_dir / "write.token"
        os.link(self.sales_file, write)
        self.write_host(self.block(writeTokenFile=str(write), salesTokenFile=str(self.sales_file)))
        register = Register([])
        self.assertEqual(self.run_cli("sales", "sync", "--since", "2026-11-01", transport=register)[:2], (2, {"result": "token", "problem": "write-key"}))
        self.assertEqual(register.seen, [])

    def test_sales_refuses_an_inventory_alias_before_reading(self):
        alias = self.secret_dir / "second-name"
        os.link(self.sales_file, alias)
        block = self.block(salesTokenFile=str(self.sales_file))
        block["tokenFile"] = str(alias)
        self.write_host(block)
        register = Register([])
        outcome = self.run_cli("sales", "sync", transport=register)
        self.assertEqual(outcome[:2], (2, {"result": "token", "problem": "inventory-key"}))
        self.assertEqual(register.seen, [])

    def test_the_setting(self):
        block = self.block(writeTokenFile="/keys/write")
        self.assertEqual(from_settings({**block, "salesTokenFile": "/keys/sales"}).sales_token_file, "/keys/sales")
        self.assertEqual(from_settings(block).sales_token_file, "")
        for bad in ("keys/sales", "/keys/write", block["tokenFile"], "", 5, None):
            with self.subTest(bad=bad), self.assertRaises(ConfigProblem) as caught:
                from_settings({**block, "salesTokenFile": bad})
            self.assertEqual(caught.exception.fields, ("salesTokenFile",))


class BackupTests(BackupTestCase):
    def test_the_nightly_backup_leaves_the_sales_out_and_still_works(self):
        folder = self.repo.state / "clover" / "sales"
        folder.mkdir(parents=True, mode=0o700)
        os.chmod(folder.parent, 0o700)
        (folder / "sales.sqlite3").write_text(json.dumps("not copied"))
        backup = self.backup()
        self.assertEqual(statebackup.verify(str(backup))["result"], "ok")
        self.assertFalse(any("sales" in rel for rel in self.files(backup)))


if __name__ == "__main__":
    unittest.main()
