"""AGE-8149: a process of ours gives up, for good, every file and connection it doesn't need. With the kernel's Landlock and seccomp, which need no special rights.

Why not in the service file: on this machine a service of an ordinary user can't have InaccessiblePaths, ProtectHome, ProtectSystem or IPAddressDeny.
systemd takes the lines and does nothing, without a word (tried on 2026-12-23 with systemd 255: such a unit read the file it was not to read).

`shut_in(read, write)`: from then on this process and what it starts can
- read what is under `read` and `write`, and change what is under `write`. Every other file or folder: PermissionError, whatever its owner and mode say;
- open no socket of any kind and connect nothing: not by TCP or UDP, and not to a socket file. Through the one of this user's own service manager it could
  otherwise have any program started outside of here. Landlock alone doesn't stop that;
- run no program, and signal or look into no other process.
What is open already stays open: the console opens its one port and calls close_extra before shutting in. Files and connections are two locks because each knows only its own things.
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
CLOSE_RANGE = 436
WRITE_FILE, READ_FILE, READ_DIR, TRUNCATE = 1 << 1, 1 << 2, 1 << 3, 1 << 14
ALL_FILES = (1 << 16) - 1                                  # everything version 5 knows, also running a program and talking to devices
CHANGE = WRITE_FILE | TRUNCATE | 1 << 5 | 1 << 7 | 1 << 8 | 1 << 13   # and: take a file away, make a folder, make a file, move one (never a socket, link or device)
OF_A_FILE = WRITE_FILE | READ_FILE | TRUNCATE
LISTEN, CONNECT = 1, 2
VERSION = 5

# The second lock. These numbers are those of x86_64 only; on anything else it refuses.
SECCOMP, FILTER, X86_64 = 317, 1, 0xC000003E
CALLS = {
    # Python's file reads and writes, and SQLite's reads, journal and temporary files. Landlock decides which files.
    "read": 0, "write": 1, "close": 3, "stat": 4, "fstat": 5, "lstat": 6, "lseek": 8, "pread64": 17, "pwrite64": 18, "access": 21, "fsync": 74, "fdatasync": 75, "ftruncate": 77,
    "getcwd": 79, "rename": 82, "mkdir": 83, "unlink": 87, "readlink": 89, "getdents64": 217, "openat": 257, "newfstatat": 262,
    # Taking, timing, reading and hanging up on visitors to the port we already opened.
    "poll": 7, "recvfrom": 45, "shutdown": 48, "getsockname": 51, "accept4": 288,
    # Python, libc and scrypt allocate, resize, discard and free memory.
    "munmap": 11, "brk": 12, "mremap": 25, "madvise": 28,
    # Signal delivery, pthread start, waits, exit and libc's per-thread bookkeeping.
    "rt_sigaction": 13, "rt_sigprocmask": 14, "rt_sigreturn": 15, "sched_yield": 24, "pause": 34, "exit": 60, "sigaltstack": 131,
    "gettid": 186, "futex": 202, "restart_syscall": 219, "exit_group": 231, "set_robust_list": 273, "rseq": 334,
    # SQLite, Python's timers and sign-in: our own identity, the time and random bytes.
    "getpid": 39, "gettimeofday": 96, "getuid": 102, "geteuid": 107, "clock_gettime": 228, "clock_nanosleep": 230, "getrandom": 318,
}
MMAP, MPROTECT, IOCTL, SENDTO, CLONE, FCNTL = 9, 10, 16, 44, 56, 72
PROT_EXEC, READ_IMPLIES_EXEC = 4, 0x0400000
CLONE_THREAD, PTHREAD_FLAGS = 0x10000, 0x7d0f00   # glibc pthread flags, also allowing CLONE_CHILD_SETTID
NEWER = 424      # ENOSYS lets libc fall back, for example from clone3 to clone. The x32 numbers are also above this.
LOAD, SAME, FROM, BIT, GIVE, ALLOW, REFUSE = 0x20, 0x15, 0x35, 0x45, 0x06, 0x7FFF0000, 0x00050000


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


def close_extra(keep):
    """Keep stdin, stdout, stderr and the listening socket, even if the starter left files above our fd limit."""
    if keep > 3:
        _call(CLOSE_RANGE, ctypes.c_uint(3), ctypes.c_uint(keep - 1), ctypes.c_uint(0))
    _call(CLOSE_RANGE, ctypes.c_uint(max(3, keep + 1)), ctypes.c_uint(-1), ctypes.c_uint(0))


def _filter():
    """The little program the kernel asks at every call: (what, jump when true, jump when false, value). It sees numbers only, so it can't be talked round."""
    yes, no = (GIVE, 0, 0, ALLOW), (GIVE, 0, 0, REFUSE | errno.EPERM)
    steps = [(LOAD, 0, 0, 4), (SAME, 1, 0, X86_64), no,                                   # another kind of call, with other numbers
             (LOAD, 0, 0, 0), (FROM, 0, 1, NEWER), (GIVE, 0, 0, REFUSE | errno.ENOSYS)]   # "no such call": then they take the older one

    def only(number, *body):
        steps.extend(((SAME, 0, len(body), number), *body))

    def arg(n, high=False):
        return LOAD, 0, 0, 16 + 8 * n + 4 * high   # x86_64 is little endian

    def one_of(number, n, *values):
        only(number, arg(n), *(step for value in values for step in ((SAME, 0, 1, value), yes)), no)

    for number in CALLS.values():
        only(number, yes)
    for number in (MMAP, MPROTECT):   # allocator and thread stacks, never new executable memory
        only(number, arg(2), (BIT, 0, 1, PROT_EXEC), no, yes)
    only(CLONE, arg(0, high=True), (SAME, 1, 0, 0), no, arg(0), (BIT, 0, 1, 0xffffffff ^ PTHREAD_FLAGS), no, (BIT, 1, 0, CLONE_THREAD), no, yes)
    only(SENDTO, arg(4), (SAME, 1, 0, 0), no, arg(4, high=True), (SAME, 1, 0, 0), no, yes)   # answer only on a connected socket
    one_of(IOCTL, 1, 0x5401, 0x5421)   # TCGETS (is it a terminal?) and FIONBIO (socket timeouts)
    one_of(FCNTL, 1, 1, 2, 3, 4, 5, 6, 7)   # F_GETFD/F_SETFD, F_GETFL/F_SETFL, F_GETLK/F_SETLK/F_SETLKW; no other owner or descriptor
    steps.append(no)   # also all prctl calls: we set no_new_privs before this filter
    return b"".join(struct.pack("=HBBI", *step) for step in steps)


def shut_in(read, write):
    if platform.machine() != "x86_64" or _call(CREATE, None, ctypes.c_size_t(0), ctypes.c_uint(1)) < VERSION:
        raise Unconfined(0, "this kernel can't")
    if len(os.listdir("/proc/self/task")) != 1:
        raise Unconfined(0, "a thread is running already")
    try:
        with open("/proc/self/personality") as fh:
            personality = int(fh.read(), 16)
    except (OSError, ValueError) as exc:
        raise Unconfined(0, "can't check how it maps memory") from exc
    if personality & READ_IMPLIES_EXEC:
        raise Unconfined(0, "reads would also be executable")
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
