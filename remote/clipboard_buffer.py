"""Sealed, size-checked memory files shared with the compositor."""
from contextlib import contextmanager
import fcntl
import os

SEALS = fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SEAL


@contextmanager
def clipboard_buffer():
    fd = os.memfd_create('luma-clipboard', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        yield fd
    finally:
        os.close(fd)


def store_payload(fd, data):
    if os.pwrite(fd, data, 0) != len(data):
        raise OSError('Incomplete clipboard write')
    fcntl.fcntl(fd, fcntl.F_ADD_SEALS, SEALS)


def load_payload(fd, size, minimum, maximum):
    if (type(size) is not int or not minimum <= size <= maximum or os.fstat(fd).st_size != size or
            fcntl.fcntl(fd, fcntl.F_GET_SEALS) & SEALS != SEALS):
        raise OSError('Invalid clipboard buffer')
    data = os.pread(fd, size, 0)
    if len(data) != size:
        raise OSError('Incomplete clipboard read')
    return data
