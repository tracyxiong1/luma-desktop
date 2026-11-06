"""Prepare the fixed keyboard mapping on the launcher's private X display."""
import ctypes
import os
import subprocess
import sys


def configure_remote_keys():
    """Run once before the core/exporter; never inject input or remap on reconnect."""
    subprocess.run(['setxkbmap', '-layout', 'us', '-variant', 'altgr-intl'],
                   check=True, capture_output=True)
    subprocess.run(['xmodmap', '-e', 'keycode 201 = F23', '-e', 'keycode 202 = F24',
                    '-e', 'keycode 203 = Mode_switch', '-e', 'add mod5 = Mode_switch'],
                   check=True, capture_output=True)
    x11 = ctypes.CDLL('libX11.so.6')
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XKeysymToKeycode.restype = ctypes.c_ubyte
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    display = x11.XOpenDisplay(os.environ['DISPLAY'].encode())
    if not display:
        raise RuntimeError('Cannot verify private remote input mapping')
    try:
        for name, symbol, code in (('F23', 0xffd4, 201), ('F24', 0xffd5, 202),
                                   ('Mode_switch', 0xff7e, 203)):
            if x11.XKeysymToKeycode(display, symbol) != code:
                raise RuntimeError(f'Private remote {name} mapping does not resolve to keycode {code}')
    finally:
        x11.XCloseDisplay(display)


if __name__ == '__main__':
    if sys.argv[1:] != ['--configure-remote-keys']:
        raise SystemExit('Usage: input_state.py --configure-remote-keys')
    configure_remote_keys()
