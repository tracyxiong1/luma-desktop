"""File name display and Linux directory watches shared by Files and Shell workers."""
import ctypes
import os
import struct

_ESCAPES = {'\n': '\\n', '\r': '\\r', '\t': '\\t'}


def display(value):
    # Keep undecodable Linux names in internal paths, replace only for display.
    text = os.fsencode(str(value)).decode('utf-8', 'replace')
    return ''.join(_ESCAPES.get(c, f'\\x{ord(c):02x}') if ord(c) < 32 or ord(c) == 127 else c
                   for c in text)


def _inotify():
    libc = ctypes.CDLL(None, use_errno=True)
    libc.inotify_init1.argtypes = [ctypes.c_int]
    libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
    return libc


def watch(path):
    # Watch setup can itself touch slow filesystems; keep it in this worker.
    libc = _inotify()
    fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
    if fd < 0:
        return None, ctypes.get_errno()
    if libc.inotify_add_watch(fd, os.fsencode(path), 0x00000fce) < 0:
        error = ctypes.get_errno()
        os.close(fd)
        return None, error
    return fd, None


ENTRY_EVENTS = 0x000003CC  # attrib, close-write, move, create, delete
SELF_EVENTS = 0x00002C00  # delete-self, move-self, unmount
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000
IN_ONLYDIR = 0x01000000
IN_ISDIR = 0x40000000
EVENT = struct.Struct('=iIII')


class DirectoryWatches:
    """Share an inotify fd across sets of whole directories and named children."""

    def __init__(self):
        self.libc = _inotify()
        self.fd = -1
        self.watches = {}

    def update(self, directories, parents, limit=None):
        """Return (new watches, all paths watched). Aliases can share a descriptor."""
        if self.fd < 0:
            self.fd = self.libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if self.fd < 0:
            return False, False

        targets = sorted(parents.keys() | directories)
        complete = limit is None or len(targets) <= limit
        active = {}
        for path in targets[:limit]:
            descriptor = self.libc.inotify_add_watch(self.fd, os.fsencode(path), ENTRY_EVENTS | SELF_EVENTS | IN_ONLYDIR)
            if descriptor < 0:
                complete = False
                continue
            tree, names = active.get(descriptor, (False, set()))
            active[descriptor] = (tree or path in directories, names | parents.get(path, set()))
        for descriptor in self.watches.keys() - active.keys():
            self.libc.inotify_rm_watch(self.fd, descriptor)
        added = bool(active.keys() - self.watches.keys())
        self.watches = active
        return added, complete

    def notified(self, accept=None):
        if self.fd < 0:
            return False
        try:
            events = os.read(self.fd, 65536)
        except BlockingIOError:
            return False
        except OSError:
            self.close()
            return True
        offset = 0
        while offset < len(events):
            descriptor, mask, _, length = EVENT.unpack_from(events, offset)
            offset += EVENT.size
            name = events[offset:offset+length].rstrip(b'\0')
            offset += length
            tree, children = self.watches.get(descriptor, (False, ()))
            if (mask & IN_Q_OVERFLOW
                    or descriptor in self.watches and (not name or mask & (SELF_EVENTS | IN_IGNORED))
                    or name in children
                    or tree and (accept is None or accept(mask, name))):
                return True
        return False

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
        self.watches.clear()
