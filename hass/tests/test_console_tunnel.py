"""AGE-8149: the console's tunnel. Its key is saved unseen, and the program with the key reaches the console's port and no other. No Cloudflare, made-up keys."""
import base64
import configparser
import importlib.util
import json
import os
import pty
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[2] / "deploy/console-worker"
spec = importlib.util.spec_from_file_location("console_tunnel", HERE / "tunnel.py")
tunnel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tunnel)
MADE_UP = base64.b64encode(json.dumps({"a": "nobody", "t": "nothing", "s": "not a key"}).encode()).decode()

# Stands in for cloudflared: says what it was given and what it can reach.
STAND_IN = """#!/usr/bin/python3
import json, os, socket, sys
def reach(kind, where):
    try:
        with socket.socket(kind) as sock:
            sock.connect(where)
        return "yes"
    except OSError as exc:
        return exc.errno
ports = json.load(open({ports!r}))
print(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ), "console": reach(socket.AF_INET, ("127.0.0.1", ports[0])),
                  "other": reach(socket.AF_INET, ("127.0.0.1", ports[1])), "six": reach(socket.AF_INET6, ("::1", ports[1])), "file": reach(socket.AF_UNIX, {unix!r})}}))
"""


class KeyTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key = self.dir / "new/tunnel.token"
        self.addCleanup(os.umask, os.umask(0))   # the modes must be right by themselves

    def test_the_key_or_the_whole_line_is_saved_for_this_user_only(self):
        for text in (MADE_UP, f"  sudo cloudflared service install {MADE_UP}\n"):
            self.assertTrue(tunnel.save(text, self.key))
            self.assertEqual((self.key.read_text(), self.key.stat().st_mode & 0o777, self.key.parent.stat().st_mode & 0o777), (MADE_UP, 0o600, 0o700))
            self.assertEqual([p.name for p in self.key.parent.iterdir()], ["tunnel.token"])

    def test_anything_else_is_refused_and_the_old_key_stays(self):
        tunnel.save(MADE_UP, self.key)
        part = base64.b64encode(b'{"a": "x", "t": "y"}').decode()
        for text in ("", "   ", "console", MADE_UP[:-6], part, base64.b64encode(b'{"a": "x", "t": "y", "s": ""}').decode(), base64.b64encode(b"[1]").decode(), "é"):
            with self.subTest(text=text):
                self.assertFalse(tunnel.save(text, self.key))
                self.assertEqual(self.key.read_text(), MADE_UP)

    def ask(self, typed, **more):
        env = {"HOME": str(self.dir), "PATH": "/usr/bin:/bin"}
        return subprocess.run([sys.executable, "-B", "-I", str(HERE / "tunnel.py"), "key"], env=env, capture_output=True, text=True, timeout=30, **more, input=typed)

    def test_without_a_terminal_it_asks_nothing(self):
        got = self.ask(MADE_UP + "\n", start_new_session=True)
        self.assertEqual(got.returncode, 1)
        self.assertIn("real terminal", got.stdout)
        self.assertFalse((self.dir / ".config").exists())

    def test_at_a_terminal_the_key_is_never_shown(self):
        for typed, code, said in ((MADE_UP, 0, "Saved."), ("wrong-" + MADE_UP, 1, "Nothing was saved.")):
            with self.subTest(said=said):
                pid, fd = pty.fork()
                if pid == 0:
                    os.execve(sys.executable, [sys.executable, "-B", "-I", str(HERE / "tunnel.py"), "key"], {"HOME": str(self.dir), "PATH": "/usr/bin:/bin"})
                shown = b""
                while b"paste): " not in shown:
                    shown += os.read(fd, 1024)
                os.write(fd, typed.encode() + b"\n")
                try:
                    while more := os.read(fd, 1024):
                        shown += more
                except OSError:   # the other end is closed
                    pass
                os.close(fd)
                self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), code)
                self.assertIn(said.encode(), shown)
                self.assertNotIn(MADE_UP[:12].encode(), shown)
        self.assertEqual((self.dir / ".config/hass/console/tunnel.token").read_text(), MADE_UP)


class RunTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key, self.program = self.dir / "tunnel.token", self.dir / "cloudflared"
        tunnel.save(MADE_UP, self.key)
        self.ports = []
        for kind, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            sock = self.enterContext(socket.socket(kind))
            sock.bind((host, self.ports[1] if kind == socket.AF_INET6 else 0))
            sock.listen()
            self.ports.append(sock.getsockname()[1])
        unix = self.enterContext(socket.socket(socket.AF_UNIX))
        unix.bind(str(self.dir / "sock"))
        unix.listen()
        (self.dir / "ports").write_text(json.dumps(self.ports))
        self.program.write_text(STAND_IN.format(ports=str(self.dir / "ports"), unix=str(self.dir / "sock")))
        self.program.chmod(0o700)

    def start(self):
        code = ("import importlib.util, sys; from pathlib import Path; s = importlib.util.spec_from_file_location('t', sys.argv[1]); t = importlib.util.module_from_spec(s); "
                "s.loader.exec_module(t); t.run(Path(sys.argv[2]), Path(sys.argv[3]), (int(sys.argv[4]),))")
        return subprocess.run([sys.executable, "-B", "-c", code, str(HERE / "tunnel.py"), str(self.key), str(self.program), str(self.ports[0])],
                              env={**os.environ, "TUNNEL_LOGLEVEL": "debug"}, capture_output=True, text=True, timeout=30)

    def test_the_program_reaches_the_consoles_port_and_nothing_else_here(self):
        free = subprocess.run([str(self.program)], capture_output=True, text=True, timeout=30)   # without the locks: everything can be reached
        self.assertEqual([json.loads(free.stdout)[k] for k in ("console", "other", "six", "file")], ["yes"] * 4)
        got = self.start()
        self.assertEqual(got.returncode, 0, got.stderr)
        said = json.loads(got.stdout)
        self.assertEqual([said[k] for k in ("console", "other", "six", "file")], ["yes", 13, 13, 1])   # EACCES from the one lock, EPERM from the other

    def test_the_key_is_named_not_given_and_nothing_of_ours_comes_along(self):
        said = json.loads(self.start().stdout)
        self.assertNotIn(MADE_UP, json.dumps(said))
        self.assertEqual(said["argv"][-3:], ["run", "--token-file", str(self.key)])
        self.assertEqual(said["argv"][said["argv"].index("--loglevel") + 1], "info")
        self.assertEqual(said["argv"][said["argv"].index("--config") + 1], "/dev/null")
        self.assertLessEqual(set(said["env"]), {"HOME", "PATH", "LC_CTYPE"})

    def test_a_key_file_others_can_read_or_a_link_or_none_starts_nothing(self):
        self.key.chmod(0o640)
        self.assertIn("PermissionError", (got := self.start()).stderr)
        self.assertEqual(got.stdout, "")
        self.key.rename(self.dir / "real")
        (self.dir / "real").chmod(0o600)
        self.key.symlink_to(self.dir / "real")
        self.assertIn("PermissionError", (got := self.start()).stderr)
        self.key.unlink()
        self.assertIn("FileNotFoundError", (got := self.start()).stderr)
        self.assertEqual(got.stdout, "")

    def test_the_way_leads_to_the_consoles_port_and_cloudflare(self):
        self.assertEqual(tunnel.PORTS, (8471, 7844))


class UnitTest(unittest.TestCase):
    def test_the_service_runs_the_copy_and_stays_down_without_a_key(self):
        cp = configparser.ConfigParser(interpolation=None, strict=True)
        cp.optionxform = str
        cp.read(HERE / "hass-console-tunnel.service")
        service = cp["Service"]
        self.assertEqual(service["ExecStart"], "/usr/bin/python3 -B -I %h/.local/share/hass-console-tunnel/tunnel.py run")
        self.assertEqual([service[k] for k in ("Restart", "RestartPreventExitStatus", "UMask", "NoNewPrivileges", "PrivateTmp", "LimitCORE")], ["on-failure", "2", "0077", "true", "true", "0"])
        self.assertFalse([k for k in service if k.startswith("Environment")])
        self.assertIn("not installed by default", cp["Unit"]["Description"])


if __name__ == "__main__":
    unittest.main()
