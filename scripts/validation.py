from contextlib import contextmanager, ExitStack
import os
import time


def _identity(value):
    return [value.st_dev, value.st_ino, value.st_uid]


def path_identity(path):
    try:
        return _identity(path.lstat())
    except FileNotFoundError:
        return None


@contextmanager
def pin_paths(paths):
    """Keep old inodes allocated without keeping the socket or lock active."""
    with ExitStack() as pins:
        records = {}
        for path in paths:
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
            pins.callback(os.close, fd)
            records[path] = _identity(os.fstat(fd))
        yield records


def wait(check, description, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.05)
    raise AssertionError(f"Timed out: {description}")
