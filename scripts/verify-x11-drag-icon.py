#!/usr/bin/env python3
"""Exercise transient DND windows and XID reuse on a private XWayland server."""
import argparse
from contextlib import closing
import ctypes as C
import json
import os
from pathlib import Path
import runpy
import tempfile

from control_client import ControlClient
from validation import DesktopTarget, source_digests, verification_root, wait
from validation_remote import RemoteInput
from xdnd_order import XdndOrder

ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
DRIVERS = ('scripts/verify-x11-drag-icon.py', 'scripts/xdnd_order.py', 'scripts/x11_test_client.py',
           'scripts/validation.py', 'scripts/validation_remote.py', 'scripts/verify-session-profile.py',
           'scripts/control_client.py')
BUTTONS = (1 << 2) | (1 << 3)
STRUCTURE = 1 << 17
MAP, UNMAP, DESTROY = 19, 18, 17


class IconClient(XdndOrder):
    """Xlib receives events. XCB permits a new window with exactly the retired XID."""

    def __init__(self, session, fallback_types):
        assert session['xwayland_display'] and session['xwayland_display'] != session['display']
        super().__init__(session)
        bridge = C.CDLL('libX11-xcb.so.1')
        bridge.XGetXCBConnection.argtypes = [C.c_void_p]
        bridge.XGetXCBConnection.restype = C.c_void_p
        self.conn = bridge.XGetXCBConnection(self.display)
        assert self.conn
        self.xcb = C.CDLL('libxcb.so.1')
        u8, u16, i16, u32 = C.c_uint8, C.c_uint16, C.c_int16, C.c_uint32
        for name, args in {
            'generate_id': [], 'grab_server': [], 'ungrab_server': [], 'flush': [],
            'create_window': [u8, u32, u32, i16, i16, u16, u16, u16, u16, u32, u32, C.c_void_p],
            'change_property': [u8, u32, u32, u32, u8, u32, C.c_void_p],
            'map_window': [u32], 'unmap_window': [u32], 'destroy_window': [u32],
        }.items():
            func = getattr(self.xcb, 'xcb_'+name)
            func.argtypes = [C.c_void_p, *args]
            func.restype = C.c_int if name == 'flush' else u32
        def atom(name):
            return self.x.XInternAtom(self.display, name.encode(), 0)

        self.kind = atom('_NET_WM_WINDOW_TYPE')
        dnd = atom('_NET_WM_WINDOW_TYPE_DND')
        popup = atom('_NET_WM_WINDOW_TYPE_POPUP_MENU')
        self.drag = [atom('_LUMA_PRIVATE_ICON'), dnd] if fallback_types else [dnd]
        self.menu = [popup, dnd] if fallback_types else [popup]

    def popup(self, xid, anchor, point, types, *, mapped=True):
        # BackPixel, OverrideRedirect, EventMask. Neither window sets its own input shape.
        values = (C.c_uint32*3)(0xB34264, 1, BUTTONS | STRUCTURE)
        self.xcb.xcb_create_window(self.conn, 0, xid, self.root, point[0]-40, point[1]-30,
                                   80, 60, 0, 1, 0, (1 << 1) | (1 << 9) | (1 << 11), values)
        self.xcb.xcb_change_property(self.conn, 0, xid, self.kind, 4, 32, len(types),
                                     (C.c_uint32*len(types))(*types))  # ATOM
        self.xcb.xcb_change_property(self.conn, 0, xid, 68, 33, 32, 1,
                                     C.byref(C.c_uint32(anchor)))  # WM_TRANSIENT_FOR, WINDOW
        if mapped:
            self.xcb.xcb_map_window(self.conn, xid)

    def sync(self):
        assert self.xcb.xcb_flush(self.conn) > 0
        self.x.XSync(self.display, 0)

    def retire(self, xid, anchor, point, mode):
        # Only the private nested server. Queue the complete sequence (including
        # ungrab) before flushing. No round trips, sleeps or input inside it.
        self.xcb.xcb_grab_server(self.conn)
        try:
            self.xcb.xcb_map_window(self.conn, xid)
            self.xcb.xcb_destroy_window(self.conn, xid)
            if mode != 'destroy':
                self.popup(xid, anchor, point, self.menu, mapped=mode == 'reuse')
        finally:
            self.xcb.xcb_ungrab_server(self.conn)
            self.sync()
        return [e.type for e in self.events() if e.type in (MAP, UNMAP, DESTROY) and e.key.window == xid]


