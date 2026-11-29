"""CL2a-2 (part of #679; ASTRA-CLOVER-GATE-1 table row 3): the one attended foreground sender and its independent veto, with
REAL processes. The supervisor runs in a fresh single-threaded interpreter (hass/tests/clover_sender_harness.py, as the
attended `cli.py session run` does) and forks the sender; the synthetic till lives in the sender and logs every request
START (the moment bytes would be handed over) to a file. This test process is the chat worker and the other terminal.

Run: python3 -B -m unittest hass.tests.test_clover_sender -v
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from hass.clover import admission, drafts as d, sender
from hass.tests import clover_sender_harness as harness
from hass.tests.test_clover_client import FAKE_TOKEN

OWNER = harness.OWNER
REPO = Path(__file__).resolve().parents[2]


class SenderCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        os.chmod(self.state, 0o700)
        for name in ("fake-write", "fake-read"):
            (self.state / name).write_text(FAKE_TOKEN)
            (self.state / name).chmod(0o600)
        self.cfg = harness.config(self.state)
        self.chat = harness.engine(self.state)   # the chat worker's engine: same journal, never the sender
        self.assertEqual(admission.close_session(self.chat.journal, time.time)["result"], "ok")   # installs the FENCE
        self.proc = None
        self.addCleanup(self._reap)

    def supervise(self, *flags):
        self.proc = subprocess.Popen([sys.executable, "-B", "-m", "hass.tests.clover_sender_harness", str(self.state), *flags],
                                     cwd=REPO, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        return self.proc

    def _reap(self):
        if self.proc and self.proc.poll() is None:
            sender.remote(self.chat.journal, "stop")
            try:
                self.proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.communicate()

    def finished(self, limit=20):
        out, _ = self.proc.communicate(timeout=limit)
        lines = [json.loads(x) for x in out.splitlines() if x.strip()]
        self.assertIn("final", lines[-1], lines)
        self.proc = None
        return lines[-1]["final"]

    def until(self, test, limit=10.0):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            if test():
                return True
            time.sleep(0.02)
        self.fail("timed out")

    def is_open(self):
        with self.chat.journal.locked() as db:
            db.executescript(admission.SCHEMA)
            sess = admission.session(db)
        return bool(sess) and sess.get("state") == "open" and sess.get("proved") is True

    def starts(self):
        log = self.state / "starts.log"
        return [tuple(json.loads(x)) for x in log.read_text().splitlines()] if log.exists() else []

    def offer(self, name="Blue mug", engine=None):
        draft = d.build_create_counted(name, "14.00", None, "5", [], self.cfg)
        return (engine or self.chat).offer(draft, sender=OWNER[0], chat=OWNER[1])[0]

    def yes_in_thread(self, code):
        out = []

        def run():
            try:
                out.append(self.chat.handle("yes " + code, sender=OWNER[0], chat=OWNER[1]))
            except d.DraftRefused as exc:
                out.append(("refused", str(exc)))
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t, out

    @staticmethod
    def gone(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def pid(self):
        self.until(lambda: (self.state / "sender.pid").exists())
        return int((self.state / "sender.pid").read_text())


class PositiveControl(SenderCase):
    def test_one_yes_through_the_sender_creates_and_counts_once(self):
        self.supervise()
        self.until(self.is_open)
        self.assertFalse(self.chat.session.holds())                 # the chat worker never holds authority
        self.assertEqual(admission.open_session(self.chat.journal, self.cfg, 5, time.time)["reason"], "practice-only")
        code = self.offer()
        t, out = self.yes_in_thread(code)
        t.join(30)
        self.assertEqual(out, ["applied"])
        self.assertEqual(self.starts(), [("POST", "/items"), ("PUT", "/item_stocks/NEWITEM")])
        t, again = self.yes_in_thread(code)                         # replay: nothing more
        t.join(30)
        self.assertEqual(again[0][0], "refused")
        self.assertEqual(len(self.starts()), 2)
        self.assertEqual(sender.remote(self.chat.journal, "close")["sender"], "dead")
        out = self.finished()
        self.assertEqual((out["result"], out["cause"], out["fence"]), ("ok", "close", "present"))


class Veto(SenderCase):
    """Design row 3: the sender holds the journal lock at the pre-byte barrier; each stop source retires it at once."""

    def held_at_barrier(self, *flags):
        (self.state / "barrier-armed").write_text("1")
        self.supervise(*flags)
        self.until(self.is_open)
        t, out = self.yes_in_thread(self.offer())
        self.until(lambda: (self.state / "at-barrier").exists())
        return int((self.state / "at-barrier").read_text()), t, out

    def after_veto(self, pid, t, out, result):
        (self.state / "release").write_text("1")                    # a released barrier: the sender is gone, nothing starts
        time.sleep(0.3)
        self.assertEqual(self.starts(), [])
        self.assertEqual(result["sender"], "dead")
        self.assertTrue(self.gone(pid))
        t.join(30)
        self.assertEqual(out, ["uncertain"])                        # spent, interrupted: read back by hand, never resent
        with self.chat.journal.locked() as db:
            handed = [r[0] for r in db.execute("SELECT state FROM handoffs")]
            change = db.execute("SELECT status FROM changes").fetchone()[0]
        self.assertEqual((handed, change), (["dead"], "uncertain"))
        reloaded = harness.engine(self.state)                       # a reload / new worker: closed, sends nothing
        with self.assertRaises(d.DraftRefused):
            self.offer("Red mug", reloaded)
        self.assertEqual(self.starts(), [])

    def test_operator_stop_from_another_terminal(self):
        pid, t, out = self.held_at_barrier()
        answer = sender.remote(self.chat.journal, "stop")
        result = self.finished()
        self.assertEqual(answer, result)
        self.assertEqual((result["result"], result["cause"], result["stop"], result["fence"]), ("ok", "stop", "present", "present"))
        self.after_veto(pid, t, out, result)

    def test_operator_stop_at_the_supervisor_terminal(self):
        pid, t, out = self.held_at_barrier("--stdin")
        self.proc.stdin.write("stop\n")
        self.proc.stdin.flush()
        result = self.finished()
        self.assertEqual((result["result"], result["source"], result["stop"]), ("ok", "operator", "present"))
        self.after_veto(pid, t, out, result)

    def test_operator_close_from_another_terminal(self):
        pid, t, out = self.held_at_barrier()
        result = sender.remote(self.chat.journal, "close")
        self.finished()
        self.assertEqual((result["result"], result["cause"], result["stop"], result["fence"]), ("ok", "close", "absent", "present"))
        self.after_veto(pid, t, out, result)

    def test_session_end_timer(self):
        pid, t, out = self.held_at_barrier("--seconds", "1.5")
        result = self.finished()
        self.assertEqual((result["result"], result["source"], result["stop"], result["fence"]), ("ok", "timer", "absent", "present"))
        self.after_veto(pid, t, out, result)

    def test_stop_storage_unusable_is_a_closure_fault_but_the_sender_is_dead(self):
        pid, t, out = self.held_at_barrier("--ro-stop")   # supervisor only: gate folder on a read-only mount, mode 0700
        answer = sender.remote(self.chat.journal, "stop")
        result = self.finished()
        self.assertEqual(answer, result)
        self.assertEqual((result["result"], result["sender"]), ("closure-fault", "dead"))
        self.assertNotEqual(result.get("stop"), "present")
        (self.state / "release").write_text("1")
        time.sleep(0.3)
        self.assertEqual(self.starts(), [])
        self.assertTrue(self.gone(pid))


class Lifetime(SenderCase):
    def test_no_kill_capability_opens_nothing(self):
        self.supervise("--no-pidfd")
        self.assertEqual(self.finished(), {"result": "refused", "reason": "no-kill-capability"})
        self.assertFalse(self.is_open())
        self.assertEqual(admission.marker(self.chat.journal, "FENCE"), "present")
        self.assertFalse((self.state / "sender.pid").exists())       # the sender was never released to run

    def test_second_supervisor_is_refused(self):
        self.supervise()
        self.until(self.is_open)
        first = self.proc
        second = subprocess.run([sys.executable, "-B", "-m", "hass.tests.clover_sender_harness", str(self.state)],
                                cwd=REPO, capture_output=True, text=True, timeout=30)
        self.assertEqual(json.loads(second.stdout.splitlines()[-1])["final"]["result"], "refused")
        self.assertIs(self.proc, first)
        sender.remote(self.chat.journal, "close")
        self.finished()

    def test_sender_exit_closes_without_any_pid_signal(self):
        self.supervise("--no-kill", "--child", "exit")
        result = self.finished()
        self.assertEqual((result["result"], result["reason"], result["source"], result["fence"]),
                         ("refused", "sender-exited", "sender-exited", "present"))   # it never opened: not "ok"

    def test_ctrl_c_at_the_supervisor_is_an_emergency_stop(self):
        (self.state / "barrier-armed").write_text("1")
        self.supervise()
        self.until(self.is_open)
        t, out = self.yes_in_thread(self.offer())
        self.until(lambda: (self.state / "at-barrier").exists())
        pid = int((self.state / "at-barrier").read_text())
        os.kill(pid, signal.SIGINT)                                 # the terminal's Ctrl-C reaches the sender too: ignored
        time.sleep(0.3)
        self.assertFalse(self.gone(pid))
        self.proc.send_signal(signal.SIGINT)                        # the supervisor's Ctrl-C: kill first, then STOP
        result = self.finished()
        self.assertEqual((result["result"], result["source"], result["sender"], result["stop"]), ("ok", "interrupted", "dead", "present"))
        (self.state / "release").write_text("1")
        t.join(30)
        self.assertEqual((out, self.starts()), (["uncertain"], []))

    def test_supervisor_death_kills_the_sender_and_nothing_adopts_the_session(self):
        self.supervise()
        self.until(self.is_open)
        pid = self.pid()
        self.proc.send_signal(signal.SIGKILL)                       # no clean-up code of the supervisor runs
        self.proc.wait(10)
        self.proc = None
        self.until(lambda: self.gone(pid), 5)                       # PR_SET_PDEATHSIG: the sender cannot outlive it
        # the journal still shows the opened row and FENCE is down, but nothing holds authority: a yes is never taken up
        with patch.object(sender, "HANDOFF_SECONDS", 0.5):
            t, out = self.yes_in_thread(self.offer())
            t.join(10)
        self.assertEqual(out, [("refused", sender.NOT_TAKEN)])
        self.assertEqual(self.starts(), [])
        again = sender.Supervisor(self.chat.journal, 5, lambda report: 0, time.time).run()
        self.assertEqual(again, {"result": "refused", "reason": "fence-not-present"})   # a new process starts closed
        self.assertEqual(admission.close_session(self.chat.journal, time.time)["result"], "ok")

    def test_interruption_at_journal_lock_exit_keeps_the_settled_result(self):
        """Checker follow-up (#700): the sender killed right after the change settled and the journal lock was released,
        before it reported back: the chat reports the journal's own settlement; nothing is resent."""
        self.supervise("--child", "stall-finish")
        self.until(self.is_open)
        t, out = self.yes_in_thread(self.offer())
        self.until(lambda: (self.state / "at-barrier").exists())
        result = sender.remote(self.chat.journal, "stop")
        self.assertEqual((result["result"], result["sender"]), ("ok", "dead"))
        t.join(30)
        self.assertEqual(out, ["applied"])
        self.assertEqual(self.starts(), [("POST", "/items"), ("PUT", "/item_stocks/NEWITEM")])
        self.finished()


if __name__ == "__main__":
    unittest.main()
