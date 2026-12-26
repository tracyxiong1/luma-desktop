"""Observe one private XWayland drag in server delivery order, without polling during input."""
import ctypes as C

from x11_test_client import X11Windows


class Header(C.Structure):
    _fields_ = [('type', C.c_int), ('serial', C.c_ulong), ('send_event', C.c_int),
                ('display', C.c_void_p)]


class Child(Header):
    # Only CreateNotify and ConfigureNotify carry geometry after the shared window fields.
    _fields_ = [('parent', C.c_ulong), ('window', C.c_ulong), ('x', C.c_int), ('y', C.c_int),
                ('width', C.c_int), ('height', C.c_int)]


class Selection(Header):
    _fields_ = [('window', C.c_ulong), ('subtype', C.c_int), ('owner', C.c_ulong),
                ('selection', C.c_ulong), ('timestamp', C.c_ulong), ('selection_time', C.c_ulong)]


class Cookie(Header):
    _fields_ = [('extension', C.c_int), ('evtype', C.c_int), ('cookie', C.c_uint), ('data', C.c_void_p)]


class EventMask(C.Structure):
    _fields_ = [('device', C.c_int), ('mask_len', C.c_int), ('mask', C.POINTER(C.c_ubyte))]


class Valuators(C.Structure):
    _fields_ = [('mask_len', C.c_int), ('mask', C.POINTER(C.c_ubyte)), ('values', C.POINTER(C.c_double))]


class RawMotion(Header):
    _fields_ = [('extension', C.c_int), ('evtype', C.c_int), ('time', C.c_ulong),
                ('device', C.c_int), ('source', C.c_int), ('detail', C.c_int), ('flags', C.c_int),
                ('valuators', Valuators), ('raw', C.POINTER(C.c_double))]


CHILD_EVENTS = {16: 'CreateNotify', 17: 'DestroyNotify', 18: 'UnmapNotify',
                19: 'MapNotify', 22: 'ConfigureNotify'}
GENERIC_EVENT, XI_RAW_MOTION = 35, 17


