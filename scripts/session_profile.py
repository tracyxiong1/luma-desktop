"""Lease an explicitly selected private desktop profile for one session."""
import fcntl
import os
from pathlib import Path
import stat


PROFILE_LOCK = '.luma-session-profile'
PROFILE_VERSION = b'luma-session-profile-v1\n'
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
PROFILE_DIRS = {'XDG_CONFIG_HOME': 'config', 'XDG_DATA_HOME': 'data', 'XDG_STATE_HOME': 'state'}


def check_directory(fd):
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError('Profile directories must be owned by this user with mode 0700')


class SessionProfile:
    def __init__(self, path, *, existing=False):
        path = path.expanduser().absolute()
        if not existing:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = os.open(path, DIRECTORY_FLAGS)
        lease = None
        try:
            check_directory(directory)
            entries = os.listdir(directory)
            if (existing or entries) and PROFILE_LOCK not in entries:
                raise RuntimeError('Use an empty directory or an existing Luma session profile')
            lease = os.open(PROFILE_LOCK, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
                            | (0 if existing else os.O_CREAT),
                            0o600, dir_fd=directory)
            info = os.fstat(lease)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
                raise RuntimeError('Invalid session profile lock')
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Session profile is already in use') from None
            version = os.read(lease, len(PROFILE_VERSION) + 1)
            self.created = not existing and not version and set(os.listdir(directory)) == {PROFILE_LOCK}
            if self.created:
                if os.write(lease, PROFILE_VERSION) != len(PROFILE_VERSION):
                    raise RuntimeError('Could not initialize the session profile version')
                os.fsync(lease)
                os.fsync(directory)
            elif version != PROFILE_VERSION:
                raise RuntimeError('Unsupported session profile version')
            for name in PROFILE_DIRS.values():
                if not existing:
                    try:
                        os.mkdir(name, 0o700, dir_fd=directory)
                    except FileExistsError:
                        pass
                child = os.open(name, DIRECTORY_FLAGS, dir_fd=directory)
                try:
                    check_directory(child)
                finally:
                    os.close(child)
            self.path = Path(f'/proc/self/fd/{directory}').resolve(strict=True)
            self.fd = lease
            self.directory = directory
            lease = None
            directory = None
        finally:
            if lease is not None:
                os.close(lease)
            if directory is not None:
                os.close(directory)

    def environment(self):
        return {variable: str(self.path / name) for variable, name in PROFILE_DIRS.items()}

    def close(self):
        # The original display server may still hold the same open description.
        os.close(self.fd)
        os.close(self.directory)
