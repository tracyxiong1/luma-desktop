import time


def path_identity(path):
    try:
        value = path.lstat()
    except FileNotFoundError:
        return None
    return [value.st_dev, value.st_ino, value.st_uid]


def wait(check, description, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.05)
    raise AssertionError(f"Timed out: {description}")
