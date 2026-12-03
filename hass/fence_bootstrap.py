"""First-use fence directory on a quiescent local Linux filesystem. No fallback by pathname."""
import ctypes
import os
import stat
import struct


# linux/inotify.h: observe all entry insertions/removals, including renames, in the pinned parent.
_CREATE, _ISDIR = 0x100, 0x40000000
_MUTATIONS = _CREATE | 0x200 | 0x40 | 0x80 | 0x400 | 0x800
_EVENT = struct.Struct('=iIII')


def create_directory(parent, name):
    """Return the *held* fd; mkdirat does not return one. Reject intervening namespace changes.

    The parent must be private, local, with no mount changes (same trust boundary as later
    marker walks). Refuse on unsupported kernel/procfs, queue loss, or unexpected events.
    Never repair a directory's permissions or remove anything on failure.
    """
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        init, watch = libc.inotify_init1, libc.inotify_add_watch
    except AttributeError as exc:
        raise OSError('bootstrap-watch-unavailable') from exc
    events = init(os.O_CLOEXEC | os.O_NONBLOCK)
    if events < 0:
        raise OSError('bootstrap-watch-unavailable')
    try:
        wd = watch(events, os.fsencode(f'/proc/self/fd/{parent}'), _MUTATIONS)
        if wd < 0:
            raise OSError('bootstrap-watch-unavailable')
        os.mkdir(name, 0o700, dir_fd=parent)
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            # Only one event may precede acquisition of this fd: our exclusive mkdir. A
            # subsequent swap can't change this fd; all marker creates recheck its identity.
            data = os.read(events, 65536)
            if len(data) < _EVENT.size:
                raise OSError('bootstrap-watch-incomplete')
            desc, mask, cookie, size = _EVENT.unpack_from(data)
            if ((desc, mask, cookie) != (wd, _CREATE | _ISDIR, 0) or len(data) != _EVENT.size + size
                    or data[_EVENT.size:].rstrip(b'\0') != os.fsencode(name)):
                raise OSError('bootstrap-parent-not-quiet')
            st = os.fstat(child)
            if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
                raise OSError('bootstrap-directory-mode')
            os.fsync(child)
            os.fsync(parent)
        except BaseException:
            os.close(child)
            raise
        return child
    finally:
        os.close(events)
