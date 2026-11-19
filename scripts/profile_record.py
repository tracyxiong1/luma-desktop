"""Bounded private JSON records inside a leased session profile."""
import json
import os
from pathlib import Path
import stat
import tempfile


def read_private_json(path, limit):
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError('The session profile record is not private')
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError('The session profile record is too large')
    return json.loads(data)


def write_private_json(path, value):
    stream = tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.' + path.name + '.', delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(value, stream, ensure_ascii=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)
