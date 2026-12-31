#!/usr/bin/env python3
"""Serve AppMenu with a window registry that survives loss of the bus owner."""
import argparse
import ctypes as C
import json
import os
import socket

from gi.repository import Gio, GLib


NAME = 'com.canonical.AppMenu.Registrar'
PATH = '/com/canonical/AppMenu/Registrar'
MAX_WINDOWS = 256
MAX_PENDING = 64
MAX_PACKET = 192 * 1024
ERROR_PREFIX = 'org.freedesktop.DBus.Error.'
INTROSPECTION = f'''<node><interface name="{NAME}">
  <method name="RegisterWindow"><arg type="u" direction="in"/><arg type="o" direction="in"/></method>
  <method name="UnregisterWindow"><arg type="u" direction="in"/></method>
  <method name="GetMenuForWindow"><arg type="u" direction="in"/>
    <arg type="s" direction="out"/><arg type="o" direction="out"/></method>
  <method name="GetMenus"><arg type="a(uso)" direction="out"/></method>
  <method name="GetRegistration"><arg type="u" direction="in"/>
    <arg type="t" direction="out"/><arg type="s" direction="out"/><arg type="o" direction="out"/></method>
  <signal name="WindowRegistered"><arg type="u"/><arg type="s"/><arg type="o"/></signal>
  <signal name="WindowUnregistered"><arg type="u"/></signal>
</interface></node>'''


class Cookie(C.Structure):
    _fields_ = [('sequence', C.c_uint)]


class DestroyEvent(C.Structure):
    _fields_ = [('type', C.c_uint8), ('pad', C.c_uint8), ('sequence', C.c_uint16),
                ('event', C.c_uint32), ('window', C.c_uint32)]


class WindowWatch:
    """Observe X11 window lifetimes with recoverable connection errors."""
    def __init__(self, display):
        self.xcb = C.CDLL('libxcb.so.1')
        self.free = C.CDLL(None).free
        self.free.argtypes, self.free.restype = [C.c_void_p], None
        pointer, word = C.c_void_p, C.c_uint32
        signatures = {
            'xcb_connect': ([C.c_char_p, C.POINTER(C.c_int)], pointer),
            'xcb_disconnect': ([pointer], None),
            'xcb_get_file_descriptor': ([pointer], C.c_int),
            'xcb_connection_has_error': ([pointer], C.c_int),
            'xcb_change_window_attributes_checked': ([pointer, word, word, C.POINTER(word)], Cookie),
            'xcb_request_check': ([pointer, Cookie], pointer),
            'xcb_get_input_focus': ([pointer], Cookie),
            'xcb_get_input_focus_reply': ([pointer, Cookie, C.POINTER(pointer)], pointer),
            'xcb_poll_for_event': ([pointer], pointer),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.xcb, name)
            function.argtypes, function.restype = arguments, result
        self.connection = self.xcb.xcb_connect(display.encode(), None)
        if not self.connected:
            self.close()
            raise ConnectionError('Cannot watch the private XWayland display')
        self.fd = self.xcb.xcb_get_file_descriptor(self.connection)

    @property
    def connected(self):
        return bool(self.connection and not self.xcb.xcb_connection_has_error(self.connection))

    def close(self):
        if self.connection:
            self.xcb.xcb_disconnect(self.connection)
            self.connection = None

    def select(self, window, enable):
        events = C.c_uint32((1 << 17) if enable else 0)  # StructureNotifyMask
        request = self.xcb.xcb_change_window_attributes_checked(
            self.connection, window, 1 << 11, C.byref(events))  # CWEventMask
        error = self.xcb.xcb_request_check(self.connection, request)
        self.free(error)
        return not error and self.connected

    def destroyed(self, *, sync):
        if sync:
            # Round-trip without discarding events queued ahead of the reply.
            request = self.xcb.xcb_get_input_focus(self.connection)
            reply = self.xcb.xcb_get_input_focus_reply(self.connection, request, None)
            if not reply:
                raise ConnectionError('XWayland did not answer the window watch')
            self.free(reply)
        result = set()
        while event := self.xcb.xcb_poll_for_event(self.connection):
            try:
                destroyed = DestroyEvent.from_address(event)
                # The high bit is set for synthetic SendEvent traffic.
                if destroyed.type == 17:
                    result.add(destroyed.window)
            finally:
                self.free(event)
        if not self.connected:
            raise ConnectionError('XWayland window watch disconnected')
        return result


