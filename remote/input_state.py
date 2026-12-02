"""Prepare the fixed keyboard mapping on the launcher's private X display."""
from contextlib import contextmanager
import ctypes
import os
import subprocess
import sys


@contextmanager
def open_display():
    x11 = ctypes.CDLL('libX11.so.6')
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    display = x11.XOpenDisplay(os.environ['DISPLAY'].encode())
    if not display:
        raise RuntimeError('Cannot open the owned X display')
    try:
        yield x11, display
    finally:
        x11.XCloseDisplay(display)


def configure_layout(layout, variant):
    subprocess.run(['setxkbmap', '-rules', 'evdev', '-model', 'pc105', '-layout', layout,
                    '-variant', variant, '-option', ''], check=True)


def configure_remote_keys(*layout):
    """Run once before the core/exporter; never inject input or remap on reconnect."""
    print('Applying XKB layout', flush=True)
    if layout:
        configure_layout(*layout)
    else:
        subprocess.run(['setxkbmap', '-layout', 'us', '-variant', 'altgr-intl'], check=True)
    print('Applying remote key mapping', flush=True)
    subprocess.run(['xmodmap', '-e', 'keycode 200 = F22', '-e', 'keycode 201 = F23', '-e', 'keycode 202 = F24',
                    '-e', 'keycode 203 = Mode_switch', '-e', 'add mod5 = Mode_switch'], check=True)
    print('Checking remote key mapping', flush=True)
    with open_display() as (x11, display):
        x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XKeysymToKeycode.restype = ctypes.c_ubyte
        for name, symbol, code in (('F22', 0xffd3, 200), ('F23', 0xffd4, 201), ('F24', 0xffd5, 202),
                                   ('Mode_switch', 0xff7e, 203)):
            if x11.XKeysymToKeycode(display, symbol) != code:
                raise RuntimeError(f'Private remote {name} mapping does not resolve to keycode {code}')
    print('Remote key mapping verified', flush=True)


if __name__ == '__main__':
    args = sys.argv[1:]
    if args == ['--probe-x11']:
        with open_display():
            print('Authenticated X11 connection opened', flush=True)
    elif args[:1] == ['--configure-remote-keys'] and len(args) in (1, 3):
        configure_remote_keys(*args[1:])
    elif args[:1] == ['--configure-x11-layout'] and len(args) == 3:
        configure_layout(*args[1:])
    else:
        raise SystemExit('Usage: input_state.py --probe-x11 | --configure-x11-layout LAYOUT VARIANT '
                         '| --configure-remote-keys [LAYOUT VARIANT]')
