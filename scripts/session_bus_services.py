"""Refresh this profile's activation directory if its private bus has no inotify."""
from contextlib import ExitStack
from itertools import islice
import os
import signal

from session_profile import DIRECTORY_FLAGS


def service_stamp(profile_fd):
    """Never follow profile symlinks or read service contents."""
    try:
        with ExitStack() as stack:
            directory = profile_fd
            for name in ('data', 'dbus-1', 'services'):
                directory = os.open(name, DIRECTORY_FLAGS, dir_fd=directory)
                stack.callback(os.close, directory)
            info = os.fstat(directory)
            # Several atomic publications can share one filesystem clock tick.
            # Bound the extra work for large directories on the watchdog thread.
            with os.scandir(directory) as entries:
                names = sorted((e.name, e.inode()) for e in islice(entries, 64) if e.name.endswith('.service'))
            return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, names
    except FileNotFoundError:
        return None


def has_inotify(pid):
    with os.scandir(f'/proc/{pid}/fd') as descriptors:
        for fd in descriptors:
            try:
                if os.readlink(fd.path) == 'anon_inode:inotify':
                    return True
            except FileNotFoundError:
                continue
    return False


class ServiceFallback:
    """Detect new, replaced or removed entries, including changes during startup."""

    def __init__(self, profile_fd):
        self.profile_fd = profile_fd
        self.next_ns = 0
        self.check_watches = True
        try:
            self.stamp = service_stamp(profile_fd)
        except OSError:
            self.stamp = None

    def tick(self, bus, now_ns):
        if now_ns < self.next_ns:
            return True
        self.next_ns = now_ns + 1_000_000_000
        try:
            if self.check_watches:
                if has_inotify(bus.pid):
                    return False
                self.check_watches = False
            current = service_stamp(self.profile_fd)
            if current != self.stamp and bus.poll() is None:
                # An early sample can precede the daemon's initial watch setup.
                if has_inotify(bus.pid):
                    return False
                # OwnedApplicationProcess reserves this direct child until teardown.
                # Address only that daemon, never its activated service group.
                handle = os.pidfd_open(bus.pid)
                try:
                    signal.pidfd_send_signal(handle, signal.SIGHUP)
                finally:
                    os.close(handle)
                self.stamp = current
                # Reload retries inotify setup when the user's quota becomes free.
                self.check_watches = True
        except OSError:
            # Retry transient failures. Bus exit remains the supervisor's decision.
            pass
        return True
