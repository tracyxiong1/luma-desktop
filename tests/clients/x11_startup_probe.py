"""Real Xlib startup-notification recipient and root-window observer."""
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import shlex
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'scripts'))
from x11_test_client import Event, X11Windows


class ClientMessage(C.Structure):
    _fields_ = [('type', C.c_int), ('serial', C.c_ulong), ('send_event', C.c_int),
                ('display', C.c_void_p), ('window', C.c_ulong), ('message_type', C.c_ulong),
                ('format', C.c_int), ('data', C.c_long * 5)]


class StartupWindows(X11Windows):
    def __init__(self, display, authority):
        super().__init__(display, authority)
        self.x.XInternAtom.argtypes = [C.c_void_p, C.c_char_p, C.c_int]
        self.x.XInternAtom.restype = C.c_ulong
        self.x.XChangeProperty.argtypes = [C.c_void_p, C.c_ulong, C.c_ulong, C.c_ulong,
                                           C.c_int, C.c_int, C.c_char_p, C.c_int]
        self.x.XCreateWindow.argtypes = [C.c_void_p, C.c_ulong, C.c_int, C.c_int, C.c_uint, C.c_uint,
                                         C.c_uint, C.c_int, C.c_uint, C.c_void_p, C.c_ulong, C.c_void_p]
        self.x.XCreateWindow.restype = C.c_ulong
        self.x.XWindowEvent.argtypes = [C.c_void_p, C.c_ulong, C.c_long, C.POINTER(Event)]
        self.x.XUnmapWindow.argtypes = [C.c_void_p, C.c_ulong]
        self.x.XCheckTypedWindowEvent.argtypes = [C.c_void_p, C.c_ulong, C.c_int, C.POINTER(Event)]
        self.x.XSendEvent.argtypes = [C.c_void_p, C.c_ulong, C.c_int, C.c_long, C.POINTER(Event)]
        atom = lambda name: self.x.XInternAtom(self.display, name, 0)
        self.startup_id = atom(b'_NET_STARTUP_ID')
        self.window_type = atom(b'_NET_WM_WINDOW_TYPE')
        self.splash_type = atom(b'_NET_WM_WINDOW_TYPE_SPLASH')
        self.atom = atom(b'ATOM')
        self.utf8 = atom(b'UTF8_STRING')
        self.begin = atom(b'_NET_STARTUP_INFO_BEGIN')
        self.more = atom(b'_NET_STARTUP_INFO')
        self.wm_hints = atom(b'WM_HINTS')
        self.wm_class = atom(b'WM_CLASS')
        self.string = atom(b'STRING')
        self.partial = {}
        self.messages = []

    def set_startup(self, window, startup_id):
        value = startup_id.encode()
        self.x.XChangeProperty(self.display, window, self.startup_id, self.utf8, 8, 0, value, len(value))
        self.x.XSync(self.display, 0)

    def decorate(self, window):
        self.motif = self.x.XInternAtom(self.display, b'_MOTIF_WM_HINTS', 0)
        hints = (C.c_ulong * 5)(2, 0, 1, 0, 0)
        self.x.XChangeProperty(self.display, window, self.motif, self.motif, 32, 0,
                               C.cast(hints, C.c_char_p), len(hints))

    def withdraw_decorated(self, window):
        # Keep the withdrawn window alive to observe any stale ConfigureNotify
        # that would have produced BadWindow if the toolkit had destroyed it.
        self.x.XSelectInput(self.display, window, 1 << 17)  # StructureNotifyMask
        self.x.XDeleteProperty(self.display, window, self.motif)
        self.x.XUnmapWindow(self.display, window)
        self.x.XSync(self.display, 0)

    def synthetic_configure(self, window):
        event = Event()
        self.x.XSync(self.display, 0)
        while self.x.XCheckTypedWindowEvent(self.display, window, 22, C.byref(event)):
            if event.key.send_event:
                return True
        return False

    def show_splash(self, name, startup_id):
        window = self.create(name)
        value = C.c_ulong(self.splash_type)
        self.x.XChangeProperty(self.display, window, self.window_type, self.atom, 32, 0,
                               C.cast(C.byref(value), C.c_char_p), 1)
        self.set_startup(window, startup_id)
        self.map(window)
        return window

    def dialog(self, name, *, embedded=False):
        window = self.create(name)
        atom = lambda name: self.x.XInternAtom(self.display, name, 0)
        def property32(key, kind, value):
            data = C.c_ulong(value)
            self.x.XChangeProperty(self.display, window, key, kind, 32, 0,
                                   C.cast(C.byref(data), C.c_char_p), 1)
        property32(self.window_type, self.atom, atom(b'_NET_WM_WINDOW_TYPE_DIALOG'))
        if embedded:
            # Some toolkits own their modal from a child widget without a
            # separate managed toplevel. The XID alone grants no authority.
            child = self.x.XCreateSimpleWindow(self.display, self.root, 0, 0, 1, 1, 0, 0, 0)
            property32(atom(b'WM_TRANSIENT_FOR'), atom(b'WINDOW'), child)
            property32(atom(b'_NET_WM_STATE'), self.atom, atom(b'_NET_WM_STATE_MODAL'))
        self.map(window)
        return window

    def fullscreen(self, window):
        event = Event()
        message = event.client
        message.type, message.display, message.window = 33, self.display, window
        message.message_type = self.x.XInternAtom(self.display, b'_NET_WM_STATE', 0)
        message.format = 32
        message.data[0] = 1  # _NET_WM_STATE_ADD
        message.data[1] = self.x.XInternAtom(self.display, b'_NET_WM_STATE_FULLSCREEN', 0)
        message.data[3] = 1  # application request
        assert self.x.XSendEvent(self.display, self.root, 0, (1 << 19) | (1 << 20), C.byref(event))
        self.x.XSync(self.display, 0)

    def set_group(self, window, leader):
        # Format 32 data uses native longs in the Xlib API.
        values = (C.c_ulong * 9)(1 << 6, 0, 0, 0, 0, 0, 0, 0, leader)
        self.x.XChangeProperty(self.display, window, self.wm_hints, self.wm_hints, 32, 0,
                               C.cast(values, C.c_char_p), len(values))
        self.x.XSync(self.display, 0)

    def set_class(self, window, instance, class_name):
        data = (instance+'\0'+class_name+'\0').encode('ascii')
        self.x.XChangeProperty(self.display, window, self.wm_class, self.string, 8, 0, data, len(data))
        self.x.XSync(self.display, 0)

    def input_only(self):
        window = self.x.XCreateWindow(self.display, self.root, 0, 0, 1, 1, 0, 0, 2, None, 0, None)
        self.x.XSync(self.display, 0)
        return window

    def map_and_wait(self, window):
        structure_notify = 1 << 17
        self.x.XSelectInput(self.display, window, structure_notify)
        self.map(window)
        event = Event()
        while event.type != 19:  # MapNotify
            self.x.XWindowEvent(self.display, window, structure_notify, C.byref(event))

    def recreate(self, window, *, width=1, height=1, background=None):
        # Xlib generates fresh IDs. A checked XCB request on the same X client
        # recreates the exact freed ID without editing any application state.
        bridge = C.CDLL('libX11-xcb.so.1')
        bridge.XGetXCBConnection.argtypes = [C.c_void_p]
        bridge.XGetXCBConnection.restype = C.c_void_p
        connection = bridge.XGetXCBConnection(self.display)
        xcb = C.CDLL('libxcb.so.1')
        xcb.xcb_create_window_checked.argtypes = [C.c_void_p, C.c_uint8, C.c_uint32, C.c_uint32,
                                                  C.c_int16, C.c_int16, C.c_uint16, C.c_uint16,
                                                  C.c_uint16, C.c_uint16, C.c_uint32, C.c_uint32, C.c_void_p]
        xcb.xcb_create_window_checked.restype = C.c_uint
        xcb.xcb_request_check.argtypes = [C.c_void_p, C.c_uint]
        xcb.xcb_request_check.restype = C.c_void_p
        values = (C.c_uint32 * 1)(background) if background is not None else None
        mask = (1 << 1) if values is not None else 0  # XCB_CW_BACK_PIXEL
        cookie = xcb.xcb_create_window_checked(connection, 0, window, self.root, 0, 0, width, height,
                                               0, 1, 0, mask, values)
        assert not xcb.xcb_request_check(connection, cookie), 'X11 rejected reuse of the retired group leader ID'


    def observe(self):
        self.x.XSelectInput(self.display, self.root, 1 << 22)  # PropertyChangeMask
        self.x.XSync(self.display, 0)

    def emit(self, sender, chunk, *, begin, format=8):
        assert len(chunk) <= 20
        event = ClientMessage(type=33, display=self.display, window=sender,
                              message_type=self.begin if begin else self.more, format=format)
        C.memmove(C.addressof(event) + ClientMessage.data.offset, chunk, len(chunk))
        assert self.x.XSendEvent(self.display, self.root, 0, 1 << 22, C.cast(C.byref(event), C.POINTER(Event)))

    def broadcast(self, message):
        sender = self.input_only()
        for index in range(0, len(message), 20):
            self.emit(sender, message[index:index+20], begin=index == 0)
        self.destroy(sender)

    def read(self):
        while self.x.XPending(self.display):
            event = Event()
            self.x.XNextEvent(self.display, C.byref(event))
            if event.type != 33:  # ClientMessage
                continue
            message = ClientMessage.from_buffer(event)
            if message.format != 8 or message.message_type not in (self.begin, self.more):
                continue
            if message.message_type == self.begin:
                self.partial[message.window] = bytearray()
            data = self.partial.get(message.window)
            if data is None:
                continue
            data.extend(C.string_at(C.addressof(message) + ClientMessage.data.offset, 20))
            if b'\0' not in data:
                continue
            kind, *fields = shlex.split(bytes(data).split(b'\0', 1)[0].decode())
            self.messages.append((kind, dict(field.split('=', 1) for field in fields)))
            del self.partial[message.window]
        return self.messages


