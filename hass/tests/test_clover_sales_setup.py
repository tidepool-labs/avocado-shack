"""Operator-only sales setup with a temporary home and disposable data. A network call is a test failure."""
import io
import os
from pathlib import Path
import stat
import tempfile
from unittest.mock import patch
from uuid import uuid4
import warnings

from hass.clover import client, sales_setup as setup
from hass.clover.config import from_settings
from hass.tests.test_clover_client import MID, NoNetwork
from hass.tests.test_clover_sales import Register


class Terminal(NoNetwork):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.folder = self.home / ".config/hass/clover"
        self.folder.mkdir(mode=0o700, parents=True)
        self.target = self.folder / setup.NAME
        self.cfg = from_settings({"environment": "sandbox", "merchantId": MID, "tokenFile": str(self.folder / "inventory"),
                                  "salesTokenFile": str(self.target)})
        self.entered = 0
        self.register = Register([])

    def prompt(self, _):
        self.entered += 1
        return uuid4().hex

    def invoke(self, *args, prompt=None, transport=None, tty=True):
        stream = io.StringIO()
        stream.isatty = lambda: tty
        with patch.object(Path, "home", return_value=self.home), \
                patch.object(setup.cli, "_setup", return_value=(self.cfg, self.home)), \
                patch.object(setup.getpass, "getpass", new=prompt or self.prompt), \
                patch.object(setup.sys, "stdin", stream), patch.object(setup.sys, "stderr", stream), \
                patch.object(setup.sys, "stdout", stream):
            status = setup.main(list(args), transport or self.register)
        self.assertNotIn(str(self.home), stream.getvalue())
        return status, stream.getvalue().strip()

    def test_disposable_private_file_check_and_remove(self):
        self.assertEqual(self.invoke("check"), (1, "No sales key saved."))
        self.assertEqual(self.invoke("save"), (0, "saved"))
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o600)
        original = self.target.stat()
        self.assertEqual(self.invoke("save")[0], 1)
        self.assertEqual(self.entered, 1)
        self.assertEqual(self.invoke("check"), (0, "works"))
        self.assertEqual(self.target.stat().st_mtime_ns, original.st_mtime_ns)
        self.assertEqual(len(self.register.seen), 1)
        self.assertEqual(list(self.home.rglob("*.sqlite3")), [])
        self.assertEqual(self.invoke("remove"), (0, "removed"))
        self.assertFalse(self.target.exists())
        self.assertEqual(self.invoke("remove")[0], 1)

    def test_no_echo_fallback_and_no_piped_or_argument_input(self):
        def fallback(_):
            warnings.warn("unsafe", setup.getpass.GetPassWarning)
            self.fail("unsafe fallback")
        self.assertEqual(self.invoke("save", prompt=fallback), (1, "Hidden input unavailable or cancelled. Nothing saved."))
        self.assertEqual(self.invoke("save", tty=False), (1, "Use your own interactive terminal."))
        self.assertEqual(self.invoke("save", "invalid argument"), (1, setup.USAGE))
        self.assertEqual(self.entered, 0)
        for bad in ("", "two words", "\n"):
            self.assertEqual(self.invoke("save", prompt=lambda _: bad)[0], 1)
        self.assertFalse(self.target.exists())
        self.assertFalse(self.register.seen)

    def test_foreign_errors_and_permission_failures_are_not_echoed(self):
        self.assertEqual(self.invoke("save")[0], 0)
        for status in (401, 403):
            result = self.invoke("check", transport=lambda request: client.Response(status, {}, b"PRIVATE"))
            self.assertEqual(result, (1, "Clover refused the sales key or read permissions."))
        self.assertEqual(self.invoke("check", transport=lambda r: client.Response(200, {}, b'{"elements":[{}]}')),
                         (1, "Unexpected order response."))
        self.assertFalse(self.register.seen)

    def test_no_file_alias_or_unsafe_directory(self):
        stock = Path(self.cfg.token_file)
        stock.touch(mode=0o600)
        self.folder.chmod(0o750)
        self.assertEqual(self.invoke("save")[0], 1)
        self.folder.chmod(0o700)
        self.target.symlink_to(stock)
        for action in ("save", "check", "remove"):
            self.assertEqual(self.invoke(action)[0], 1)
        self.assertTrue(stock.exists())
        self.assertTrue(self.target.is_symlink())
        self.target.unlink()
        os.link(stock, self.target)
        for action in ("save", "check", "remove"):
            self.assertEqual(self.invoke(action)[0], 1)
        self.assertEqual(self.entered, 0)
        self.assertTrue(stock.samefile(self.target))
        self.assertFalse(self.register.seen)

    def test_short_write_cannot_leave_a_usable_or_overwritten_file(self):
        with patch.object(setup.os, "write", new=lambda fd, data: 0):
            self.assertEqual(self.invoke("save"), (1, "Save interrupted. Check the private folder."))
        self.assertFalse(self.target.exists())
        self.assertEqual(self.invoke("save"), (0, "saved"))
        self.assertEqual(self.invoke("check"), (0, "works"))
