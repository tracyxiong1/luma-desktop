"""Release input only on the launcher-provided private X display."""
import ctypes
import os
from pathlib import Path
import subprocess
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from control_client import ControlClient

_lock = threading.Lock()


def configure_cancel_key():
    """Reserve one physical key only on the launcher's private remote display."""
    subprocess.run(['xmodmap', '-e', 'keycode 202 = F24'], check=True,
                   capture_output=True)
    x11 = ctypes.CDLL('libX11.so.6')
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XKeysymToKeycode.restype = ctypes.c_ubyte
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    display = x11.XOpenDisplay(os.environ['DISPLAY'].encode())
    if not display:
        raise RuntimeError('Cannot verify private remote cancellation key')
    try:
        if x11.XKeysymToKeycode(display, 0xffd5) != 202:
            raise RuntimeError('Private remote F24 mapping does not resolve to keycode 202')
    finally:
        x11.XCloseDisplay(display)


def release_input():
    with _lock:
        # This acknowledgement orders our own cancellation before XTest
        # releases. It does NOT drain another connection's RFB/X11 queues.
        # If cancellation cannot be confirmed, never synthesize a modifier
        # release that could accidentally confirm an active switcher.
        try:
            with ControlClient(os.environ['XDG_RUNTIME_DIR']) as control:
                if control.request('cancel_switcher_input')['status'] != 'accepted':
                    return False
        except (OSError, RuntimeError, ValueError, KeyError):
            return False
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
    if sys.argv[1:] == ['--configure-cancel-key']:
        configure_cancel_key()
        raise SystemExit(0)
    if sys.argv[1:]:
        raise SystemExit('Usage: input_state.py [--configure-cancel-key]')
    raise SystemExit(0 if release_input() else 1)
