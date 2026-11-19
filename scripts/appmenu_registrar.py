#!/usr/bin/env python3
"""Own the AppMenu registrar on the private session bus."""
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
  <signal name="WindowRegistered"><arg type="u"/><arg type="s"/><arg type="o"/></signal>
  <signal name="WindowUnregistered"><arg type="u"/></signal>
</interface></node>'''


class Registrar:
    def __init__(self, bus, display, authority):
        self.bus = bus
        self.display = display
        self.authority = authority
        self.windows = {}

    def authorize(self, sender, window):
        if not self.display or not self.authority or not window:
            return False
        try:
            reply = self.bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                                       'GetConnectionUnixProcessID', GLib.Variant('(s)', (sender,)),
                                       GLib.VariantType.new('(u)'), Gio.DBusCallFlags.NO_AUTO_START, 1000, None)
            # The renderer separately checks Core's live, per-window XRes binding.
            owner = query_x11_client_identity(self.display, self.authority, window_id=window,
                                              window_generation='1', xwayland_generation='1', challenge='1')
            return owner['pid'] == reply.unpack()[0]
        except (GLib.Error, X11IdentityError):
            return False

    def unregister(self, window):
        del self.windows[window]
        self.bus.emit_signal(None, PATH, NAME, 'WindowUnregistered', GLib.Variant('(u)', (window,)))

    def dispatch(self, _bus, sender, _path, _interface, method, parameters, invocation):
        args = parameters.unpack()
        result = GLib.Variant('()', ())
        if method == 'RegisterWindow':
            window, path = args
            if (len(path) > 512 or window not in self.windows and len(self.windows) >= MAX_WINDOWS
                    or not self.authorize(sender, window)):
                invocation.return_dbus_error('org.freedesktop.DBus.Error.AccessDenied', 'X11 window owner required')
                return
            self.windows[window] = (sender, path)
            self.bus.emit_signal(None, PATH, NAME, 'WindowRegistered', GLib.Variant('(uso)', (window, sender, path)))
        elif method == 'UnregisterWindow':
            window, = args
            if self.windows.get(window, (None,))[0] == sender:
                self.unregister(window)
        elif method == 'GetMenuForWindow':
            result = GLib.Variant('(so)', self.windows.get(args[0], ('', '/')))
        elif method == 'GetMenus':
            result = GLib.Variant('(a(uso))', ([(window, *entry) for window, entry in self.windows.items()],))
        invocation.return_value(result)

    def peer_changed(self, _bus, _sender, _path, _interface, _signal, parameters, *_):
        name, _, owner = parameters.unpack()
        if name.startswith(':') and not owner:
            for window, entry in list(self.windows.items()):
                if entry[0] == name:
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
    print('READY', flush=True)
    loop.run()


if __name__ == '__main__':
    main()
