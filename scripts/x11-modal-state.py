#!/usr/bin/env python3
"""Send one real EWMH client message using the caller's private X authority."""
import argparse
import ctypes as C


class Data(C.Union):
    _fields_ = [('b', C.c_char * 20), ('s', C.c_short * 10), ('l', C.c_long * 5)]


class ClientMessage(C.Structure):
    _fields_ = [('type', C.c_int), ('serial', C.c_ulong), ('send_event', C.c_int),
                ('display', C.c_void_p), ('window', C.c_ulong), ('message_type', C.c_ulong),
                ('format', C.c_int), ('data', Data)]


class Event(C.Union):
    _fields_ = [('client', ClientMessage), ('padding', C.c_long * 24)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('window', type=lambda value: int(value, 0))
    parser.add_argument('action', choices=['remove', 'add', 'toggle', 'invalid'])
    parser.add_argument('--slot', type=int, choices=[1, 2], default=1)
    parser.add_argument('--state', choices=['modal', 'fullscreen', 'horizontal', 'vertical'], default='modal')
    parser.add_argument('--second', choices=['modal', 'fullscreen', 'horizontal', 'vertical'])
    args = parser.parse_args()
    x11 = C.CDLL('libX11.so.6')
    x11.XOpenDisplay.argtypes = [C.c_char_p]; x11.XOpenDisplay.restype = C.c_void_p
    x11.XDefaultRootWindow.argtypes = [C.c_void_p]; x11.XDefaultRootWindow.restype = C.c_ulong
    x11.XInternAtom.argtypes = [C.c_void_p, C.c_char_p, C.c_int]; x11.XInternAtom.restype = C.c_ulong
    x11.XSendEvent.argtypes = [C.c_void_p, C.c_ulong, C.c_int, C.c_long, C.POINTER(Event)]
    x11.XSendEvent.restype = C.c_int
    x11.XSync.argtypes = [C.c_void_p, C.c_int]; x11.XSync.restype = C.c_int
    x11.XCloseDisplay.argtypes = [C.c_void_p]; x11.XCloseDisplay.restype = C.c_int
    display = x11.XOpenDisplay(None)
    if not display:
        raise SystemExit('Could not open the explicitly configured X display')
    try:
        event = Event(); event.client.type = 33
        event.client.display = display; event.client.window = args.window
        event.client.message_type = x11.XInternAtom(display, b'_NET_WM_STATE', 0)
        event.client.format = 32
        event.client.data.l[0] = {'remove': 0, 'add': 1, 'toggle': 2, 'invalid': 99}[args.action]
        atoms = {'modal': 'MODAL', 'fullscreen': 'FULLSCREEN', 'horizontal': 'MAXIMIZED_HORZ', 'vertical': 'MAXIMIZED_VERT'}
        def atom(name):
            return x11.XInternAtom(display, ('_NET_WM_STATE_' + atoms[name]).encode(), 0)
        event.client.data.l[args.slot] = atom(args.state)
        if args.second:
            event.client.data.l[3 - args.slot] = atom(args.second)
        event.client.data.l[3] = 1
        if not x11.XSendEvent(display, x11.XDefaultRootWindow(display), 0,
                             (1 << 19) | (1 << 20), C.byref(event)):
            raise SystemExit('XSendEvent failed')
        x11.XSync(display, 0)
    finally:
        x11.XCloseDisplay(display)


if __name__ == '__main__':
    main()
