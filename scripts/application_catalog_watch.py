"""Watch the XDG application trees owned by the session catalog worker."""
import ctypes
import os
import struct
import time

from desktop_catalog import data_roots

ENTRY_EVENTS = 0x000003CC  # attrib, close-write, move, create, delete
SELF_EVENTS = 0x00002C00  # delete-self, move-self, unmount
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000
IN_ONLYDIR = 0x01000000
IN_ISDIR = 0x40000000
EVENT = struct.Struct('=iIII')
WATCH_LIMIT = 512
COALESCE_SECONDS = .15
RETRY_SECONDS = 1
RECONCILE_SECONDS = 10


class CatalogWatch:
    def __init__(self, environment):
        self.roots = data_roots(environment)
        self.libc = ctypes.CDLL(None)
        self.libc.inotify_init1.argtypes = (ctypes.c_int,)
        self.libc.inotify_add_watch.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        self.libc.inotify_rm_watch.argtypes = (ctypes.c_int, ctypes.c_int)
        self.fd = -1
        self.watches = {}
        self.next_scan = float('inf')

    def sync(self, directories):
        """Follow topology from the last discovery, including missing roots."""
        now = time.monotonic()
        if self.fd < 0:
            self.fd = self.libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if self.fd < 0:
            self.next_scan = now + RETRY_SECONDS
            return

        parents = {}
        for root in self.roots:
            for path in (root, root/'applications'):
                parent = path.parent
                while parent != parent.parent:
                    try:
                        if parent.is_dir():
                            break
                    except OSError:
                        # The nearest readable ancestor can still signal that
                        # the inaccessible branch was replaced or unlocked.
                        pass
                    path, parent = parent, parent.parent
                parents.setdefault(parent, set()).add(os.fsencode(path.name))
        targets = sorted(parents.keys() | directories)
        complete = len(targets) <= WATCH_LIMIT
        active = {}
        for path in targets[:WATCH_LIMIT]:
            descriptor = self.libc.inotify_add_watch(self.fd, os.fsencode(path), ENTRY_EVENTS | SELF_EVENTS | IN_ONLYDIR)
            if descriptor < 0:
                complete = False
                continue
            tree, names = active.get(descriptor, (False, set()))
            active[descriptor] = (tree or path in directories, names | parents.get(path, set()))
        for descriptor in self.watches.keys() - active.keys():
            self.libc.inotify_rm_watch(self.fd, descriptor)

        # Re-scan after attaching new watches to cover changes between listing
        # a directory and subscribing to it. A slow pass also covers external
        # link targets and TryExec paths outside the watched directories.
        if active.keys() - self.watches.keys():
            delay = COALESCE_SECONDS
        else:
            delay = RECONCILE_SECONDS if complete else RETRY_SECONDS
        self.watches = active
        self.next_scan = now + delay

    def changed(self):
        now = time.monotonic()
        if self.fd >= 0:
            try:
                events = os.read(self.fd, 65536)
            except BlockingIOError:
                events = b''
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
                        or descriptor in self.watches and mask & (SELF_EVENTS | IN_IGNORED)
                        or name in children
                        or tree and (mask & IN_ISDIR or name.endswith(b'.desktop'))):
                    self.next_scan = min(self.next_scan, now + COALESCE_SECONDS)
        return now >= self.next_scan

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
        self.watches.clear()
