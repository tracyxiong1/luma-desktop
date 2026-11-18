import time


def path_identity(path):
    try:
        value = path.lstat()
    except FileNotFoundError:
        return None
    # A new listener on a released display can reuse the old socket inode.
    return [value.st_dev, value.st_ino, value.st_uid, value.st_ctime_ns]


def wait(check, description, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.05)
    raise AssertionError(f"Timed out: {description}")