def wait_for(path):
    while not path.is_file():
        time.sleep(.01)


def open_secondary_windows(connection, directory):
    for name in ('Unrequested', 'Chooser', 'Repeated', 'Modal', 'Cancelled', 'Presenter'):
        wait_for(directory/name)
        if name in ('Cancelled', 'Presenter'):
            window = connection.create(name)
            connection.map(window)
            wait_for(directory/(name+'-fullscreen'))
            connection.fullscreen(window)
        else:
            window = connection.dialog(name, embedded=name == 'Modal')
        wait_for(directory/(name+'-close'))
        connection.destroy(window)


def group_windows(connection, directory, name, mode, startup_id):
    other = StartupWindows(os.environ['DISPLAY'], os.environ['XAUTHORITY']) if mode == 'group-foreign' else connection
    leader = other.input_only() if mode == 'group-input' else other.create(name+' leader')
    if mode != 'group-updated':
        other.set_startup(leader, startup_id)
    sibling = connection.create(name+' sibling')
    inherited = mode in ('group-output', 'group-input', 'group-updated', 'group-rebound')
    target = None
    if mode == 'group-rebound':
        target = connection.create(name+' target')
        connection.set_group(target, leader)
    if not inherited:
        connection.set_group(sibling, leader)
        if mode == 'group-override':
            connection.set_startup(sibling, 'different-direct-startup-id')
    (directory/'group.json').write_text(json.dumps(dict(leader=leader, sibling=sibling)))
    wait_for(directory/'map')
    if mode in ('group-retired', 'group-rebound'):
        connection.destroy(leader)
        connection.recreate(leader)
        connection.set_startup(leader, startup_id)
    connection.map(sibling)
    wait_for(directory/'map-target')
    if target is None:
        target = connection.create(name+' target')
    if inherited:
        connection.set_group(target, leader)
    else:
        connection.set_startup(target, startup_id)
    if mode == 'group-updated':
        connection.map_and_wait(target)
        (directory/'mapped-before-publication').touch()
        connection.set_startup(leader, startup_id)
    else:
        connection.map(target)
    wait_for(directory/'exit')
    if other is not connection:
        other.close()


