#!/usr/bin/env python3
"""AGE-8149: the private way from Cloudflare to the console's port, and nowhere else on this machine. It stands alone: the day's copy lies outside of Hass's runtime.

    tunnel.py key    Graham, once: takes the tunnel's key at a hidden prompt and saves it for this user only. It is never shown, also not when it is wrong.
    tunnel.py run    the service: locks itself in and becomes cloudflared with that key.

Where such a tunnel leads is a setting in the Cloudflare account, not here: one wrong line there and it would lead to any other program of this machine. So before
cloudflared starts, the kernel is told what this process may still reach: by TCP only the console's port and the port on which Cloudflare takes tunnels, and no socket
file (through those, docker or this user's service manager could be told what to do). cloudflared can't undo it. Not covered: UDP, which it needs for names and for Cloudflare.
"""
import base64
import ctypes
import errno
import getpass
import json
import os
import platform
import stat
import struct
import sys
import warnings
from pathlib import Path

HOME = Path.home()
KEY = HOME / ".config/hass/console/tunnel.token"
PROGRAM = HOME / ".local/bin/cloudflared"
PORTS = (8471, 7844)   # the console (its config.json names the same one), and Cloudflare's end of every tunnel
CREATE, ADD, RESTRICT, SECCOMP = 444, 445, 446, 317
CONNECT = 2            # Landlock, version 4: to connect by TCP
SOCKET, URING, X86_64, X32 = 41, 425, 0xC000003E, 0x40000000


def save(text, where):
    """The key alone, or the whole line Cloudflare shows with the key at its end. False when it isn't a tunnel's key; what stands there then stays."""
    key = (text.split() or [""])[-1]
    try:
        inside = json.loads(base64.b64decode(key, validate=True))
        if not all(isinstance(inside[part], str) and inside[part] for part in ("a", "t", "s")):
            return False
    except (ValueError, KeyError, TypeError):
        return False
    where.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    new = where.with_name(where.name + ".new")
    new.unlink(missing_ok=True)
    with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
        fh.write(key)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(new, where)
    return True


def _call(number, *args):
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    got = libc.syscall(ctypes.c_long(number), *args)
    if got < 0:
        raise OSError(ctypes.get_errno(), "the kernel can't lock the tunnel in")
    return got


def lock(ports):
    """For good, also for the program this process becomes. Raises when the kernel can't: then nothing may be started."""
    if platform.machine() != "x86_64" or _call(CREATE, None, ctypes.c_size_t(0), ctypes.c_uint(1)) < 4:
        raise OSError(errno.ENOSYS, "the kernel can't lock the tunnel in")
    rules = struct.pack("=QQ", 0, CONNECT)
    fd = _call(CREATE, rules, ctypes.c_size_t(len(rules)), ctypes.c_uint(0))
    for port in ports:
        _call(ADD, ctypes.c_int(fd), ctypes.c_int(2), struct.pack("=QQ", CONNECT, port), ctypes.c_uint(0))
    if ctypes.CDLL(None, use_errno=True).prctl(38, 1, 0, 0, 0) != 0:   # no new privileges; both locks ask for it
        raise OSError(ctypes.get_errno(), "prctl")
    _call(RESTRICT, ctypes.c_int(fd), ctypes.c_uint(0))
    os.close(fd)
    load, same, least, give, no = 0x20, 0x15, 0x35, 0x06, 0x00050000 | errno.EPERM
    steps = [(load, 0, 0, 4), (same, 0, 7, X86_64),                      # another kind of call, with other numbers: no
             (load, 0, 0, 0), (least, 5, 0, X32), (same, 4, 0, URING),   # the second way to every call: no
             (same, 0, 2, SOCKET), (load, 0, 0, 16), (same, 1, 0, 1),    # a socket for socket files: no
             (give, 0, 0, 0x7FFF0000), (give, 0, 0, no)]
    code = b"".join(struct.pack("=HBBI", *step) for step in steps)
    kept = ctypes.create_string_buffer(code, len(code))
    _call(SECCOMP, ctypes.c_uint(1), ctypes.c_uint(0), struct.pack("@HP", len(steps), ctypes.addressof(kept)))


def run(key, program, ports=PORTS):
    seen = os.lstat(key)
    if not stat.S_ISREG(seen.st_mode) or seen.st_uid != os.getuid() or seen.st_mode & 0o077:
        raise OSError(errno.EPERM, "the key file must be a plain file of this user that nobody else can read")
    lock(ports)
    # Nothing of ours is handed on, no TUNNEL_... setting and no settings file of another tunnel. "info" doesn't log what passes; "debug" would.
    os.execve(program, [str(program), "tunnel", "--config", "/dev/null", "--no-autoupdate", "--no-prechecks", "--loglevel", "info", "--management-diagnostics=false",
                        "--metrics", "127.0.0.1:0", "run", "--token-file", str(key)], {"HOME": "/nonexistent", "PATH": "/usr/bin:/bin"})


def main(args):
    if args == ["key"]:
        warnings.simplefilter("error", getpass.GetPassWarning)   # where it can't be hidden, getpass would only warn and show it
        try:
            good = save(getpass.getpass("The tunnel's key (nothing is shown while you paste): "), KEY)
        except getpass.GetPassWarning:
            print("This needs a real terminal, so that the key isn't shown. Nothing was saved.")
            return 1
        except (EOFError, KeyboardInterrupt):
            good = False
        print("Saved." if good else "That isn't a tunnel's key. Nothing was saved.")
        return 0 if good else 1
    if args == ["run"]:
        try:
            run(KEY, PROGRAM)
        except OSError as exc:
            print(f"the tunnel doesn't start: {exc.strerror}", file=sys.stderr)
            return 2
    print("tunnel.py key | run", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
