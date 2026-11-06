"""Small real Xlib window fixture for controlled server-lifecycle checks."""
import ctypes as C
import os


class Event(C.Union):
    _fields_ = [('type', C.c_int), ('padding', C.c_long * 24)]


class X11Windows:
    def __init__(self, display, authority):
        self.x = C.CDLL('libX11.so.6')
        signatures = {
            'XOpenDisplay': ([C.c_char_p], C.c_void_p),
            'XDefaultRootWindow': ([C.c_void_p], C.c_ulong),
            'XCreateSimpleWindow': ([C.c_void_p, C.c_ulong, C.c_int, C.c_int, C.c_uint, C.c_uint,
                                     C.c_uint, C.c_ulong, C.c_ulong], C.c_ulong),
            'XStoreName': ([C.c_void_p, C.c_ulong, C.c_char_p], C.c_int),
            'XSelectInput': ([C.c_void_p, C.c_ulong, C.c_long], C.c_int),
            'XMapWindow': ([C.c_void_p, C.c_ulong], C.c_int),
            'XDestroyWindow': ([C.c_void_p, C.c_ulong], C.c_int),
            'XSync': ([C.c_void_p, C.c_int], C.c_int),
            'XPending': ([C.c_void_p], C.c_int),
            'XNextEvent': ([C.c_void_p, C.POINTER(Event)], C.c_int),
            'XCloseDisplay': ([C.c_void_p], C.c_int),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.x, name); function.argtypes = args; function.restype = result
        previous = os.environ.get('XAUTHORITY')
        os.environ['XAUTHORITY'] = authority
        try: self.display = self.x.XOpenDisplay(display.encode())
        finally:
            if previous is None: os.environ.pop('XAUTHORITY', None)
            else: os.environ['XAUTHORITY'] = previous
        if not self.display: raise RuntimeError('Cannot connect to the private XWayland display')
        self.root = self.x.XDefaultRootWindow(self.display)

    def create(self, title):
        window = self.x.XCreateSimpleWindow(self.display, self.root, 0, 0, 300, 200, 0, 0, 0x226699)
        self.x.XStoreName(self.display, window, title.encode())
        self.x.XSelectInput(self.display, window, 1)  # KeyPressMask
        self.x.XSync(self.display, 0)
        return window

    def map(self, window):
        self.x.XMapWindow(self.display, window); self.x.XSync(self.display, 0)

    def destroy(self, window):
        self.x.XDestroyWindow(self.display, window); self.x.XSync(self.display, 0)

    def keys(self):
        count = 0
        while self.x.XPending(self.display):
            event = Event(); self.x.XNextEvent(self.display, C.byref(event))
            count += event.type == 2
        return count

    def close(self):
        if self.display:
            self.x.XCloseDisplay(self.display); self.display = None
