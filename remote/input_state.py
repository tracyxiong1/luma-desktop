"""Release input only on the launcher-provided private X display."""
import ctypes
import os
import threading

_lock = threading.Lock()


def release_input():
    with _lock:
        x11 = ctypes.CDLL('libX11.so.6')
        xtest = ctypes.CDLL('libXtst.so.6')
        pointer = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = pointer
        x11.XQueryKeymap.argtypes = [pointer, ctypes.c_void_p]
        x11.XSync.argtypes = [pointer, ctypes.c_int]
        x11.XCloseDisplay.argtypes = [pointer]
        xtest.XTestFakeKeyEvent.argtypes = [pointer, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        xtest.XTestFakeButtonEvent.argtypes = [pointer, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        display = x11.XOpenDisplay(os.environ['DISPLAY'].encode())
        if not display:
            return False
        try:
            keys = (ctypes.c_ubyte * 32)()
            x11.XQueryKeymap(display, keys)
            for key in range(8, 256):
                if keys[key // 8] & (1 << (key % 8)):
                    xtest.XTestFakeKeyEvent(display, key, 0, 0)
            for button in range(1, 4):
                xtest.XTestFakeButtonEvent(display, button, 0, 0)
            x11.XSync(display, 0)
            return True
        finally:
            x11.XCloseDisplay(display)


if __name__ == '__main__':
    raise SystemExit(0 if release_input() else 1)
