"""AGE-8149: a process of ours gives up, for good, every file and connection it doesn't need. With the kernel's Landlock, which needs no special rights.

Why not in the service file: on this machine a service of an ordinary user can't have InaccessiblePaths, ProtectHome, ProtectSystem or IPAddressDeny.
systemd takes the lines and does nothing, without a word (tried on 2026-12-23 with systemd 255: such a unit read the file it was not to read).

`shut_in(read, write, port)`: from then on this process and what it starts can
- read what is under `read` and `write`, and change what is under `write`. Every other file or folder: PermissionError, whatever its owner and mode say;
- listen on the TCP port `port`, and connect to nothing by TCP;
- run no program.
Call it before the first thread is started: it counts for the thread that calls it and for all that come from it. What is open already stays open.
It raises Unconfined when the kernel can't do all of that; the caller must not go on then. Not covered: UDP, and looking whether a name exists.
"""
import ctypes
import os
import struct
from pathlib import Path

CREATE, ADD, RESTRICT, NO_NEW_PRIVS = 444, 445, 446, 38   # the three calls have these numbers on every kind of processor
WRITE_FILE, READ_FILE, READ_DIR, TRUNCATE = 1 << 1, 1 << 2, 1 << 3, 1 << 14
ALL_FILES = (1 << 16) - 1                                  # everything version 5 knows, also running a program and talking to devices
CHANGE = WRITE_FILE | TRUNCATE | 1 << 5 | 1 << 7 | 1 << 8 | 1 << 13   # and: take a file away, make a folder, make a file, move one (never a socket, link or device)
OF_A_FILE = WRITE_FILE | READ_FILE | TRUNCATE
LISTEN, CONNECT = 1, 2
VERSION = 5


class Unconfined(OSError):
    """The kernel can't do it."""


def _call(number, *args):
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    got = libc.syscall(ctypes.c_long(number), *args)
    if got < 0:
        raise Unconfined(ctypes.get_errno(), "landlock")
    return got


def shut_in(read, write, port):
    if _call(CREATE, None, ctypes.c_size_t(0), ctypes.c_uint(1)) < VERSION:
        raise Unconfined(0, "landlock is too old")
    rules = struct.pack("=QQ", ALL_FILES, LISTEN | CONNECT)
    fd = _call(CREATE, rules, ctypes.c_size_t(len(rules)), ctypes.c_uint(0))
    try:
        for paths, may in ((read, READ_FILE | READ_DIR), (write, READ_FILE | READ_DIR | CHANGE)):
            for path in paths:
                at = os.open(path, os.O_PATH | os.O_CLOEXEC)
                try:
                    rule = struct.pack("=Qi", may if Path(path).is_dir() else may & OF_A_FILE, at)
                    _call(ADD, ctypes.c_int(fd), ctypes.c_int(1), rule, ctypes.c_uint(0))
                finally:
                    os.close(at)
        _call(ADD, ctypes.c_int(fd), ctypes.c_int(2), struct.pack("=QQ", LISTEN, port), ctypes.c_uint(0))
        if ctypes.CDLL(None, use_errno=True).prctl(NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise Unconfined(ctypes.get_errno(), "prctl")
        _call(RESTRICT, ctypes.c_int(fd), ctypes.c_uint(0))
    finally:
        os.close(fd)
