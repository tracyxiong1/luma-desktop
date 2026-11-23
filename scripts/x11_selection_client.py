"""Real Xlib selection peer for isolated clipboard protocol/fault checks."""
import ctypes as C

from x11_test_client import X11Windows


class Request(C.Structure):
    _fields_ = [('type', C.c_int), ('serial', C.c_ulong), ('send_event', C.c_int), ('display', C.c_void_p),
        ('owner', C.c_ulong), ('requestor', C.c_ulong), ('selection', C.c_ulong), ('target', C.c_ulong),
        ('property', C.c_ulong), ('time', C.c_ulong)]


class Notify(C.Structure):
    _fields_ = [('type', C.c_int), ('serial', C.c_ulong), ('send_event', C.c_int), ('display', C.c_void_p),
        ('requestor', C.c_ulong), ('selection', C.c_ulong), ('target', C.c_ulong), ('property', C.c_ulong),
        ('time', C.c_ulong)]


class Property(C.Structure):
    _fields_ = [('type', C.c_int), ('serial', C.c_ulong), ('send_event', C.c_int), ('display', C.c_void_p),
        ('window', C.c_ulong), ('atom', C.c_ulong), ('time', C.c_ulong), ('state', C.c_int)]


class Event(C.Union):
    _fields_ = [('type', C.c_int), ('request', Request), ('notify', Notify), ('property', Property),
        ('padding', C.c_long * 24)]


class Error(C.Structure):
    _fields_ = [('type', C.c_int), ('display', C.c_void_p), ('resourceid', C.c_ulong), ('serial', C.c_ulong),
        ('error_code', C.c_ubyte), ('request_code', C.c_ubyte), ('minor_code', C.c_ubyte)]