class XdndOrder(X11Windows):
    def __init__(self, session):
        super().__init__(session['xwayland_display'], session['xwayland_authority'], only_existing_atoms=True)

    def start(self):
        self.x.XSelectInput(self.display, self.root, 1 << 19)  # SubstructureNotifyMask
        self.selection = self.x.XInternAtom(self.display, b'XdndSelection', 1)
        self.fixes_event = self.watch_owner() if self.selection else None
        self.xi_opcode = self.watch_motion()
        self.x.XSync(self.display, 1)  # Discard only this observer's pre-gesture queue.

    def watch_owner(self):
        try:
            fixes = C.CDLL('libXfixes.so.3')
        except OSError:
            return None
        intp = C.POINTER(C.c_int)
        fixes.XFixesQueryExtension.argtypes = [C.c_void_p, intp, intp]
        fixes.XFixesSelectSelectionInput.argtypes = [C.c_void_p, C.c_ulong, C.c_ulong, C.c_ulong]
        fixes.XFixesSelectSelectionInput.restype = None
        event, error = C.c_int(), C.c_int()
        if fixes.XFixesQueryExtension(self.display, C.byref(event), C.byref(error)):
            # Observe ownership changes only. Never request the selection payload.
            fixes.XFixesSelectSelectionInput(self.display, self.root, self.selection, 1 | 2 | 4)
            return event.value

    def watch_motion(self):
        try:
            xi = C.CDLL('libXi.so.6')
        except OSError:
            return None
        intp = C.POINTER(C.c_int)
        self.x.XQueryExtension.argtypes = [C.c_void_p, C.c_char_p, intp, intp, intp]
        self.x.XGetEventData.argtypes = [C.c_void_p, C.POINTER(Cookie)]
        self.x.XFreeEventData.argtypes = [C.c_void_p, C.POINTER(Cookie)]
        self.x.XFreeEventData.restype = None
        xi.XIQueryVersion.argtypes = [C.c_void_p, intp, intp]
        xi.XISelectEvents.argtypes = [C.c_void_p, C.c_ulong, C.POINTER(EventMask), C.c_int]
        opcode, event, error = C.c_int(), C.c_int(), C.c_int()
        if not self.x.XQueryExtension(self.display, b'XInputExtension', C.byref(opcode),
                                      C.byref(event), C.byref(error)):
            return None
        major, minor = C.c_int(2), C.c_int(1)
        if xi.XIQueryVersion(self.display, C.byref(major), C.byref(minor)) or (major.value, minor.value) < (2, 1):
            return None  # XI 2.1 allows raw events during another client's grab.
        bits = (C.c_ubyte * 3)()
        bits[XI_RAW_MOTION // 8] = 1 << (XI_RAW_MOTION % 8)
        mask = EventMask(1, len(bits), bits)  # XIAllMasterDevices
        if xi.XISelectEvents(self.display, self.root, C.byref(mask), 1) == 0:
            return opcode.value

    def decode(self, event):
        if Header.from_buffer(event).send_event:
            return None
        if event.type in CHILD_EVENTS:
            child = Child.from_buffer(event)
            result = dict(kind=CHILD_EVENTS[event.type], xid=child.window)
            if event.type in (16, 22):
                result['geometry'] = [child.x, child.y, child.width, child.height]
            return result
        if event.type == self.fixes_event:
            selection = Selection.from_buffer(event)
            if selection.selection == self.selection:
                return dict(kind='XdndSelection', owner=selection.owner, subtype=selection.subtype,
                            time=selection.timestamp, selection_time=selection.selection_time)
        if event.type == GENERIC_EVENT:
            cookie = Cookie.from_buffer(event)
            if cookie.extension != self.xi_opcode or cookie.evtype != XI_RAW_MOTION:
                return None
            if not self.x.XGetEventData(self.display, C.byref(cookie)):
                return dict(kind='XI_RawMotion', unavailable=True)
            try:
                raw = RawMotion.from_address(cookie.data)
                values = raw.valuators
                # Packed valuators may omit an axis or use relative device units.
                present = values.mask[0] if values.mask_len > 0 and values.mask else 0
                axes = [axis for axis in (0, 1) if present & (1 << axis)]
                return dict(kind='XI_RawMotion', time=raw.time, device=raw.device, source=raw.source,
                            axes={str(axis): values.values[i] for i, axis in enumerate(axes)})
            finally:
                self.x.XFreeEventData(self.display, C.byref(cookie))

    def pointer(self):
        root, child = C.c_ulong(), C.c_ulong()
        x, y, wx, wy, buttons = C.c_int(), C.c_int(), C.c_int(), C.c_int(), C.c_uint()
        fields = (root, child, x, y, wx, wy, buttons)
        self.x.XQueryPointer.argtypes = [C.c_void_p, C.c_ulong, *(C.POINTER(type(v)) for v in fields)]
        if self.x.XQueryPointer(self.display, self.root, *(C.byref(v) for v in fields)):
            return dict(child=child.value, xy=[x.value, y.value], mask=buttons.value)

    def snapshot(self):
        pointer = self.pointer()  # Round trip after the original accept wait ends.
        self.x.XEventsQueued.argtypes = [C.c_void_p, C.c_int]
        queued = self.x.XEventsQueued(self.display, 0)  # QueuedAlready, no more reads.
        events = []
        # XEvent.serial counts requests on this connection and can repeat across the whole drag.
        for seq, event in zip(range(1, min(queued, 512) + 1), self.events()):
            decoded = self.decode(event)
            if decoded:
                events.append(dict(seq=seq, **decoded))
        return dict(pointer=pointer, owner_subscribed=self.fixes_event is not None,
                    motion_subscribed=self.xi_opcode is not None, truncated=queued > 512, events=events)
