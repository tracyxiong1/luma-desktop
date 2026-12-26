"""File name display and Linux directory watches shared by Files and Shell workers."""
import ctypes
import os

_ESCAPES = {'\n': '\\n', '\r': '\\r', '\t': '\\t'}


def display(value):
    # Keep undecodable Linux names in internal paths, replace only for display.
    text = os.fsencode(str(value)).decode('utf-8', 'replace')
    return ''.join(_ESCAPES.get(c, f'\\x{ord(c):02x}') if ord(c) < 32 or ord(c) == 127 else c
                   for c in text)


def watch(path):
    # Watch setup can itself touch slow filesystems; keep it in this worker.
    libc = ctypes.CDLL(None, use_errno=True)
    libc.inotify_init1.argtypes = [ctypes.c_int]
    libc.inotify_init1.restype = ctypes.c_int
    libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    libc.inotify_add_watch.restype = ctypes.c_int
    fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
    if fd < 0:
        return None, ctypes.get_errno()
    if libc.inotify_add_watch(fd, os.fsencode(path), 0x00000fce) < 0:
        error = ctypes.get_errno()
        os.close(fd)
        return None, error
    return fd, None