class X11Selection(X11Windows):
    def __init__(self, display, authority):
        super().__init__(display, authority)
        signatures = {
            'XInternAtom': ([C.c_void_p, C.c_char_p, C.c_int], C.c_ulong),
            'XGetSelectionOwner': ([C.c_void_p, C.c_ulong], C.c_ulong),
            'XSetSelectionOwner': ([C.c_void_p, C.c_ulong, C.c_ulong, C.c_ulong], C.c_int),
            'XConvertSelection': ([C.c_void_p, C.c_ulong, C.c_ulong, C.c_ulong, C.c_ulong, C.c_ulong], C.c_int),
            'XChangeProperty': ([C.c_void_p, C.c_ulong, C.c_ulong, C.c_ulong, C.c_int, C.c_int,
                C.POINTER(C.c_ubyte), C.c_int], C.c_int),
            'XDeleteProperty': ([C.c_void_p, C.c_ulong, C.c_ulong], C.c_int),
            'XSendEvent': ([C.c_void_p, C.c_ulong, C.c_int, C.c_long, C.POINTER(Event)], C.c_int),
            'XNextEvent': ([C.c_void_p, C.POINTER(Event)], C.c_int),
            'XGetWindowProperty': ([C.c_void_p, C.c_ulong, C.c_ulong, C.c_long, C.c_long, C.c_int, C.c_ulong,
                C.POINTER(C.c_ulong), C.POINTER(C.c_int), C.POINTER(C.c_ulong), C.POINTER(C.c_ulong),
                C.POINTER(C.POINTER(C.c_ubyte))], C.c_int),
            'XFree': ([C.c_void_p], C.c_int),
            'XSetErrorHandler': ([C.c_void_p], C.c_void_p),
        }
        for name, (args, result) in signatures.items():
            f = getattr(self.x, name); f.argtypes = args; f.restype = result
        self.events = []
        self.errors = []
        self._on_error = C.CFUNCTYPE(C.c_int, C.c_void_p, C.POINTER(Error))(self._error)
        self._previous_handler = self.x.XSetErrorHandler(self._on_error)
        self.atoms = {}
        for name in ['CLIPBOARD', 'TARGETS', 'UTF8_STRING', 'INCR', '_WL_SELECTION', '_LUMA_TEST_SELECTION']:
            self.atom(name)

    def _error(self, _display, error):
        v = error.contents
        self.errors.append(dict(code=v.error_code, resource=v.resourceid, request=v.request_code))
        return 0

    def atom(self, name):
        if name not in self.atoms:
            self.atoms[name] = self.x.XInternAtom(self.display, name.encode(), 0)
        return self.atoms[name]

    def sync(self):
        self.x.XSync(self.display, 0)

    def own(self, window, selection='CLIPBOARD'):
        self.x.XSetSelectionOwner(self.display, self.atom(selection), window, 0); self.sync()

    def owner(self, selection='CLIPBOARD'):
        return self.x.XGetSelectionOwner(self.display, self.atom(selection))

    def collect(self):
        while self.x.XPending(self.display):
            event = Event(); self.x.XNextEvent(self.display, C.byref(event)); self.events.append(event)

    def take(self, kind, predicate=lambda _: True):
        self.collect()
        field = {30: 'request', 31: 'notify', 28: 'property'}[kind]
        for i, event in enumerate(self.events):
            if event.type == kind and predicate(getattr(event, field)):
                value = getattr(event, field)
                copy = type(value).from_buffer_copy(value)
                self.events.pop(i)
                return copy
        return None

    def change(self, window, prop, type_, data, format_=8):
        value = (C.c_ulong * len(data))(*data) if format_ == 32 else (C.c_ubyte * len(data)).from_buffer_copy(data)
        self.x.XChangeProperty(self.display, window, prop, type_, format_, 0, C.cast(value, C.POINTER(C.c_ubyte)), len(data))
        self.sync()

    def notify(self, request, success=True):
        event = Event()
        event.notify = Notify(31, 0, 1, self.display, request.requestor, request.selection,
            request.target, request.property if success else 0, request.time)
        assert self.x.XSendEvent(self.display, request.requestor, 0, 0, C.byref(event))
        self.sync()

    def targets(self, request, mimes):
        self.change(request.requestor, request.property, 4, [self.atom(m) for m in mimes], 32)
        self.notify(request)

    def data(self, request, value):
        self.change(request.requestor, request.property, request.target, value); self.notify(request)

    def start_incr(self, request, size):
        self.x.XSelectInput(self.display, request.requestor, 1 << 22)
        self.change(request.requestor, request.property, self.atom('INCR'), [size], 32); self.notify(request)

    def deleted(self, request):
        return self.take(28, lambda e: e.window == request.requestor and e.atom == request.property and e.state == 1)

    def convert(self, window, target, selection='CLIPBOARD', *, property_name='_LUMA_TEST_SELECTION'):
        self.x.XSelectInput(self.display, window, 1 << 22)
        self.x.XConvertSelection(self.display, self.atom(selection), self.atom(target),
            self.atom(property_name), window, 0); self.sync()

    def delete(self, window, prop):
        self.x.XDeleteProperty(self.display, window, prop); self.sync()

    def property_value(self, window, prop):
        type_ = C.c_ulong(); format_ = C.c_int(); count = C.c_ulong(); after = C.c_ulong(); value = C.POINTER(C.c_ubyte)()
        assert self.x.XGetWindowProperty(self.display, window, prop, 0, 2 * 1024 * 1024, 0, 0,
            C.byref(type_), C.byref(format_), C.byref(count), C.byref(after), C.byref(value)) == 0
        try:
            assert not after.value
            data = list(C.cast(value, C.POINTER(C.c_ulong))[:count.value]) if format_.value == 32 else C.string_at(value, count.value * format_.value // 8)
            return type_.value, format_.value, data
        finally:
            if value: self.x.XFree(value)

    def close(self):
        super().close()
        if hasattr(self, '_previous_handler'):
            self.x.XSetErrorHandler(self._previous_handler)
