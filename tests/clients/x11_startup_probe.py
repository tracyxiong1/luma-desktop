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
        atom = lambda name: self.x.XInternAtom(self.display, name, 0)
        self.startup_id = atom(b'_NET_STARTUP_ID')
        self.utf8 = atom(b'UTF8_STRING')
        self.begin = atom(b'_NET_STARTUP_INFO_BEGIN')
        self.more = atom(b'_NET_STARTUP_INFO')
        self.partial = {}
        self.messages = []

    def set_startup(self, window, startup_id):
        value = startup_id.encode()
        self.x.XChangeProperty(self.display, window, self.startup_id, self.utf8, 8, 0, value, len(value))
        self.x.XSync(self.display, 0)

    def observe(self):
        self.x.XSelectInput(self.display, self.root, 1 << 22)  # PropertyChangeMask
        self.x.XSync(self.display, 0)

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
    while not (directory/'map').is_file():
        time.sleep(.01)
    connection = StartupWindows(os.environ['DISPLAY'], os.environ['XAUTHORITY'])
    sibling = connection.create(name+' sibling')
    connection.map(sibling)
    if mode == 'exact':
        while not (directory/'map-target').is_file():
            time.sleep(.01)
        target = connection.create(name+' target')
        connection.set_startup(target, startup_id)
        connection.map(target)
    while not (directory/'exit').is_file():
        time.sleep(.03)
    connection.close()
    return 0


if __name__ == '__main__':
    sys.exit(main(*sys.argv[1:]))
