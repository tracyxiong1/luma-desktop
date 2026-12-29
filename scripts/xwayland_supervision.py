"""Follow the compositor's private XWayland children across server restarts."""
import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys


def path_identity(info):
    return info.st_dev, info.st_ino, info.st_uid


def remove_owned_display_paths(display, compositor_pid):
    # Smithay writes the compositor's PID in the X lock. The launcher still
    # holds the display lease, even if Core died before publishing readiness.
    lock = Path(f'/tmp/.X{display}-lock')
    unix_socket = Path(f'/tmp/.X11-unix/X{display}')
    try:
        with os.fdopen(os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as owner:
            stamp = os.fstat(owner.fileno())
            if not stat.S_ISREG(stamp.st_mode) or stamp.st_uid != os.getuid():
                return
            if owner.read(32).strip() != str(compositor_pid).encode():
                return
            try:
                socket_stamp = unix_socket.lstat()
                if (stat.S_ISSOCK(socket_stamp.st_mode) and socket_stamp.st_uid == stamp.st_uid
                        and path_identity(lock.lstat()) == path_identity(stamp)
                        and path_identity(unix_socket.lstat()) == path_identity(socket_stamp)):
                    unix_socket.unlink()
            except FileNotFoundError:
                pass
            if path_identity(lock.lstat()) == path_identity(stamp):
                lock.unlink()
    except FileNotFoundError:
        pass
    except OSError as error:
        print(f'Cannot clean owned XWayland paths: {error}', file=sys.stderr)


class XwaylandSupervisor:
    def __init__(self, runtime, display, binary, authority):
        self.receipt = runtime/'xwayland-state.json'
        self.display = display
        self.binary = binary.resolve()
        self.authority = authority
        self.probe = None
        self.snapshot = {}
        self.stamp = None
        self.pid = None
        self.pidfd = None

    def prime_visuals(self):
        # GTK3 caches the GLX visual selection on each new X screen. Perform
        # discovery in a short-lived GDK client so the first ordinary GTK app
        # doesn't retain a full GL driver just to choose its window visual.
        # Use the server's driver here only. Actual GL clients choose their own.
        drivers = self.binary.parent.parent / 'mesa/lib/dri'
        if not (drivers/'swrast_dri.so').is_file():
            return
        env = dict(DISPLAY=f':{self.display}', XAUTHORITY=self.authority,
                   HOME=str(self.receipt.parent), GDK_BACKEND='x11',
                   LIBGL_ALWAYS_SOFTWARE='1', LIBGL_DRIVERS_PATH=str(drivers))
        try:
            self.probe = subprocess.Popen(
                ['/usr/bin/python3', '-IS', __file__], env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass  # Optional optimization. GDK can still populate the cache itself.

    def stop_probe(self):
        if self.probe is not None:
            self.probe.kill()
            self.probe.wait()
            self.probe = None

    def read_state(self):
        try:
            info = self.receipt.stat()
            stamp = info.st_ino, info.st_mtime_ns
            if stamp != self.stamp:
                self.snapshot = json.loads(self.receipt.read_text())
                self.stamp = stamp
        except FileNotFoundError:
            pass

    def track_child(self, pid, compositor_pid):
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            return
        try:
            proc = Path('/proc')/str(pid)
            process_stat = (proc/'stat').read_text().rsplit(') ', 1)[1].split()
            if (int(process_stat[1]) == compositor_pid and (proc/'exe').readlink() == self.binary
                    and not select.select([fd], [], [], 0)[0]):
                if self.pidfd is not None:
                    os.close(self.pidfd)
                self.pidfd, self.pid = fd, pid
                fd = None
                self.stop_probe()
                self.prime_visuals()
        except FileNotFoundError:
            pass
        finally:
            if fd is not None:
                os.close(fd)

    def observe(self, compositor_pid):
        if self.probe is not None and self.probe.poll() is not None:
            self.probe = None
        self.read_state()
        phase = self.snapshot.get('phase', 'starting')
        current = self.snapshot.get('pid')
        if self.pidfd is not None and select.select([self.pidfd], [], [], 0)[0]:
            os.close(self.pidfd)
            self.pidfd = self.pid = None
        if phase == 'running' and isinstance(current, int) and current > 1 and current != self.pid:
            self.track_child(current, compositor_pid)
        ready = phase == 'running' and current is not None and current == self.pid
        return dict(xwayland_status=phase if phase != 'running' or ready else 'restarting',
                    xwayland_pid=self.pid if ready else None,
                    xwayland_generation=self.snapshot.get('generation'))

    def close(self, compositor_pid):
        self.stop_probe()
        if self.pidfd is not None:
            try:
                # The parent-death signal also covers children that died before
                # they could report their PID as ready.
                if not select.select([self.pidfd], [], [], 1)[0]:
                    signal.pidfd_send_signal(self.pidfd, signal.SIGKILL)
                    select.select([self.pidfd], [], [], 2)
            except ProcessLookupError:
                pass
            finally:
                os.close(self.pidfd)
                self.pidfd = self.pid = None
        remove_owned_display_paths(self.display, compositor_pid)


if __name__ == '__main__':
    # No toolkit or GL initialization in the long-lived supervisor.
    import ctypes
    signal.alarm(3)
    gdk = ctypes.CDLL('libgdk-3.so.0')
    if gdk.gdk_init_check(None, None):
        gdk.gdk_flush()
