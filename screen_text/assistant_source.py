"""Read a user-selected local text file for the Context Assistant."""
import ctypes
import os
import resource
import stat
import sys


MAX_SOURCE_BYTES = 65536


def decode_text(data):
    if len(data) > MAX_SOURCE_BYTES:
        raise ValueError('Text sources are limited to 64 KiB.')
    text = data.decode('utf-8-sig')
    if not text.strip() or any(ord(c) < 32 and c not in '\t\r\n' for c in text):
        raise ValueError('Choose a non-empty UTF-8 text source.')
    return text


def main():
    parent, path = sys.argv[1:]
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != int(parent):
        return 1
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_AS, (128 << 20, 128 << 20))
    resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, 'rb') as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return 2
            data = source.read(MAX_SOURCE_BYTES + 1)
        decode_text(data)
    except (OSError, ValueError):
        return 2
    sys.stdout.buffer.write(data)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
