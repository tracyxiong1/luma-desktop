#!/usr/bin/env python3
"""Own the AppMenu registrar on the private session bus."""
import ctypes as C
import os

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


class DestroyEvent(C.Structure):
    _fields_ = [('type', C.c_int), ('serial', C.c_ulong), ('sent', C.c_int),
                ('display', C.c_void_p), ('event', C.c_ulong), ('window', C.c_ulong)]


class Event(C.Union):
    _fields_ = [('destroy', DestroyEvent), ('padding', C.c_long * 24)]


class WindowWatch:
    """Observe exact X11 resource lifetime on the Registrar's own connection."""
    def __init__(self, display):
        self.x11 = C.CDLL('libX11.so.6')
        error_handler = C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_void_p)
        signatures = {
            'XOpenDisplay': ([C.c_char_p], C.c_void_p),
            'XConnectionNumber': ([C.c_void_p], C.c_int),
            'XSetErrorHandler': ([error_handler], C.c_void_p),
            'XSelectInput': ([C.c_void_p, C.c_ulong, C.c_long], C.c_int),
            'XSync': ([C.c_void_p, C.c_int], C.c_int),
            'XPending': ([C.c_void_p], C.c_int),
            'XNextEvent': ([C.c_void_p, C.POINTER(Event)], C.c_int),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.x11, name)
            function.argtypes, function.restype = arguments, result
        self.display = self.x11.XOpenDisplay(display.encode())
        if not self.display:
            raise RuntimeError('Cannot watch registrations on the private XWayland display')
        self.fd = self.x11.XConnectionNumber(self.display)
        self.error = False
        self.handler = error_handler(self.x_error)
        self.x11.XSetErrorHandler(self.handler)

    def x_error(self, *_):
        self.error = True
        return 0

    def select(self, window, enable):
        self.error = False
        self.x11.XSelectInput(self.display, window, (1 << 17) if enable else 0)  # StructureNotifyMask
        self.x11.XSync(self.display, 0)
        return not self.error

    def destroyed(self, *, sync):
        if sync:
            self.x11.XSync(self.display, 0)
        result = set()
        event = Event()
        while self.x11.XPending(self.display):
            self.x11.XNextEvent(self.display, C.byref(event))
            if event.destroy.type == 17 and not event.destroy.sent:
                result.add(event.destroy.window)
        return result


class Registrar:
    def __init__(self, bus, display, authority):
        self.bus = bus
        self.display = display
        self.authority = authority
        self.windows = {}
        self.revision = 0
        self.watch = WindowWatch(display) if display else None

    def authorize(self, sender, window):
        if not self.display or not self.authority or not window:
            return False
        try:
            reply = self.bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                                       'GetConnectionUnixProcessID', GLib.Variant('(s)', (sender,)),
                                       GLib.VariantType.new('(u)'), Gio.DBusCallFlags.NO_AUTO_START, 1000, None)
            # The menu worker separately checks Core's live, per-window XRes binding.
            owner = query_x11_client_identity(self.display, self.authority, window_id=window,
                                              window_generation='1', xwayland_generation='1', challenge='1')
            return owner['pid'] == reply.unpack()[0]
        except (GLib.Error, X11IdentityError):
            return False

    def unregister(self, window, *, destroyed=False):
        del self.windows[window]
        if not destroyed:
            self.watch.select(window, False)
        self.bus.emit_signal(None, PATH, NAME, 'WindowUnregistered', GLib.Variant('(u)', (window,)))

    def reap_destroyed(self, *, sync=False):
        destroyed = self.watch.destroyed(sync=sync) if self.watch else set()
        for window in destroyed & self.windows.keys():
            self.unregister(window, destroyed=True)
        return destroyed

    def register(self, sender, window, path):
        if (not self.watch or not window or len(path) > 512
                or window not in self.windows and len(self.windows) >= MAX_WINDOWS
                or not self.watch.select(window, True)):
            return False
        owner = self.authorize(sender, window)
        if window in self.reap_destroyed(sync=True):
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
    if registrar.watch:
        def x_events(_fd, condition):
            if condition & (GLib.IO_HUP | GLib.IO_ERR):
                loop.quit()
                return GLib.SOURCE_REMOVE
            registrar.reap_destroyed()
            return GLib.SOURCE_CONTINUE

        GLib.io_add_watch(registrar.watch.fd, GLib.PRIORITY_DEFAULT,
                          GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, x_events)
    print(f'READY {bus.get_unique_name()}', flush=True)
    loop.run()


if __name__ == '__main__':
    main()
