#!/usr/bin/env python3
"""Own the AppMenu registrar on the private session bus."""
import ctypes as C
import json
import os
from pathlib import Path

from gi.repository import Gio, GLib

from x11_client_identity import X11IdentityError, query_x11_client_identity


NAME = 'com.canonical.AppMenu.Registrar'
PATH = '/com/canonical/AppMenu/Registrar'
MAX_WINDOWS = 256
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


class Registrar:
    def __init__(self, bus, display, authority):
        self.bus = bus
        self.display = display
        self.authority = authority
        self.windows = {}
        self.revision = 0
        self.watch = None
        self.watch_source = None
        self.generation = None
        self.state_path = Path(os.environ['XDG_RUNTIME_DIR'])/'xwayland-state.json' if display else None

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
        if not self.display or not self.authority or not window:
            return False
        try:
            reply = self.bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                                       'GetConnectionUnixProcessID', GLib.Variant('(s)', (sender,)),
                                       GLib.VariantType.new('(u)'), Gio.DBusCallFlags.NO_AUTO_START, 1000, None)
            # The menu worker separately checks Core's live, per-window XRes binding.
            owner = query_x11_client_identity(self.display, self.authority, window_id=window,
                                              window_generation='1', xwayland_generation=str(self.generation), challenge='1')
            return owner['pid'] == reply.unpack()[0]
        except (GLib.Error, X11IdentityError):
            return False

    def unregister(self, window, *, destroyed=False):
        del self.windows[window]
        if not destroyed and self.watch:
            self.watch.select(window, False)
        self.bus.emit_signal(None, PATH, NAME, 'WindowUnregistered', GLib.Variant('(u)', (window,)))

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
            self.bus.emit_signal(None, PATH, NAME, 'WindowRegistered', GLib.Variant('(uso)', (window, sender, path)))
        return True

    def dispatch(self, _bus, sender, _path, _interface, method, parameters, invocation):
        # Reattach on the first request for the replacement display.
        self.follow_xwayland()
        self.reap_destroyed(sync=True)
        args = parameters.unpack()
        result = GLib.Variant('()', ())
        if method == 'RegisterWindow':
            window, path = args
            if not self.register(sender, window, path):
                invocation.return_dbus_error('org.freedesktop.DBus.Error.AccessDenied', 'X11 window owner required')
                return
        elif method == 'UnregisterWindow':
            window, = args
            if self.windows.get(window, (None,))[0] == sender:
                self.unregister(window)
        elif method == 'GetMenuForWindow':
            result = GLib.Variant('(so)', self.windows.get(args[0], ('', '/', 0))[:2])
        elif method == 'GetRegistration':
            owner, path, revision = self.windows.get(args[0], ('', '/', 0))
            result = GLib.Variant('(tso)', (revision, owner, path))
        elif method == 'GetMenus':
            result = GLib.Variant('(a(uso))', ([(window, *entry[:2]) for window, entry in self.windows.items()],))
        invocation.return_value(result)

    def peer_changed(self, _bus, _sender, _path, _interface, _signal, parameters, *_):
        name, _, owner = parameters.unpack()
        if name.startswith(':') and not owner:
            windows = {window for window, entry in self.windows.items() if entry[0] == name}
            if windows:
                self.reap_destroyed(sync=True)
                for window in windows & self.windows.keys():
                    self.unregister(window)


def main():
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    registrar = Registrar(bus, os.environ.get('DISPLAY'), os.environ.get('XAUTHORITY'))
    registrar.follow_xwayland()
    if registrar.display and not registrar.watch:
        raise RuntimeError('Cannot watch registrations on the private XWayland display')
    interface = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION).interfaces[0]
    bus.register_object(PATH, interface, registrar.dispatch)
    bus.signal_subscribe('org.freedesktop.DBus', 'org.freedesktop.DBus', 'NameOwnerChanged',
                         '/org/freedesktop/DBus', None, Gio.DBusSignalFlags.NONE, registrar.peer_changed)
    reply = bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'RequestName',
                          GLib.Variant('(su)', (NAME, 4)), GLib.VariantType.new('(u)'),
                          Gio.DBusCallFlags.NONE, 1000, None)
    if reply.unpack()[0] != 1:
        raise RuntimeError('the private session bus already has an AppMenu registrar')
    loop = GLib.MainLoop()
    bus.connect('closed', lambda *_: loop.quit())
    print(f'READY {bus.get_unique_name()}', flush=True)
    loop.run()


if __name__ == '__main__':
    main()
