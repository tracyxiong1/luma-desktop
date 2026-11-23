#!/usr/bin/python3
"""Restore and verify the private Fcitx XIM registration after XWayland replacement."""
import ctypes as C
import os
import subprocess
import time


def main():
    x11 = C.CDLL('libX11.so.6')
    signatures = {
        'XOpenDisplay': ([C.c_char_p], C.c_void_p),
        'XInternAtom': ([C.c_void_p, C.c_char_p, C.c_int], C.c_ulong),
        'XGetSelectionOwner': ([C.c_void_p, C.c_ulong], C.c_ulong),
        'XCloseDisplay': ([C.c_void_p], C.c_int),
    }
    for name, (arguments, result) in signatures.items():
        method = getattr(x11, name)
        method.argtypes, method.restype = arguments, result

    def registered():
        display = x11.XOpenDisplay(None)
        if not display:
            return False
        try:
            atom = x11.XInternAtom(display, b'@server=fcitx', True)
            return bool(atom and x11.XGetSelectionOwner(display, atom))
        finally:
            x11.XCloseDisplay(display)

    command = ['dbus-send', '--session', '--print-reply', '--reply-timeout=500',
               '--dest=org.fcitx.Fcitx5', '/controller',
               'org.fcitx.Fcitx.Controller1.OpenX11Connection', 'string:'+os.environ['DISPLAY']]
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if registered():
            print('XIM is registered on '+os.environ['DISPLAY'], flush=True)
            return 0
        try:
            subprocess.run(command, stdout=subprocess.DEVNULL, timeout=1)
        except subprocess.TimeoutExpired:
            pass
        time.sleep(.15)
    if registered():
        return 0
    print('Timed out waiting for the Fcitx XIM selection on '+os.environ['DISPLAY'], flush=True)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