class WindowRegistry:
    def __init__(self, bus, display, authority, emit):
        self.bus = bus
        self.display = display
        self.authority = authority
        self.emit = emit
        self.windows = {}
        self.revision = 0
        self.watch = None
        self.watch_source = None
        self.generation = None
        # Only the private XWayland registry needs the state file and XRes.
        # Load them at startup so the first registration keeps its time budget.
        self.state_path = self.xres = None
        if display:
            from pathlib import Path
            self.state_path = Path(os.environ['XDG_RUNTIME_DIR'])/'xwayland-state.json'
            if authority:
                import x11_client_identity
                self.xres = x11_client_identity

    def current_generation(self):
        if self.state_path is None:
            return None
        try:
            state = json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return None
        generation = state.get('generation')
        return generation if (state.get('phase') == 'running'
                              and type(generation) is int and generation > 0) else None

    def detach_watch(self):
        if self.watch_source is not None:
            GLib.source_remove(self.watch_source)
            self.watch_source = None
        if self.watch is not None:
            self.watch.close()
            self.watch = None
        self.generation = None
        for window in list(self.windows):
            self.unregister(window, destroyed=True)

    def watch_events(self, _fd, condition):
        if condition & (GLib.IO_HUP | GLib.IO_ERR | GLib.IO_NVAL):
            self.watch_source = None
            self.detach_watch()
            return GLib.SOURCE_REMOVE
        self.reap_destroyed()
        return GLib.SOURCE_CONTINUE if self.watch else GLib.SOURCE_REMOVE

    def follow_xwayland(self):
        generation = self.current_generation()
        if self.watch and (self.generation != generation or not self.watch.connected):
            self.detach_watch()
        if generation is not None and self.watch is None:
            try:
                watch = WindowWatch(self.display)
            except ConnectionError:
                return
            if generation != self.current_generation():
                watch.close()
                return
            self.watch, self.generation = watch, generation
            self.watch_source = GLib.io_add_watch(
                watch.fd, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR | GLib.IO_NVAL,
                self.watch_events)

    def authorize(self, sender, window):
        if not self.display or not self.authority or not window or self.xres is None:
            return False
        try:
            reply = self.bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                                       'GetConnectionUnixProcessID', GLib.Variant('(s)', (sender,)),
                                       GLib.VariantType.new('(u)'), Gio.DBusCallFlags.NO_AUTO_START, 1000, None)
            # The menu worker separately checks Core's live, per-window XRes binding.
            owner = self.xres.query_x11_client_identity(
                self.display, self.authority, window_id=window, window_generation='1',
                xwayland_generation=str(self.generation), challenge='1')
            return owner['pid'] == reply.unpack()[0]
        except (GLib.Error, self.xres.X11IdentityError):
            return False

    def unregister(self, window, *, destroyed=False):
        del self.windows[window]
        if not destroyed and self.watch:
            self.watch.select(window, False)
        self.emit('WindowUnregistered', '(u)', (window,))

    def reap_destroyed(self, *, sync=False):
        if not self.watch:
            return set()
        try:
            destroyed = self.watch.destroyed(sync=sync)
        except ConnectionError:
            self.detach_watch()
            return set()
        for window in destroyed & self.windows.keys():
            self.unregister(window, destroyed=True)
        return destroyed

    def register(self, sender, window, path):
        watch = self.watch
        if (not watch or not window or len(path) > 512
                or window not in self.windows and len(self.windows) >= MAX_WINDOWS
                or not watch.select(window, True)):
            return False
        owner = self.authorize(sender, window)
        destroyed = self.reap_destroyed(sync=True)
        if self.watch is not watch or window in destroyed:
            return False
        if self.generation != self.current_generation():
            self.detach_watch()
            return False
        if not owner:
            if window not in self.windows:
                self.watch.select(window, False)
            return False
        if self.windows.get(window, ())[:2] != (sender, path):
            self.revision += 1
            self.windows[window] = (sender, path, self.revision)
            self.emit('WindowRegistered', '(uso)', (window, sender, path))
        return True

    def dispatch(self, sender, method, args):
        # Reattach on the first request for the replacement display.
        self.follow_xwayland()
        self.reap_destroyed(sync=True)
        if method == 'RegisterWindow':
            window, path = args
            if not self.register(sender, window, path):
                return None
        elif method == 'UnregisterWindow':
            window, = args
            if self.windows.get(window, (None,))[0] == sender:
                self.unregister(window)
        elif method == 'GetMenuForWindow':
            return '(so)', self.windows.get(args[0], ('', '/', 0))[:2]
        elif method == 'GetRegistration':
            owner, path, revision = self.windows.get(args[0], ('', '/', 0))
            return '(tso)', (revision, owner, path)
        elif method == 'GetMenus':
            return '(a(uso))', ([(window, *entry[:2]) for window, entry in self.windows.items()],)
        return '()', ()

    def peer_changed(self, _bus, _sender, _path, _interface, _signal, parameters, *_):
        name, _, owner = parameters.unpack()
        if name.startswith(':') and not owner:
            windows = {window for window, entry in self.windows.items() if entry[0] == name}
            if windows:
                self.reap_destroyed(sync=True)
                for window in windows & self.windows.keys():
                    self.unregister(window)


IO_LOSS = GLib.IO_HUP | GLib.IO_ERR | GLib.IO_NVAL