def main(name, mode):
    directory = Path(os.environ['LUMA_APPLICATION_STATE_DIR'])
    startup_id = os.environ.pop('DESKTOP_STARTUP_ID', '')
    if mode == 'disabled':
        assert not startup_id
    else:
        assert startup_id.startswith('luma-') and startup_id.endswith('_TIME0')
    (directory/'startup.json').write_text(json.dumps(dict(
        pid=os.getpid(), digest=hashlib.sha256(startup_id.encode()).hexdigest() if startup_id else None)))
    if mode == 'failed':
        return 27
    connection = StartupWindows(os.environ['DISPLAY'], os.environ['XAUTHORITY'])
    if mode.startswith('group-'):
        group_windows(connection, directory, name, mode, startup_id)
        connection.close()
        return 0
    wait_for(directory/'map')
    if mode == 'splash':
        splash = connection.show_splash(name+' splash', startup_id)
        wait_for(directory/'dismiss-splash')
        connection.destroy(splash)
    sibling = connection.create(name+' sibling')
    connection.map(sibling)
    if mode in ('exact', 'splash'):
        wait_for(directory/'map-target')
        target = connection.create(name+' target')
        connection.set_startup(target, startup_id)
        connection.map(target)
        if mode == 'splash':
            open_secondary_windows(connection, directory)
    wait_for(directory/'exit')
    connection.close()
    return 0


if __name__ == '__main__':
    sys.exit(main(*sys.argv[1:]))
