"""Test harness for hass/tests/test_clover_sender.py: ONE supervisor in a fresh, single-threaded interpreter (as the attended
`cli.py session run` is), forking the real sender with the synthetic logged till. Offline only (sandbox config, fake token).

python3 -B -m hass.tests.clover_sender_harness STATE [--seconds S] [--stdin] [--no-pidfd] [--no-kill] [--ro-stop]
                                                    [--child serve|exit|stall-finish] [--block-output]
                                                    [--delay-output-start] [--fail-output-start]
Prints the sender's events and, last, the supervisor's result - one JSON line each.
"""
import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

from hass.clover import admission, cli, sender
from hass.clover.chat import BundleEngine
from hass.clover.client import CloverWriteClient
from hass.clover.config import from_settings
from hass.tests.test_clover_one_item import NewItemTill

OWNER = ("mike", "private")


def config(state):
    return from_settings({"environment": "sandbox", "merchantId": "FAKEMERCH0001", "tokenFile": str(state / "fake-read"),
                          "writeTokenFile": str(state / "fake-write"), "writes": True, "liveApproved": True, "writeMode": "live"})


def factory_for(transport):
    def factory(token, check=None):
        return CloverWriteClient("FAKEMERCH0001", token, transport, min_interval=0, check=check)
    return factory


def engine(state, transport=None):
    """The chat worker's engine: the production chat class (hass/host.py builds a BundleEngine)."""
    return BundleEngine(state, config(state), factory_for(transport), mike=OWNER, clock=time.time, attended=True)


class LoggedTill(NewItemTill):
    """Every write waits at the barrier (a blocking step after connection setup) when `barrier-armed` exists, then the
    pre-byte check, then its START is logged with fsync - only then would request bytes leave."""

    def __init__(self, folder):
        super().__init__()
        self.folder = folder

    def send_checked(self, req, before):
        if (self.folder / "barrier-armed").exists():
            (self.folder / "at-barrier").write_text(str(os.getpid()))
            while not (self.folder / "release").exists():
                time.sleep(0.02)
        before()
        with open(self.folder / "starts.log", "a") as fh:
            fh.write(json.dumps([req.method, req.url.split("/FAKEMERCH0001")[1]]) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return self(req)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("state")
    ap.add_argument("--seconds", type=float, default=60)
    ap.add_argument("--stdin", action="store_true")
    ap.add_argument("--no-pidfd", action="store_true")
    ap.add_argument("--no-kill", action="store_true")
    ap.add_argument("--ro-stop", action="store_true")
    ap.add_argument("--child", default="serve", choices=("serve", "exit", "stall-finish"))
    ap.add_argument("--block-output", action="store_true")   # the event sink never returns (a stalled terminal)
    ap.add_argument("--delay-output-start", action="store_true")   # output-thread startup waits for `startup-released`
    ap.add_argument("--fail-output-start", action="store_true")    # output-thread startup raises
    args = ap.parse_args()
    state = Path(args.state)

    def serve(report):
        (state / "sender.pid").write_text(str(os.getpid()))
        eng = cli.sender_engine(state, config(state), factory_for(LoggedTill(state)), time.time)   # as `session run` builds it
        if args.child == "exit":
            return 0
        if args.child == "stall-finish":   # killed after the change settled and the journal lock was released
            real = sender.finish

            def stall(journal, code, out):
                (state / "at-barrier").write_text(str(os.getpid()))
                time.sleep(60)
                real(journal, code, out)
            sender.finish = stall
        return sender.serve(eng.journal, eng, config(state), 5, time.time, report)

    patches = []

    def on_event(event):
        if args.block_output:
            (state / "output-blocked").write_text("1")
            threading.Event().wait()
        print(json.dumps(event, sort_keys=True), flush=True)
        if args.ro_stop and event.get("event") == "open":
            # from now on, in THIS (supervisor) process only: the gate folder reads as a read-only mount, mode still 0700
            real = os.fstatvfs

            class RO:
                def __init__(self, st):
                    self.f_flag = st.f_flag | os.ST_RDONLY
            p = patch.object(admission.os, "fstatvfs", lambda fd: RO(real(fd)))
            p.start()
            patches.append(p)

    if args.delay_output_start or args.fail_output_start:   # the supervisor's output-thread startup stalls / fails
        real_start = threading.Thread.start

        def start(thread):
            if thread.name == "clover-sender-output":
                if args.fail_output_start:
                    raise RuntimeError("can't start new thread")
                (state / "startup-waiting").write_text("1")
                while not (state / "startup-released").exists():
                    time.sleep(0.01)
            return real_start(thread)
        patches.append(patch.object(threading.Thread, "start", start))
        patches[-1].start()
    if args.no_pidfd:
        patches.append(patch.object(os, "pidfd_open", side_effect=OSError("no pidfd")))
        patches[-1].start()
    if args.no_kill:   # the supervisor must never signal a bare pid on this path
        patches.append(patch.object(os, "kill", side_effect=AssertionError("a bare pid was signalled")))
        patches[-1].start()
    sup = sender.Supervisor(engine(state).journal, 5, serve, time.time, seconds=args.seconds, on_event=on_event,
                            stdin=sys.stdin if args.stdin else None)
    result = sup.run()
    print(json.dumps({"final": result}, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
