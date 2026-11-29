"""Run the four fast-check fixtures inside the shell entry point's network namespace."""

import ctypes as c
import errno
from pathlib import Path
import socket
import sys
import unittest


def ipv4_only():
    """Prevent Chromium's built-in IPv6 reachability probe before connect()."""
    # The namespace already restricts IPv4 to loopback. The HTTP fixture uses
    # 127.0.0.1; refusing IPv6 sockets also prevents attempted public IPv6 connects.
    class ArgCmp(c.Structure):
        _fields_ = [("arg", c.c_uint), ("op", c.c_int),
                    ("datum_a", c.c_uint64), ("datum_b", c.c_uint64)]

    def bind(name, result, *args):
        fn = getattr(seccomp, name)
        fn.restype, fn.argtypes = result, args
        return fn

    seccomp = c.CDLL("libseccomp.so.2")
    init = bind("seccomp_init", c.c_void_p, c.c_uint32)
    load = bind("seccomp_load", c.c_int, c.c_void_p)
    release = bind("seccomp_release", None, c.c_void_p)
    resolve = bind("seccomp_syscall_resolve_name", c.c_int, c.c_char_p)
    add = bind("seccomp_rule_add_array", c.c_int, c.c_void_p, c.c_uint32,
               c.c_int, c.c_uint, c.POINTER(ArgCmp))
    allow, errno_action, compare_eq = 0x7fff0000, 0x00050000, 4
    ctx = init(allow)
    if not ctx:
        raise OSError("seccomp_init failed")
    try:
        family = ArgCmp(0, compare_eq, socket.AF_INET6, 0)
        if add(ctx, errno_action | errno.EAFNOSUPPORT, resolve(b"socket"), 1, c.byref(family)) != 0:
            raise OSError("could not add the IPv6 socket restriction")
        if load(ctx) != 0:
            raise OSError("could not activate the IPv6 socket restriction")
    finally:
        release(ctx)


def main(names):
    try:
        ipv4_only()
    except OSError as exc:
        print(f"Fast check cannot isolate the browser: {exc}", file=sys.stderr)
        return 1
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    suite = unittest.defaultTestLoader.loadTestsFromNames(names)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if (result.testsRun != 4 or not result.wasSuccessful()
            or result.skipped or result.expectedFailures):
        print("Fast check requires exactly four passing tests (no skips or expected failures).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
