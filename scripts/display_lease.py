"""Reserve an isolated X display before spawning its server.

Locks are per user and shared across Luma checkouts. Empty lock files persist:
unlinking one could let a new opener lock a different inode for the same number.
The descriptor may be inherited by the owned server so a launcher crash cannot
release the reservation while the server is starting or still alive.
"""
import fcntl
import os
from pathlib import Path
import stat
import time


class DisplayLease:
    def __init__(self, start, stop):
        if not 100 <= start < stop <= 400:
            raise ValueError('Luma display pools must stay in 100..399')
        self.fd = None
        self.number = None
        directory = Path('/tmp') / f'luma-display-leases-{os.getuid()}'
        directory.mkdir(mode=0o700, exist_ok=True)
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            info = os.fstat(directory_fd)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise RuntimeError('Display lease directory must be private and owned by the current user')
            for number in range(start, stop):
                fd = os.open(f'{number}.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=directory_fd)
                try:
                    info = os.fstat(fd)
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
                        raise RuntimeError('Display lease file must be a private regular file')
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    if (os.path.lexists(f'/tmp/.X11-unix/X{number}')
                            or os.path.lexists(f'/tmp/.X{number}-lock')):
                        continue
                    self.fd, self.number = fd, number
                    fd = None
                    return
                finally:
                    if fd is not None:
                        os.close(fd)
            raise RuntimeError(f'No free isolated X display in {start}..{stop - 1}')
        finally:
            os.close(directory_fd)

    def close(self):
        if self.fd is not None:
            # Do not LOCK_UN: an inherited server descriptor owns the same lock.
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def wait_xserver(process, number, timeout=20):
    """Require the lock PID and socket of this child, not another server's socket."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f'Owned X server :{number} exited with status {process.returncode}')
        try:
            owner = int(Path(f'/tmp/.X{number}-lock').read_text().strip())
            if owner == process.pid and Path(f'/tmp/.X11-unix/X{number}').exists():
                return
        except (FileNotFoundError, ValueError):
            pass
        time.sleep(.02)
    raise TimeoutError(f'Owned X server :{number} did not become ready')
