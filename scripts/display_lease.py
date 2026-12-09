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


def user_key():
    """Coordinate the same user across a root-mapped document namespace.

    This is a lock directory key, never an identity credential. Directory and
    file ownership are still checked against the actual namespace-local UID.
    """
    value=os.environ.get('LUMA_DISPLAY_LEASE_UID')
    if value is None:
        uid=os.getuid();value=str(uid)
        for line in Path('/proc/self/uid_map').read_text().splitlines():
            inside,outside,count=map(int,line.split())
            if inside<=uid<inside+count:value=str(outside+uid-inside);break
    if not value.isascii()or not value.isdigit()or len(value)>10 or int(value)>4294967294:
        raise ValueError('Invalid display lease coordination key')
    return str(int(value))


class DisplayLease:
    def __init__(self, start, stop):
        if not 100 <= start < stop <= 400:
            raise ValueError('Luma display pools must stay in 100..399')
        self.fd = None
        self.number = None
        directory = Path('/tmp') / ('luma-display-leases-'+user_key())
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


def wait_xserver(process, number, timeout=20, *, check_stop=None):
    """Require the lock PID and socket of this child, not another server's socket."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check_stop is not None:
            check_stop()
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


def snapshot_xserver_paths(process, number):
    """Capture only this live child's backend paths before startup can fail."""
    if not 100 <= number < 400 or process.poll() is not None:
        raise RuntimeError('Cannot record an unverified or exited backend')
    lock = Path(f'/tmp/.X{number}-lock')
    socket = Path(f'/tmp/.X11-unix/X{number}')
    if int(lock.read_text().strip()) != process.pid:
        raise RuntimeError('Backend lock does not identify this child')
    files = {}
    for path, kind in ((lock, stat.S_ISREG), (socket, stat.S_ISSOCK)):
        info = path.lstat()
        if info.st_uid != os.getuid() or not kind(info.st_mode):
            raise RuntimeError('Unexpected backend path ownership or type')
        files[str(path)] = [info.st_dev, info.st_ino, info.st_uid]
    if process.poll() is not None:
        raise RuntimeError('Backend exited during identity capture')
    return dict(display=number, server_pid=process.pid, files=files)


def cleanup_xserver_paths(process, snapshot):
    """Remove captured inodes only after the original server has been reaped."""
    number = snapshot['display']
    expected = {f'/tmp/.X{number}-lock', f'/tmp/.X11-unix/X{number}'}
    if (not 100 <= number < 400 or snapshot['server_pid'] != process.pid
            or set(snapshot['files']) != expected):
        raise RuntimeError('Unexpected backend cleanup identity')
    if process.poll() is None:
        raise RuntimeError('Cannot clean paths of a live backend')
    result = dict(server_pid=process.pid, server_exit=process.returncode,
                  removed=[], already_gone=[], preserved=[])
    for name, identity in snapshot['files'].items():
        path = Path(name)
        try:
            info = path.lstat()
            current = [info.st_dev, info.st_ino, info.st_uid]
            if current != identity or info.st_uid != os.getuid():
                result['preserved'].append(name)
                continue
            if name.endswith('-lock') and path.read_text().strip() != str(process.pid):
                result['preserved'].append(name)
                continue
            path.unlink()
            result['removed'].append(name)
        except FileNotFoundError:
            result['already_gone'].append(name)
    return result