def exercise(desk, client, result, args):
    def window(xid):
        return next((w for w in desk.state()['windows'] if w.get('x11_id') == xid), None)

    def admitted(xid):
        w = window(xid)
        if w and w['visible'] and w['mapped'] and w['buffer'] and w.get('x11_owner'):
            assert w['x11_owner']['pid'] == os.getpid()
            return w

    def summary(w):
        if w:
            return {k: w.get(k) for k in ('id', 'x11_id', 'role', 'visible', 'mapped', 'x11_owner', 'title')}

    def click(expected, point):
        desk.send('mousemove', point[0]-4, point[1], 'mousemove', *point)
        pointer = wait(lambda: p if (p := client.pointer()) and p['xy'] == point else None,
                       'private XWayland pointer at test point')
        edges = []

        def delivered():
            for event in client.events():
                if event.type in (4, 5):
                    key = event.key
                    assert not key.send_event
                    edges.append((event.type, key.window, key.keycode, key.x_root, key.y_root))
            return len(edges) >= 2

        desk.send('click', 1)
        wait(delivered, 'real X11 button pair')
        assert edges == [(kind, expected, 1, *point) for kind in (4, 5)], edges
        assert not client.pointer()['mask'] & 0x1f00
        return dict(child=pointer['child'], edges=edges)

    assert desk.state()['outputs'][0]['scale'] == 1
    anchor = client.create('DND control', size=(360, 240))
    client.x.XSelectInput(client.display, anchor, BUTTONS)
    client.map(anchor)
    witness = wait(lambda: admitted(anchor), 'owner-verified ordinary X11 window')
    result['initial'] = summary(witness)
    point = [witness['x']+180, witness['y']+120]
    result['baseline'] = click(anchor, point)

    def unchanged():
        current = window(anchor)
        assert (current and current['visible'] and current['mapped'] and current['buffer']
                and current['id'] == witness['id'] and current['x11_owner'] == witness['x11_owner']), summary(current)
        return summary(current)

    result.update(dnd_types=client.drag, popup_types=client.menu)
    for index in range(args.repeat):
        xid = client.xcb.xcb_generate_id(client.conn)
        assert xid not in (0, 0xFFFFFFFF)
        row = dict(xid=xid, iteration=index + 1)
        result['checks'].append(row)
        try:
            client.popup(xid, anchor, point, client.drag)
            client.sync()
            icon = wait(lambda: admitted(xid), 'visible DND icon')
            row['icon'] = summary(icon)
            assert icon['role'] == 'popup'
            wait(lambda: client.input_shape_rectangle_count(xid) == 0, 'empty DND input shape')
            row['icon_shape'] = client.input_shape_rectangle_count(xid)
            assert row['icon_shape'] == 0
            row['through'] = click(anchor, point)
            client.xcb.xcb_unmap_window(client.conn, xid)
            client.sync()
            wait(lambda: window(xid) is None, 'first DND unmap')
            list(client.events())
            row['lifecycle'] = client.retire(xid, anchor, point, args.mode)
            expected = [MAP, UNMAP, DESTROY] + ([MAP] if args.mode == 'reuse' else [])
            assert row['lifecycle'][:len(expected)] == expected, row
            # Wait for the XWM to consume an ordinary event after the old MapNotify.
            title = f'DND control {index+1}'
            client.x.XStoreName(client.display, anchor, title.encode())
            client.sync()
            wait(lambda: (w := window(anchor)) and w['title'] == title, 'post-retirement XWM title')
            row['after'] = unchanged()
            if args.mode != 'destroy':
                # Both modes recreate the XID inside the retirement batch. Only the
                # first MapWindow is deferred to isolate old XWM reparent requests.
                row['shape_after_retirement'] = client.input_shape_rectangle_count(xid)
                if args.mode == 'reuse-deferred':
                    client.xcb.xcb_map_window(client.conn, xid)
                    client.sync()
                row['extra_unmaps'] = row['lifecycle'][len(expected):].count(UNMAP)

                def replacement_ready():
                    row['extra_unmaps'] += sum(e.type == UNMAP and e.key.window == xid for e in client.events())
                    row['last_popup'] = summary(window(xid))
                    assert not row['extra_unmaps'], 'replacement unmapped without a client request'
                    return admitted(xid)

                replacement = wait(replacement_ready, 'replacement popup admitted')
                row['replacement'] = summary(replacement)
                assert replacement['id'] != icon['id'] and replacement['role'] == 'popup'
                row['replacement_shape'] = client.input_shape_rectangle_count(xid)
                assert min(row['shape_after_retirement'], row['replacement_shape']) > 0, (
                    'a stale DND operation cleared the new popup')
                row['direct'] = click(xid, point)
                client.destroy(xid)
            wait(lambda: window(xid) is None, 'retired XID withdrawn')
            row['normal'] = click(anchor, point)
            row['final'] = unchanged()
        finally:
            row['observed'] = summary(window(anchor))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('destroy', 'reuse', 'reuse-deferred'), required=True)
    parser.add_argument('--fallback-types', action='store_true',
                        help='declare private/DND and POPUP_MENU/DND lists in preference order')
    parser.add_argument('--repeat', type=int, default=3)
    parser.add_argument('--profile', choices=('debug', 'release'), default='release')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error('--repeat must be positive')
    target = DesktopTarget(HELPERS, args.installed_bundle)
    base = Path(tempfile.mkdtemp(prefix='x11-drag-icon-', dir=verification_root(ROOT)))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)

    def hashes():
        return source_digests(ROOT, target.root, drivers=DRIVERS,
                              runtime=('crates/luma-compositor/src/xwayland.rs', 'dependencies/smithay/source.json'))

    result = dict(passed=False, mode=args.mode, fallback_types=args.fallback_types,
                  remote=args.remote_input, checks=[], sources=hashes())
    try:
        with target.launch(run, home, base/'profile', demo=False, remote=args.remote_input,
                           extra_args=['--profile', args.profile, '--with-xwayland']) as (proc, session):
            assert session['host_backend'] == 'x11' and session['session_pid'] == proc.pid
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as ctl, closing(IconClient(session, args.fallback_types)) as client:
                device = RemoteInput(session, run, ctl) if args.remote_input else None
                try:
                    exercise(HELPERS['Desktop'](run, session, ctl, device), client, result, args)
                finally:
                    if device:
                        device.close(ctl)
        assert proc.returncode == 0
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        try:
            log = run/'compositor.log'
            if log.exists():
                result['xwm_errors'] = [line[-350:] for line in log.read_text(errors='replace').splitlines()
                                        if 'AsynchronousXError' in line or ('SHAPE' in line and 'Window' in line)]
            target.check_seal(result)
            result['sources_unchanged'] = hashes() == result['sources']
            assert result['sources_unchanged']
            if result['passed']:
                assert not result.get('xwm_errors'), result['xwm_errors']
        except Exception:
            result['passed'] = False
            raise
        finally:
            (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
