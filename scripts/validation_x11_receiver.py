"""Place the existing GTK URI destination across the boundary of a private Dock."""
from contextlib import ExitStack
import ctypes as C
import json
import os
from pathlib import Path
import subprocess
import sys


def run_receiver(x, y):
    from gtk_probe import Probe, Gtk, GLib, gi

    gi.require_version('GdkX11', '3.0')
    from gi.repository import GdkX11

    class Receiver(Probe):
        def activate_probe(self, _app):
            self.window = Gtk.Window(type=Gtk.WindowType.POPUP, title='X11 background URI receiver')
            self.window.set_application(self)
            self.window.set_accept_focus(False)
            self.window.set_decorated(False)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            self.window.add(box)
            self.setup_file_drag(box)
            self.file_drag_source.set_no_show_all(True)
            self.file_drop_target.set_size_request(160, 200)
            self.window.move(x - 80, y - 184)
            self.window.show_all()
            GLib.idle_add(self.record)

        def recorded_state(self):
            widget = self.file_drop_target
            allocation = widget.get_allocation()
            _, left, top = widget.get_window().get_origin()
            window = self.window.get_window()
            assert isinstance(window, GdkX11.X11Window)
            return dict(xid=window.get_xid(), box=[left, top, allocation.width, allocation.height],
                        active=self.file_drop_active, drops=self.file_drops, data=self.file_drop_data)

    return Receiver().run(sys.argv[:1])


def root_child(observer, point):
    """Return the actual X server root child at the point without moving the pointer."""
    translate = observer.x.XTranslateCoordinates
    translate.argtypes = [C.c_void_p, C.c_ulong, C.c_ulong, C.c_int, C.c_int,
                          C.POINTER(C.c_int), C.POINTER(C.c_int), C.POINTER(C.c_ulong)]
    x, y, child = C.c_int(), C.c_int(), C.c_ulong()
    assert translate(observer.display, observer.root, observer.root, *point, C.byref(x), C.byref(y), C.byref(child))
    return child.value


class BackgroundReceiver:
    def __init__(self, resources, desk, home, product):
        self.stack = resources.enter_context(ExitStack())
        self.desk, self.home, self.product = desk, home, product
        self.path = desk.run/'x11-background.json'

    def start(self, observer, center):
        from validation import owned_process, wait

        session = self.desk.session
        assert self.desk.state()['outputs'][0]['scale'] == 1
        compat = self.product/'.local/compat/usr/lib'
        lib = compat/'x86_64-linux-gnu'
        env = dict(HOME=str(self.home), PATH='/usr/bin:/bin', LANG='C.UTF-8',
                   DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'],
                   DBUS_SESSION_BUS_ADDRESS=session['dbus_address'], XDG_RUNTIME_DIR=session['runtime'],
                   GDK_BACKEND='x11', GTK_IM_MODULE='gtk-im-context-simple', GDK_SCALE='1',
                   PYTHONPATH=os.pathsep.join(map(str, (self.product/'tests/clients', compat/'python3/dist-packages'))),
                   LD_LIBRARY_PATH=str(lib), GI_TYPELIB_PATH=str(lib/'girepository-1.0'),
                   LUMA_GTK_STATE_LOG=str(self.path))
        with self.path.with_suffix('.log').open('xb') as log:
            self.process = self.stack.enter_context(owned_process(
                ['/usr/bin/python3', '-B', __file__, *map(str, center)], env=env,
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT))

        def mapped():
            assert self.process.poll() is None, 'private URI receiver exited'
            if self.path.exists():
                xid = self.read()['xid']
                return next((w for w in self.desk.state()['windows'] if w['x11_id'] == xid
                             and (w.get('x11_owner') or {}).get('pid') == self.process.pid
                             and w['role'] == 'popup' and w['visible'] and w['buffer']), None)

        window = wait(mapped, 'mapped private GTK X11 URI destination')
        self.window_id, self.center = window['id'], center
        x, y, width, height = self.read()['box']
        self.exposed = (x + 20, y + 20)
        assert x <= center[0] < x + width and y <= center[1] < y + height
        assert root_child(observer, center) == window['x11_id']
        assert root_child(observer, self.exposed) == window['x11_id']
        self.check_empty()

    def read(self):
        assert self.process.poll() is None, 'private URI receiver exited'
        return json.loads(self.path.read_text())

    def check_empty(self):
        state = self.read()
        assert state['drops'] == 0 and not state['data'], 'files reached the X11 window behind the Dock'

    def close(self):
        from validation import wait

        self.stack.close()
        wait(lambda: all(w['id'] != self.window_id for w in self.desk.state()['windows']),
             'the independent X11 receiver left the session')


if __name__ == '__main__':
    sys.exit(run_receiver(int(sys.argv[1]), int(sys.argv[2])))