class Channel:
    def __init__(self, fd, receive, lost):
        self.socket = socket.socket(fileno=fd)
        self.socket.set_inheritable(False)
        self.socket.setblocking(False)
        self.receive, self.lost = receive, lost
        self.source = GLib.io_add_watch(
            fd, GLib.PRIORITY_DEFAULT, GLib.IO_IN | IO_LOSS, self.read)

    def close(self):
        if self.source:
            GLib.source_remove(self.source)
            self.source = None
            self.socket.close()

    def read(self, _fd, condition):
        if not condition & IO_LOSS:
            try:
                packet = self.socket.recv(MAX_PACKET + 1)
                if 0 < len(packet) <= MAX_PACKET:
                    self.receive(*json.loads(packet))
                    return GLib.SOURCE_CONTINUE if self.source else GLib.SOURCE_REMOVE
            except BlockingIOError:
                return GLib.SOURCE_CONTINUE
            except OSError:
                pass
        self.close()
        self.lost()
        return GLib.SOURCE_REMOVE

    def send(self, *message):
        if self.source:
            try:
                self.socket.send(json.dumps(message, separators=(',', ':')).encode())
            except OSError:
                # Drop the connection on backpressure so the replacement starts
                # from a fresh lookup after any lost registration signal.
                self.close()
                self.lost()


def run_registry(bus, loop, fd):
    # The launcher passes a fresh connected FD for each public bus owner.
    # Only that owner can forward the D-Bus sender of a method invocation.
    with socket.socket(fileno=fd) as launcher:
        launcher.set_inheritable(False)
        link = None

        def emit(*message):
            if link:
                link.send(None, message)

        registry = WindowRegistry(bus, os.environ.get('DISPLAY'), os.environ.get('XAUTHORITY'), emit)
        registry.follow_xwayland()
        bus.signal_subscribe('org.freedesktop.DBus', 'org.freedesktop.DBus', 'NameOwnerChanged',
                             '/org/freedesktop/DBus', None, Gio.DBusSignalFlags.NONE, registry.peer_changed)

        def attach(_fd, _condition):
            nonlocal link
            _, fds, _, _ = socket.recv_fds(launcher, 1, 1, socket.MSG_CMSG_CLOEXEC)
            if not fds:
                loop.quit()
                return GLib.SOURCE_REMOVE
            if link:
                link.close()
            link = Channel(fds[0], request, lambda: None)
            return GLib.SOURCE_CONTINUE

        def request(sequence, sender, method, arguments):
            link.send(sequence, registry.dispatch(sender, method, arguments))

        GLib.io_add_watch(fd, GLib.PRIORITY_DEFAULT, GLib.IO_IN | IO_LOSS, attach)
        loop.run()


def run_frontend(bus, loop, fd):
    pending = {}
    sequence = 0

    def receive(serial, result):
        if serial is None:
            name, signature, values = result
            bus.emit_signal(None, PATH, NAME, name, GLib.Variant(signature, values))
            return
        invocation = pending.pop(serial)
        if result is None:
            invocation.return_dbus_error(ERROR_PREFIX+'AccessDenied', 'X11 window owner required')
        else:
            signature, values = result
            invocation.return_value(GLib.Variant(signature, values))

    channel = Channel(fd, receive, loop.quit)

    def dispatch(_bus, sender, _path, _interface, method, parameters, invocation):
        nonlocal sequence
        if len(pending) >= MAX_PENDING:
            invocation.return_dbus_error(ERROR_PREFIX+'LimitsExceeded', 'AppMenu request limit reached')
            return
        sequence += 1
        pending[sequence] = invocation
        channel.send(sequence, sender, method, parameters.unpack())

    interface = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION).interfaces[0]
    bus.register_object(PATH, interface, dispatch)
    reply = bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'RequestName',
                          GLib.Variant('(su)', (NAME, 4)), GLib.VariantType.new('(u)'),
                          Gio.DBusCallFlags.NONE, 1000, None)
    if reply.unpack()[0] != 1:
        raise RuntimeError('the private session bus already has an AppMenu registrar')
    print(f'READY {bus.get_unique_name()}', flush=True)
    loop.run()
    channel.close()


def run_wayland_frontend(bus, loop, fd):
    # Without an X display no window can register or survive a bus owner
    # restart. Keep the existing asynchronous D-Bus replies and channel limits.
    empty = WindowRegistry(None, None, None, None)

    def request(sequence, sender, method, arguments):
        link.send(sequence, empty.dispatch(sender, method, arguments))

    # The parent socket still closes on supervisor loss, including during exec.
    parent = Channel(fd, lambda *_: loop.quit(), loop.quit)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    link = Channel(server.detach(), request, loop.quit)
    try:
        run_frontend(bus, loop, client.detach())
    finally:
        link.close()
        parent.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--registry-fd', type=int)
    modes.add_argument('--frontend-fd', type=int)
    modes.add_argument('--wayland-fd', type=int)
    args = parser.parse_args()
    if args.wayland_fd is not None and ('DISPLAY' in os.environ or 'XAUTHORITY' in os.environ):
        parser.error('--wayland-fd requires a session without X11')
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    loop = GLib.MainLoop()
    bus.connect('closed', lambda *_: loop.quit())
    if args.registry_fd is not None:
        run_registry(bus, loop, args.registry_fd)
    elif args.wayland_fd is not None:
        run_wayland_frontend(bus, loop, args.wayland_fd)
    else:
        run_frontend(bus, loop, args.frontend_fd)


if __name__ == '__main__':
    main()
