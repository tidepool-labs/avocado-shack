"""AGE-8149: a process of ours gives up, for good, every file and connection it doesn't need. With the kernel's Landlock and seccomp, which need no special rights.

Why not in the service file: on this machine a service of an ordinary user can't have InaccessiblePaths, ProtectHome, ProtectSystem or IPAddressDeny.
systemd takes the lines and does nothing, without a word (tried on 2026-12-23 with systemd 255: such a unit read the file it was not to read).

`shut_in(read, write)`: from then on this process and what it starts can
- read what is under `read` and `write`, and change what is under `write`. Every other file or folder: PermissionError, whatever its owner and mode say;
- open no socket of any kind and connect nothing: not by TCP or UDP, and not to a socket file. Through the one of this user's own service manager it could
  otherwise have any program started outside of here. Landlock alone doesn't stop that;
- run no program, and signal or look into no other process.
What is open already stays open: so open the one port first. Files and connections are two locks because each kind of lock knows only its own things.
Call it before the first thread is started; it refuses when there is a second one. It counts for all threads that come later.
A path in `read` or `write` may have no link in it, also not in a folder on the way: the right would be for what it points to at that moment.
It raises Unconfined when the kernel can't do all of that; the caller must not go on then. Not covered: looking whether a name exists.
"""
import ctypes
import errno
import os
import platform
import stat
import struct

CREATE, ADD, RESTRICT, NO_NEW_PRIVS = 444, 445, 446, 38   # the three calls have these numbers on every kind of processor
OPEN, HERE, NO_LINKS = 437, -100, 0x04                     # openat2, and what it has over open: a link is refused in every part of the path, by the kernel, in one step
WRITE_FILE, READ_FILE, READ_DIR, TRUNCATE = 1 << 1, 1 << 2, 1 << 3, 1 << 14
ALL_FILES = (1 << 16) - 1                                  # everything version 5 knows, also running a program and talking to devices
CHANGE = WRITE_FILE | TRUNCATE | 1 << 5 | 1 << 7 | 1 << 8 | 1 << 13   # and: take a file away, make a folder, make a file, move one (never a socket, link or device)
OF_A_FILE = WRITE_FILE | READ_FILE | TRUNCATE
LISTEN, CONNECT = 1, 2
VERSION = 5

# The second lock. These numbers are those of x86_64 only; on anything else it refuses.
SECCOMP, FILTER, X86_64 = 317, 1, 0xC000003E
NEVER = {"socket": 41, "connect": 42, "sendmsg": 46, "bind": 49, "listen": 50, "socketpair": 53, "sendmmsg": 307,   # sendmsg can name a receiver and hand on open files
         "execve": 59, "execveat": 322,
         "kill": 62, "tkill": 200, "tgkill": 234, "rt_sigqueueinfo": 129, "rt_tgsigqueueinfo": 297, "ptrace": 101, "process_vm_readv": 310, "process_vm_writev": 311,
         "add_key": 248, "request_key": 249, "keyctl": 250}
SENDTO = 44      # an answer on a connection we have goes this way too, but then without a receiver
NEWER = 424      # from here on: new ways to do the above (io_uring opens sockets by itself) and what comes after them. Python and its libraries go on without
LOAD, SAME, FROM, GIVE, ALLOW, REFUSE = 0x20, 0x15, 0x35, 0x06, 0x7FFF0000, 0x00050000


class Unconfined(OSError):
    """The kernel can't do it."""


def _call(number, *args):
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    got = libc.syscall(ctypes.c_long(number), *args)
    if got < 0:
        raise Unconfined(ctypes.get_errno(), "kernel")
    return got


def _open(path):
    """The file or folder itself, only to name it in a rule."""
    how = struct.pack("=QQQ", os.O_PATH | os.O_CLOEXEC, 0, NO_LINKS)   # not O_NOFOLLOW: with O_PATH that opens a link as the last part
    try:
        return _call(OPEN, ctypes.c_int(HERE), os.fsencode(path), how, ctypes.c_size_t(len(how)))
    except Unconfined as exc:
        if exc.errno == errno.ELOOP:
            raise Unconfined(0, "a link") from None
        raise


def _filter():
    """The little program the kernel asks at every call: (what, jump when true, jump when false, value). It sees numbers only, so it can't be talked round."""
    no = (GIVE, 0, 0, REFUSE | errno.EPERM)
    steps = [(LOAD, 0, 0, 4), (SAME, 1, 0, X86_64), no,                                   # another kind of call, with other numbers
             (LOAD, 0, 0, 0), (FROM, 0, 1, NEWER), (GIVE, 0, 0, REFUSE | errno.ENOSYS)]   # "no such call": then they take the older one
    for number in sorted(NEVER.values()):
        steps += [(SAME, 0, 1, number), no]
    steps += [(SAME, 0, 6, SENDTO), (LOAD, 0, 0, 48), (SAME, 1, 0, 0), no, (LOAD, 0, 0, 52), (SAME, 1, 0, 0), no,   # both halves of the receiver's address
              (GIVE, 0, 0, ALLOW)]
    return b"".join(struct.pack("=HBBI", *step) for step in steps)


def shut_in(read, write):
    if platform.machine() != "x86_64" or _call(CREATE, None, ctypes.c_size_t(0), ctypes.c_uint(1)) < VERSION:
        raise Unconfined(0, "this kernel can't")
    if len(os.listdir("/proc/self/task")) != 1:
        raise Unconfined(0, "a thread is running already")
    rules = struct.pack("=QQ", ALL_FILES, LISTEN | CONNECT)   # and no port is let through
    fd = _call(CREATE, rules, ctypes.c_size_t(len(rules)), ctypes.c_uint(0))
    try:
        for paths, may in ((read, READ_FILE | READ_DIR), (write, READ_FILE | READ_DIR | CHANGE)):
            for path in paths:
                at = _open(path)
                try:
                    kind = os.fstat(at).st_mode   # of what was opened, not of the name
                    rule = struct.pack("=Qi", may if stat.S_ISDIR(kind) else may & OF_A_FILE, at)
                    _call(ADD, ctypes.c_int(fd), ctypes.c_int(1), rule, ctypes.c_uint(0))
                finally:
                    os.close(at)
        if ctypes.CDLL(None, use_errno=True).prctl(NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise Unconfined(ctypes.get_errno(), "prctl")
        _call(RESTRICT, ctypes.c_int(fd), ctypes.c_uint(0))
    finally:
        os.close(fd)
    steps = ctypes.create_string_buffer(code := _filter(), len(code))
    _call(SECCOMP, ctypes.c_uint(FILTER), ctypes.c_uint(0), struct.pack("@HP", len(code) // 8, ctypes.addressof(steps)))
