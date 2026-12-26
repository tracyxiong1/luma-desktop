"""Small real Xlib window fixture for controlled server-lifecycle checks."""
import ctypes as C
import json
import os
from pathlib import Path


class KeyEvent(C.Structure):
    _fields_ = [('type', C.c_int), ('serial', C.c_ulong), ('send_event', C.c_int),
                ('display', C.c_void_p), ('window', C.c_ulong), ('root', C.c_ulong),
                ('subwindow', C.c_ulong), ('time', C.c_ulong), ('x', C.c_int), ('y', C.c_int),
                ('x_root', C.c_int), ('y_root', C.c_int), ('state', C.c_uint),
                ('keycode', C.c_uint), ('same_screen', C.c_int)]


class ClientMessage(C.Structure):
    _fields_ = [('type', C.c_int), ('serial', C.c_ulong), ('send_event', C.c_int),
                ('display', C.c_void_p), ('window', C.c_ulong), ('message_type', C.c_ulong),
                ('format', C.c_int), ('data', C.c_long * 5)]


class Event(C.Union):
    _fields_ = [('type', C.c_int), ('key', KeyEvent), ('client', ClientMessage),
                ('padding', C.c_long * 24)]


class SizeHints(C.Structure):
    _fields_ = [('flags', C.c_long), ('geometry', C.c_int * 4),
                ('minimum', C.c_int * 2), ('maximum', C.c_int * 2),
                ('increments', C.c_int * 2), ('aspect', C.c_int * 4),
                ('base', C.c_int * 2), ('gravity', C.c_int)]


class X11Windows:
    def __init__(self, display, authority, *, only_existing_atoms=False):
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
            'XInternAtom': ([C.c_void_p, C.c_char_p, C.c_int], C.c_ulong),
            'XSetWMProtocols': ([C.c_void_p, C.c_ulong, C.POINTER(C.c_ulong), C.c_int], C.c_int),
            'XDeleteProperty': ([C.c_void_p, C.c_ulong, C.c_ulong], C.c_int),
            'XSetWMNormalHints': ([C.c_void_p, C.c_ulong, C.POINTER(SizeHints)], None),
            'XKeysymToKeycode': ([C.c_void_p, C.c_ulong], C.c_uint8),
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
        self.protocols = self.x.XInternAtom(self.display, b'WM_PROTOCOLS', only_existing_atoms)
        self.delete_window = self.x.XInternAtom(self.display, b'WM_DELETE_WINDOW', only_existing_atoms)

    def create(self, title, *, size=(300, 200)):
        window = self.x.XCreateSimpleWindow(self.display, self.root, 0, 0, *size, 0, 0, 0x226699)
        self.x.XStoreName(self.display, window, title.encode())
        self.x.XSelectInput(self.display, window, 1)  # KeyPressMask
        self.x.XSync(self.display, 0)
        return window

    def map(self, window):
        self.x.XMapWindow(self.display, window); self.x.XSync(self.display, 0)

    def destroy(self, window):
        self.x.XDestroyWindow(self.display, window); self.x.XSync(self.display, 0)

    def input_shape_rectangle_count(self, window):
        shape_input = 2
        shape = C.CDLL('libXext.so.6')
        shape.XShapeGetRectangles.argtypes = [C.c_void_p, C.c_ulong, C.c_int,
                                             C.POINTER(C.c_int), C.POINTER(C.c_int)]
        shape.XShapeGetRectangles.restype = C.c_void_p
        self.x.XFree.argtypes = [C.c_void_p]
        count, ordering = C.c_int(-1), C.c_int()
        rectangles = shape.XShapeGetRectangles(self.display, window, shape_input, C.byref(count), C.byref(ordering))
        if rectangles:
            self.x.XFree(rectangles)
        if count.value < 0:
            raise RuntimeError(f'Could not read the X11 input shape for window {window:#x}')
        return count.value

    def set_close_protocol(self, window, enabled):
        if enabled:
            atom = C.c_ulong(self.delete_window)
            assert self.x.XSetWMProtocols(self.display, window, C.byref(atom), 1)
        else:
            self.x.XDeleteProperty(self.display, window, self.protocols)
        self.x.XSync(self.display, 0)

    def set_size_hints(self, window, **limits):
        hints = SizeHints()
        flags = dict(minimum=4, maximum=5, increments=6, aspect=7, base=8)
        for name, values in limits.items():
            hints.flags |= 1 << flags[name]
            getattr(hints, name)[:] = values
        self.x.XSetWMNormalHints(self.display, window, C.byref(hints))
        self.x.XSync(self.display, 0)

    def events(self):
        while self.x.XPending(self.display):
            event = Event()
            self.x.XNextEvent(self.display, C.byref(event))
            yield event

    def close_requests(self, window):
        return sum(event.type == 33 and event.client.window == window
                   and event.client.message_type == self.protocols and event.client.format == 32
                   and event.client.data[0] == self.delete_window for event in self.events())

    def keys(self, window, character):
        keycode = self.x.XKeysymToKeycode(self.display, ord(character))
        assert keycode, f'Cannot locate X11 key for {character!r}'
        return sum(event.type == 2 and not event.key.send_event
                   and event.key.window == window and event.key.keycode == keycode
                   for event in self.events())

    def close(self):
        if self.display:
            self.x.XCloseDisplay(self.display); self.display = None


def window_control(directory):
    """Return the test-only callback that runs Xlib in the managed GTK process."""
    directory = Path(directory)
    request = directory / 'request.json'
    response = directory / 'response.json'
    raw = None
    windows = set()

    def poll():
        nonlocal raw
        try:
            command = json.loads(request.read_text())
        except FileNotFoundError:
            return True
        request.unlink()
        reply = {'id': command['id']}
        try:
            if raw is None:
                raw = X11Windows(os.environ['DISPLAY'], os.environ['XAUTHORITY'])
            operation = command['operation']
            if operation == 'create':
                window = raw.create(command['title'])
                windows.add(window)
                reply['value'] = window
            else:
                window = command['window']
                assert window in windows, 'Window does not belong to the fixture'
                if operation == 'map':
                    raw.map(window)
                elif operation == 'destroy':
                    raw.destroy(window)
                    windows.remove(window)
                elif operation == 'keys':
                    reply['value'] = raw.keys(window, command['character'])
                else:
                    raise ValueError(f'Unexpected window operation {operation!r}')
        except (AssertionError, OSError, RuntimeError, ValueError) as error:
            reply['error'] = str(error)
        temporary = response.with_suffix('.tmp')
        temporary.write_text(json.dumps(reply))
        temporary.replace(response)
        return True

    return poll
