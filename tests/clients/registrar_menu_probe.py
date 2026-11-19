"""A real X11 window exporting DBusMenu exclusively through the Registrar."""
import json
import os
from pathlib import Path
import sys

from gi.repository import Gio, GLib

from x11_startup_probe import StartupWindows


REGISTRAR = 'com.canonical.AppMenu.Registrar'
REGISTRAR_PATH = '/com/canonical/AppMenu/Registrar'
MENU = 'com.canonical.dbusmenu'
INTERFACE = Gio.DBusNodeInfo.new_for_xml(f'''<node><interface name="{MENU}">
  <method name="GetLayout"><arg type="i" direction="in"/><arg type="i" direction="in"/>
    <arg type="as" direction="in"/><arg type="u" direction="out"/>
    <arg type="(ia{{sv}}av)" direction="out"/></method>
  <method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
  <method name="Event"><arg type="i" direction="in"/><arg type="s" direction="in"/>
    <arg type="v" direction="in"/><arg type="u" direction="in"/></method>
</interface></node>''').interfaces[0]


def main():
    directory = Path(sys.argv[1])
    x11 = StartupWindows(os.environ['DISPLAY'], os.environ['XAUTHORITY'])
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    loop = GLib.MainLoop()
    window = x11.create('Registrar Menu Probe')
    actions = []
    generation = 1
    request = directory/'request.json'
    response = directory/'response.json'
    labels = {'/Menu': 'Original action', '/Replacement': 'Replacement action'}

    def registrar(method, signature, values):
        return bus.call_sync(REGISTRAR, REGISTRAR_PATH, REGISTRAR, method, GLib.Variant(signature, values),
                             None, Gio.DBusCallFlags.NO_AUTO_START, 3500, None).unpack()

    def serve(_bus, _sender, path, _interface, method, parameters, invocation):
        if method == 'GetLayout':
            leaf = GLib.Variant('(ia{sv}av)', (1, {'label': GLib.Variant('s', labels[path])}, []))
            result = GLib.Variant('(u(ia{sv}av))', (1, (0, {}, [leaf])))
        elif method == 'AboutToShow':
            result = GLib.Variant('(b)', (False,))
        else:
            identity, event, *_ = parameters.unpack()
            if identity == 1 and event == 'clicked':
                actions.append([path, generation])
                (directory/'actions.json').write_text(json.dumps(actions))
            result = GLib.Variant('()', ())
        invocation.return_value(result)

    for path in labels:
        bus.register_object(path, INTERFACE, serve)

    # Older toolkits can register before their X11 window is mapped.
    registrar('RegisterWindow', '(uo)', (window, '/Menu'))
    x11.map(window)

    def poll():
        nonlocal generation
        if not request.is_file():
            return True
        instruction = json.loads(request.read_text())
        request.unlink()
        operation = instruction['operation']
        result = dict(id=instruction['id'])
        try:
            if operation == 'unregister':
                registrar('UnregisterWindow', '(u)', (window,))
            elif operation == 'register':
                registrar('RegisterWindow', '(uo)', (window, instruction['path']))
            elif operation == 'recreate':
                x11.destroy(window)
                x11.recreate(window, width=300, height=200, background=0x226699)
                generation += 1
                x11.x.XStoreName(x11.display, window, b'Recreated Registrar Menu Probe')
                x11.map(window)
            elif operation == 'disconnect':
                bus.close_sync(None)
            else:
                raise ValueError(operation)
        except (GLib.Error, ValueError) as error:
            result['error'] = str(error)
        temporary = response.with_suffix('.tmp')
        temporary.write_text(json.dumps(result))
        temporary.replace(response)
        return True

    GLib.timeout_add(25, poll)
    loop.run()


if __name__ == '__main__':
    main()
