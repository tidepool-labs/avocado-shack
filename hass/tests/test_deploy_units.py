"""HASS-SVC-1: the systemd user unit templates in deploy/hass parse and keep the house rules (fixtures only, no systemd)."""
import configparser
import unittest
from pathlib import Path

DIR = Path(__file__).resolve().parents[2] / "deploy" / "hass"
RUNTIME = "%h/.local/share/hass/runtime/hass/"
SERVICES = ("hass-receiver", "hass-worker", "hass-health", "hass-backup", "hass-clover-sync", "hass-clover-report", "hass-console", "hass-console-door@")


def parse(name):
    cp = configparser.ConfigParser(interpolation=None, strict=True)
    cp.optionxform = str
    cp.read_string("\n".join(line for line in (DIR / name).read_text("utf-8").splitlines() if not line.startswith("ExecStartPre=")))
    return cp


def pre_start(name):
    return [line.partition("=")[2] for line in (DIR / name).read_text("utf-8").splitlines() if line.startswith("ExecStartPre=")]


class UnitTest(unittest.TestCase):
    def test_every_unit_parses_and_is_in_this_list(self):
        names = sorted(p.name for p in DIR.iterdir())
        self.assertEqual(names, sorted([f"{s}.service" for s in SERVICES] + ["hass-health.timer", "hass-backup.timer", "hass-clover-sync.timer", "hass-clover-report.timer"]))
        for name in names: self.assertTrue(parse(name).sections(), name)

    def test_services_run_from_the_runtime_worktree_with_the_house_rules(self):
        for svc in SERVICES:
            service = parse(f"{svc}.service")["Service"]
            self.assertEqual(service["UMask"], "0077", svc)
            self.assertEqual(service["NoNewPrivileges"], "true", svc)
            self.assertEqual(service["PrivateTmp"], "true", svc)
            exec_ = [part for part in service["ExecStart"].split() if part != "-I"]  # AGE-8149: Python without this user's own folders, only stricter
            self.assertEqual(exec_[:2], ["/usr/bin/python3", "-B"], svc)
            self.assertTrue(exec_[2].startswith(RUNTIME), svc)  # never the writer worktree or ~/repos
            self.assertNotIn("0.0.0.0", service["ExecStart"], svc)
            self.assertFalse([k for k in service if k.startswith("Environment")], svc)  # no secret in the unit

    def test_receiver_and_worker_restart_and_install(self):
        for svc, sub in (("hass-receiver", "serve"), ("hass-worker", "work")):
            cp = parse(f"{svc}.service")
            self.assertEqual((cp["Service"]["Restart"], cp["Service"]["RestartSec"]), ("on-failure", "5"))
            self.assertEqual(cp["Install"]["WantedBy"], "default.target")
            self.assertIn(f"host.py {sub} --host %h/.local/state/hass/host/host.json", cp["Service"]["ExecStart"])

    def test_receiver_and_worker_have_a_start_limit_in_unit_section(self):
        for svc in ("hass-receiver", "hass-worker"):
            cp = parse(f"{svc}.service")
            self.assertEqual((int(cp["Unit"]["StartLimitIntervalSec"]), int(cp["Unit"]["StartLimitBurst"])), (300, 5), svc)
            self.assertNotIn("StartLimitIntervalSec", cp["Service"], svc)
            self.assertNotIn("StartLimitBurst", cp["Service"], svc)

    def test_timers_and_oneshots_unchanged(self):
        for svc in ("hass-health", "hass-backup"):
            text = (DIR / f"{svc}.service").read_text("utf-8")
            self.assertNotIn("StartLimit", text, svc)

    def test_health_command_and_timers(self):
        exec_ = parse("hass-health.service")["Service"]["ExecStart"]
        for want in ("--alert-log %h/agent-work/modes/ALERTS.log", "--host-dir %h/.local/state/hass/host",
                     "--seen %h/.local/state/hass/health.seen", "--writer", "--model http://127.0.0.1:11434"):
            self.assertIn(want, exec_)
        self.assertEqual(parse("hass-health.service")["Service"]["SuccessExitStatus"], "1")
        self.assertEqual(parse("hass-health.timer")["Timer"]["OnCalendar"], "*:0/5")
        backup = parse("hass-backup.timer")["Timer"]
        self.assertEqual((backup["OnCalendar"], backup["Persistent"]), ("*-*-* 03:30 America/Los_Angeles", "true"))
        self.assertIn("statebackup.py create --state", parse("hass-backup.service")["Service"]["ExecStart"])
        for timer in ("hass-health", "hass-backup"): self.assertEqual(parse(f"{timer}.timer")["Install"]["WantedBy"], "timers.target")

    def test_the_console_stays_down_when_it_is_switched_off(self):
        cp = parse("hass-console.service")
        service = cp["Service"]
        self.assertEqual(service["ExecStart"], "/usr/bin/python3 -B -I %h/.local/share/hass/runtime/hass/console_server.py serve --host %h/.local/state/hass/host/host.json")
        self.assertEqual((service["Restart"], service["RestartPreventExitStatus"], cp["Unit"]["StartLimitBurst"]), ("on-failure", "2", "20"))
        self.assertIn("not installed by default", cp["Unit"]["Description"])

    def test_both_doors_are_ready_first_and_do_not_stop_with_the_console(self):
        """Believable bugs caught: starting with only one door, and taking a door down on a console stop."""
        console = parse("hass-console.service")["Unit"]
        door = parse("hass-console-door@.service")
        doors = ["hass-console-door@a.service", "hass-console-door@b.service"]
        self.assertEqual((console["Wants"].split(), console["After"].split()), (doors, doors))
        self.assertEqual(pre_start("hass-console.service"), ["/usr/bin/systemctl --user --quiet is-active " + name for name in doors])
        self.assertNotIn("Install", door)
        for key in ("PartOf", "BindsTo", "Requires", "Wants", "After", "Before", "PropagatesStopTo", "StopPropagatedFrom"):
            self.assertNotIn(key, door["Unit"])
        for key in ("Requires", "Requisite", "BindsTo", "PartOf", "PropagatesStopTo"):
            self.assertNotIn(key, console)
        self.assertFalse(door["Unit"].getboolean("StopWhenUnneeded", False))
        service = door["Service"]
        self.assertEqual((service["Type"], service["NotifyAccess"]), ("notify", "main"))
        self.assertEqual(service["ExecStart"], "/usr/bin/python3 -B -I %h/.local/share/hass/runtime/hass/console_server.py hold --host %h/.local/state/hass/host/host.json")

    def test_each_door_keeps_trying_even_if_it_exits_cleanly_or_the_port_stays_taken(self):
        door = parse("hass-console-door@.service")
        service = door["Service"]
        self.assertEqual((service["Restart"], service["RestartSec"], door["Unit"]["StartLimitIntervalSec"]), ("always", "1", "0"))
        self.assertNotIn("StartLimitIntervalSec", service)
        self.assertNotIn("RestartPreventExitStatus", service)

    def test_the_console_has_the_probed_limits(self):
        """Believable bug caught: the service still runs, but a limit on what it can use has disappeared."""
        service = parse("hass-console.service")["Service"]
        for key, value in (("MemoryMax", "192M"), ("TasksMax", "32"), ("CPUQuota", "100%"), ("LimitFSIZE", "64M"), ("LimitNOFILE", "128"), ("LimitCORE", "0")):
            with self.subTest(key=key):
                self.assertEqual(service.get(key), value)

    def test_clover_sync_is_a_read_only_hourly_oneshot(self):
        """HASS-CLOVER-2: a template only (the operator installs it after review); the token is never in the unit."""
        service = parse("hass-clover-sync.service")["Service"]
        self.assertEqual(service["Type"], "oneshot")
        self.assertEqual(service["ExecStart"], "/usr/bin/python3 -B %h/.local/share/hass/runtime/hass/clover/cli.py sync "
                                               "--host %h/.local/state/hass/host/host.json")
        self.assertEqual(service["SuccessExitStatus"], "1")
        text = (DIR / "hass-clover-sync.service").read_text("utf-8") + (DIR / "hass-clover-sync.timer").read_text("utf-8")
        for word in ("token", "Bearer", "Authorization", "--force", "StartLimit"):
            self.assertNotIn(word, text)
        timer = parse("hass-clover-sync.timer")
        self.assertEqual((timer["Timer"]["OnCalendar"], timer["Timer"]["Persistent"]), ("hourly", "true"))
        self.assertEqual(timer["Install"]["WantedBy"], "timers.target")


    def test_clover_reports_are_daily_cache_only(self):
        svc = parse("hass-clover-report.service")["Service"]
        self.assertEqual(svc["Type"], "oneshot")
        self.assertEqual(svc["ExecStart"], "/usr/bin/python3 -B %h/.local/share/hass/runtime/hass/clover/cli.py report --all "
                                         "--host %h/.local/state/hass/host/host.json")
        timer = parse("hass-clover-report.timer")
        self.assertEqual(timer["Timer"]["OnCalendar"], "*-*-* 06:00 America/Los_Angeles")
        self.assertEqual(timer["Timer"]["Persistent"], "true")
        self.assertEqual(timer["Install"]["WantedBy"], "timers.target")


if __name__ == "__main__":
    unittest.main()
