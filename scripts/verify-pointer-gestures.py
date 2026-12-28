#!/usr/bin/env python3
"""Replay semantic host events through an isolated Wayland nested Luma and a real client."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
from xml.etree import ElementTree

from application_model import install_fixture_entry, process_start
from control_client import ControlClient
from display_lease import DisplayLease, cleanup_xserver_paths, snapshot_xserver_paths, wait_xserver
from profile_record import write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, record_bundle_seal, wait
from validation_dock import activate_window, activate_window_menu
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
SYSROOT = ROOT/'.local/sysroot/usr'
BROWSER_PINCH_PAGE = ROOT/'tests/clients/chromium-pinch.html'
BROWSER_PINCH_DESKTOP = 'org.luma.BrowserPinchProbe.desktop'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_probe(run):
    upstream = next((ROOT/'.local/cargo/registry/src').glob('*/wayland-protocols-0.32.13/protocols'))
    protocols = {
        'xdg-shell': upstream/'stable/xdg-shell/xdg-shell.xml',
        'pointer-gestures': upstream/'unstable/pointer-gestures/pointer-gestures-unstable-v1.xml',
    }
    sources = []
    for name, specification in protocols.items():
        for mode, ending in [('client-header', '-client.h'), ('private-code', '.c')]:
            output = run/(name+ending)
            subprocess.run([SYSROOT/'bin/wayland-scanner', mode, specification, output], check=True)
            if ending == '.c':
                sources.append(output)
    protocol = next((ROOT/'.local/cargo/registry/src').glob('*/wayland-client-0.31.15/wayland.xml'))
    core = run/'wayland.xml'
    source = ElementTree.parse(protocol)
    # The Debian scanner predates these documentation-only attributes.
    for node in source.iter():
        for attribute in ('frozen', 'deprecated-since'):
            node.attrib.pop(attribute, None)
    source.write(core, encoding='utf-8', xml_declaration=True)
    for mode, output in (('client-header', run/'wayland-client-protocol.h'), ('private-code', run/'wayland.c')):
        subprocess.run([SYSROOT/'bin/wayland-scanner', mode, core, output], check=True)
    sources.append(run/'wayland.c')
    probe = run/'gesture-probe'
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I'+str(run),
                    '-I'+str(SYSROOT/'include'), ROOT/'tests/clients/pointer_gestures.c',
                    *sources, '-l:libwayland-client.so.0', '-o', probe], check=True)
    return probe


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    if process.stdin:
        process.stdin.close()


def launch(stack, log, executable, env, *, stdin=False, pass_fds=()):
    with log.open('xb') as stream:
        process = subprocess.Popen(executable, env=env, stdout=stream, stderr=subprocess.STDOUT,
                                   stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                                   pass_fds=pass_fds)
    stack.callback(stop, process)
    return process


def environment(runtime):
    token = secrets.token_urlsafe(32)
    (runtime/'control.token').touch(mode=0o600)
    (runtime/'control.token').write_text(token)
    clean = {key: value for key, value in os.environ.items() if not key.startswith('LUMA_')
             and key not in ('DISPLAY', 'WAYLAND_DISPLAY', 'WAYLAND_SOCKET', 'WINIT_UNIX_BACKEND',
                             'DBUS_SESSION_BUS_ADDRESS', 'SESSION_MANAGER')}
    return dict(clean, XDG_RUNTIME_DIR=str(runtime), XDG_CONFIG_HOME=str(runtime/'config'),
                XDG_DATA_HOME=str(runtime/'data'), XDG_CACHE_HOME=str(runtime/'cache'),
                XDG_STATE_HOME=str(runtime/'state'), LUMA_CONTROL_TOKEN=token,
                LUMA_APPLICATION_WORKER_PID=str(os.getpid()),
                LUMA_APPLICATION_WORKER_CAPABILITY=secrets.token_hex(32), LIBGL_ALWAYS_SOFTWARE='1', RUST_LOG='info',
                LD_LIBRARY_PATH=str(SYSROOT/'lib/x86_64-linux-gnu'))


def ready(process, log):
    def socket_name():
        if process.poll() is not None:
            raise AssertionError(f'{log.name} exited with {process.returncode}')
        return next((line.split()[1] for line in log.read_text().splitlines()
                     if line.startswith('LUMA_READY ')), None)
    return wait(socket_name, 'LUMA_READY in '+log.name)


def exercise_scroll(send, log, control, record, interleaved_checks):
    def events():
        return [row for row in log.read_text().splitlines() if row.startswith('axis ')]

    def frame(source, horizontal, vertical, *expected):
        prior = len(events())
        send('scroll', source=source, horizontal=horizontal, vertical=vertical)
        received = wait(lambda: rows if (rows := events()[prior:]) and rows[-1] == 'axis frame' else None,
                        'the real Wayland probe receives a complete scroll frame')
        if expected:
            assert sorted(received) == sorted((*expected, 'axis frame')), received
        return received

    wheel_h = dict(value=3.75, ticks=30, inverted=True)
    wheel_v = dict(value=-9.375, ticks=-75)
    frame('wheel', wheel_h, wheel_v, 'axis source 0', 'axis ticks 1 30', 'axis ticks 0 -75',
          'axis direction 1 1', 'axis direction 0 0', 'axis value 1 3.750', 'axis value 0 -9.375')
    record('high-resolution wheel keeps both logical values, signed ticks and host directions')

    horizontal = dict(value=4, inverted=True)
    vertical = dict(value=-2.5)
    frame('finger', horizontal, vertical, 'axis source 1',
          'axis direction 1 1', 'axis direction 0 0', 'axis value 1 4.000', 'axis value 0 -2.500')
    reply = control.request('set_reverse_scrolling', reversed=True)
    assert reply['status'] == 'accepted'
    frame('finger', horizontal, dict(stop=True), 'axis source 1', 'axis stop 0',
          'axis direction 1 1', 'axis value 1 4.000')
    frame('finger', horizontal, vertical, 'axis source 1',
          'axis direction 1 1', 'axis direction 0 1', 'axis value 1 4.000', 'axis value 0 2.500')
    frame('finger', dict(stop=True), dict(stop=True), 'axis source 1', 'axis stop 1', 'axis stop 0')
    frame('finger', horizontal, vertical, 'axis source 1',
          'axis direction 1 0', 'axis direction 0 1', 'axis value 1 -4.000', 'axis value 0 2.500')
    frame('finger', dict(stop=True), dict(stop=True), 'axis source 1', 'axis stop 1', 'axis stop 0')
    record('a running two-axis finger scroll changes preference only at each axis stop')

    frame('wheel_tilt', wheel_h, wheel_v, 'axis source 3', 'axis ticks 1 -30', 'axis ticks 0 75',
          'axis direction 1 0', 'axis direction 0 1', 'axis value 1 -3.750', 'axis value 0 9.375')
    frame('continuous', horizontal, {}, 'axis source 2', 'axis direction 1 0', 'axis value 1 -4.000')
    frame('continuous', dict(stop=True), {}, 'axis source 2', 'axis stop 1')
    record('reverse scrolling composes with host inversion and keeps wheel tilt and continuous sources')

    unchanged = ('axis source 1', 'axis direction 1 1', 'axis direction 0 0',
                 'axis value 1 4.000', 'axis value 0 -2.500')
    reversed_frame = ('axis source 1', 'axis direction 1 0', 'axis direction 0 1',
                      'axis value 1 -4.000', 'axis value 0 2.500')
    for source in ('wheel', 'continuous'):
        assert control.request('set_reverse_scrolling', reversed=False)['status'] == 'accepted'
        frame('finger', horizontal, vertical, *unchanged)
        assert control.request('set_reverse_scrolling', reversed=True)['status'] == 'accepted'
        if source == 'wheel':
            independent = frame('wheel', wheel_h, wheel_v, 'axis source 0',
                                'axis ticks 1 -30', 'axis ticks 0 75', 'axis direction 1 0', 'axis direction 0 1',
                                'axis value 1 -3.750', 'axis value 0 9.375')
        else:
            independent = frame('continuous', horizontal, vertical, 'axis source 2',
                                'axis direction 1 0', 'axis direction 0 1', 'axis value 1 -4.000', 'axis value 0 2.500')
            frame('continuous', dict(stop=True), dict(stop=True), 'axis source 2', 'axis stop 1', 'axis stop 0')
        continued = frame('finger', horizontal, vertical)
        frame('finger', dict(stop=True), dict(stop=True), 'axis source 1', 'axis stop 1', 'axis stop 0')
        restarted = frame('finger', horizontal, vertical, *reversed_frame)
        frame('finger', dict(stop=True), dict(stop=True), 'axis source 1', 'axis stop 1', 'axis stop 0')
        expected = [*unchanged, 'axis frame']
        passed = sorted(continued) == sorted(expected)
        interleaved_checks.append(dict(source=source, expected=expected, continued=continued,
                                       independent=independent, restarted=restarted, passed=passed))
        if passed:
            record(f'{source} uses the new preference while the held finger axes retain their original direction')


def exercise_touch(send, clients, host_target, switch_desktop, record):
    (first, first_log), (second, second_log) = clients
    offset = host_target['geometry_offset']
    # Scale restoration can place the older window on either side. Pick
    # exposed client pixels for both windows before changing their stacking.
    def exposed(window, other, dx, dy):
        offset = window['geometry_offset']
        for x in (dx, window['width']-dx):
            for y in (dy, window['height']-dy):
                if not (other['x'] <= window['x']+x < other['x']+other['width']
                        and other['y'] <= window['y']+y < other['y']+other['height']):
                    return x + offset['x'], y + offset['y']
        raise AssertionError('no exposed client corner at the requested inset')

    first_point = exposed(first, second, 10, 12)
    second_point = exposed(second, first, 35, 60)
    next_point = exposed(second, first, 20, 52)

    def contact(operation, window, ident, x, y):
        # Translate window-local coordinates through the outer Wayland surface.
        surface_x = window['x']-window['geometry_offset']['x']+x
        surface_y = window['y']-window['geometry_offset']['y']+y
        send(operation, id=ident, x=host_target['x']-offset['x']+surface_x,
             y=host_target['y']-offset['y']+surface_y)

    def events(log):
        return [line for line in log.read_text().splitlines() if line.startswith('touch ')]

    def after(log, start, expected):
        return wait(lambda: lines if expected in (lines := events(log)[start:]) else None,
                    f'{log.name} receives {expected}')

    contact('touch_down', second, 7, 100.25, 205.5)
    after(second_log, 0, 'touch down 7 100.250 205.500')
    contact('touch_motion', second, 7, 112.5, 210.25)
    after(second_log, 0, 'touch motion 7 112.500 210.250')
    contact('touch_down', first, 8, *first_point)
    first_x = first['x']-first['geometry_offset']['x']+first_point[0]
    first_y = first['y']-first['geometry_offset']['y']+first_point[1]
    second_x = second['x']-second['geometry_offset']['x']
    second_y = second['y']-second['geometry_offset']['y']
    after(second_log, 0, f'touch down 8 {first_x-second_x:.3f} {first_y-second_y:.3f}')
    send('touch_up', id=8)
    send('touch_up', id=7)
    after(second_log, 0, 'touch up 7')
    wait(lambda: events(second_log)[-2:] == ['touch up 7', 'touch frame'], 'up completes its Wayland frame')
    assert not events(first_log)
    record('direct two-finger input keeps exact surface coordinates and the original implicit target')

    start = len(events(second_log))
    contact('touch_down', second, 7, 110, 200)
    contact('touch_down', second, 8, 130, 210)
    wait(lambda: events(second_log)[start:].count('touch frame') == 2, 'both active contacts were already framed')
    send('touch_cancel')
    after(second_log, start, 'touch cancel')
    end = len(events(second_log))
    contact('touch_down', first, 7, *first_point)
    after(first_log, 0, f'touch down 7 {first_point[0]:.3f} {first_point[1]:.3f}')
    send('touch_up', id=7)
    after(first_log, 0, 'touch up 7')
    assert events(second_log)[start:].count('touch cancel') == 1 and len(events(second_log)) == end
    record('native Wayland cancel closes all framed contacts once and allows a fresh target to reuse an ID')

    start = len(events(second_log))
    # The first window was raised by the previous touch. Use the exposed edge.
    contact('touch_down', second, 9, *second_point)
    after(second_log, start, f'touch down 9 {second_point[0]:.3f} {second_point[1]:.3f}')
    switch_desktop('2')
    after(second_log, start, 'touch cancel')
    contact('touch_motion', second, 9, 375, 195)
    send('touch_up', id=9)
    switch_desktop('1')
    end = len(events(second_log))
    contact('touch_down', second, 9, *next_point)
    after(second_log, end, f'touch down 9 {next_point[0]:.3f} {next_point[1]:.3f}')
    assert end == start+3, events(second_log)[start:end]
    record('workspace change cancels the original stream and discards the still-physical release')

    send('focus_clear')
    after(second_log, end, 'touch cancel')
    contact('touch_motion', second, 9, 385, 200)
    send('touch_up', id=9)
    start = len(events(first_log))
    contact('touch_down', first, 9, *first_point)
    after(first_log, start, f'touch down 9 {first_point[0]:.3f} {first_point[1]:.3f}')
    send('touch_up', id=9)
    after(first_log, start, 'touch up 9')
    assert events(second_log)[end:] == [f'touch down 9 {next_point[0]:.3f} {next_point[1]:.3f}', 'touch frame', 'touch cancel']
    record('host keyboard focus loss sends cancellation and the next stream starts cleanly')


def exercise_modal_touch(send, move, keyboard, host, control, session, run, stack, result, record):
    from gtk3_runtime import apply as apply_gtk3

    log = run/'gtk-modal-touch.log'
    status = run/'gtk-modal-touch.json'
    compat = ROOT/'.local/compat/usr'
    env = dict(os.environ, XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'],
               DBUS_SESSION_BUS_ADDRESS=session['dbus_address'], WAYLAND_DEBUG='client',
               GDK_BACKEND='wayland', GTK_IM_MODULE='gtk-im-context-simple',
               XDG_CONFIG_HOME=str(run/'gtk-modal-config'), XDG_CACHE_HOME=str(run/'gtk-modal-cache'),
               XDG_DATA_HOME=str(run/'gtk-modal-data'), XDG_STATE_HOME=str(run/'gtk-modal-state'),
               PYTHONPATH=str(compat/'lib/python3/dist-packages'),
               GI_TYPELIB_PATH=str(compat/'lib/x86_64-linux-gnu/girepository-1.0'),
               LD_LIBRARY_PATH=str(compat/'lib/x86_64-linux-gnu'),
               LUMA_GTK_TITLE='Luma GTK Modal', LUMA_GTK_STATE_LOG=str(status),
               LUMA_GTK_GEOMETRY_LOG=str(run/'gtk-modal-touch-geometry.json'))
    for key in ('DISPLAY', 'WAYLAND_SOCKET', 'LUMA_CONTROL_TOKEN'):
        env.pop(key, None)
    apply_gtk3(env, session.get('gtk3_runtime'))
    fixture = launch(stack, log, ['/usr/bin/python3', ROOT/'tests/clients/gtk_modal_probe.py'], env, stdin=True)

    def window(title):
        return next((w for w in control.state()['state']['windows'] if w['title'] == title
                     and w['visible'] and w['buffer']), None)

    sequence = 0

    def command(operation, **fields):
        nonlocal sequence
        sequence += 1
        request = dict(op=operation, sequence=sequence, **fields)
        fixture.stdin.write((json.dumps(request)+'\n').encode())
        fixture.stdin.flush()
        wait(lambda: status.exists() and json.loads(status.read_text())['sequence'] == sequence,
             'the GTK fixture handles '+operation)

    def events(suffix):
        return [line for line in log.read_text().splitlines() if 'wl_touch@' in line and suffix in line]

    def observed(check, description):
        try:
            return bool(wait(check, description, 2))
        except AssertionError:
            return False

    def exposed(window):
        for dx in (28, window['width']-28, window['width']/2):
            for dy in (90, window['height']-34):
                point = window['x']+dx, window['y']+dy
                move(*point)
                if observed(lambda: control.request('metrics')['pointer_window'] == window['id'],
                            'pointer is over an exposed part of the requested GTK window'):
                    return point
        raise AssertionError('No exposed part of '+window['title'])

    def down(ident, point):
        offset = host['geometry_offset']
        send('touch_down', id=ident, x=host['x']-offset['x']+point[0], y=host['y']-offset['y']+point[1])

    parent_title, dialog_title, other_title = 'Luma GTK Modal', 'Luma GTK Modal Dialog', 'Luma GTK Independent'
    try:
        wait(lambda: window(parent_title) and status.exists(), 'GTK parent maps')
        command('prepare_parent')
        command('open')
        dialog = wait(lambda: window(dialog_title) if window(parent_title)['blocked_by'] else None,
                      'the GTK dialog blocks its original parent')
        other = wait(lambda: window(other_title), 'the other GTK root maps')
        assert other['blocked_by'] is None
        other_point = exposed(other)
        up = len(events('.up('))
        down(71, other_point)
        send('touch_up', id=71)
        wait(lambda: window(other_title)['active'] and len(events('.up(')) > up,
             'touch can still focus and reach the independent GTK window')

        parent_point = exposed(window(parent_title))
        counts = [len(events(suffix)) for suffix in ('.down(', '.up(')]
        down(72, parent_point)
        send('touch_up', id=72)
        redirected = observed(lambda: window(dialog_title)['active'], 'a blocked parent tap raises the dialog')
        assert [len(events(suffix)) for suffix in ('.down(', '.up(')] == counts
        result['modal_touch'] = dict(redirected=redirected, blocked_parent_received_touch=False)
        if redirected:
            keyboard('type', '--clearmodifiers', 'modal-focus')
            wait(lambda: json.loads(status.read_text())['dialog_text'] == 'modal-focus',
                 'keyboard input reaches the newly focused GTK dialog')
            record('a blocked GTK parent tap focuses only its dialog and sends no touch to either one')

        command('modal', enabled=False)
        wait(lambda: window(parent_title)['blocked_by'] is None, 'the parent can receive touch again')
        parent_point = exposed(window(parent_title))
        down(73, parent_point)
        wait(lambda: len(events('.down(')) == counts[0]+1 and window(parent_title)['active'],
             'the GTK parent receives and holds a native touch')
        cancels, up = len(events('.cancel(')), len(events('.up('))
        command('modal', enabled=True)
        wait(lambda: window(dialog_title)['active'], 'modal enable focuses the actual GTK dialog')
        canceled = observed(lambda: len(events('.cancel(')) == cancels+1,
                            'the held parent receives cancellation before a subsequent touch event')
        send('touch_up', id=73)
        wait(lambda: len(events('.cancel(')) == cancels+1, 'the original GTK touch is canceled')
        assert len(events('.up(')) == up
        result['modal_touch']['canceled_before_lift'] = canceled
        if canceled:
            record('a new GTK modal cancels the held parent touch before the next touchscreen event')

        down(74, exposed(window(dialog_title)))
        send('touch_up', id=74)
        wait(lambda: len(events('.down(')) == counts[0]+2 and len(events('.up(')) == up+1,
             'a fresh contact reaches the modal normally')
        assert window(dialog_title)['id'] == dialog['id']
        command('close')
        wait(lambda: not window(dialog_title) and window(parent_title)['active'],
             'closing the dialog restores its original GTK parent')
        down(75, exposed(window(parent_title)))
        send('touch_up', id=75)
        wait(lambda: len(events('.down(')) == counts[0]+3 and len(events('.up(')) == up+2,
             'the restored parent receives a fresh touch')
        assert redirected and canceled, result['modal_touch']
        record('fresh touches reach the dialog after cancellation and its parent after close')
    finally:
        stop(fixture)


def exercise_caption_touch(send, move, keyboard, host, control, session, result, record, *, dual=False, legacy=False):
    display, authority = session['xwayland_display'], session['xwayland_authority']
    env = dict(os.environ, DISPLAY=display, XAUTHORITY=authority)
    client = X11Windows(display, authority)
    xid = client.create('Luma Touch Caption Probe')

    def decoration(mask):
        subprocess.run(['xprop', '-id', str(xid), '-f', '_MOTIF_WM_HINTS', '32c', '-set',
                        '_MOTIF_WM_HINTS', f'2, 0, {mask}, 0, 0'], env=env, check=True, timeout=5)

    def current():
        return next((w for w in control.state()['state']['windows'] if w.get('x11_id') == xid), None)

    outputs = control.state()['state']['outputs']
    if dual:
        assert [output['scale'] for output in outputs] == [1, 1.5]
        assert all(output['y'] == 0 and output['rotation'] == 0 for output in outputs)

    def pixel(point):
        x, y = point
        origin = 0
        for output in outputs:
            if output['x'] <= x < output['x']+output['width']:
                scale = output['scale']
                return origin+(x-output['x'])*scale, y*scale
            origin += output['physical_width']
        raise AssertionError(f'Point {point} outside the touch fixture outputs')

    def contact(operation, ident, point):
        offset = host['geometry_offset']
        x, y = pixel(point)
        send(operation, id=ident, x=host['x']-offset['x']+x, y=host['y']-offset['y']+y)

    def tap(ident, point):
        contact('touch_down', ident, point)
        send('touch_up', id=ident)

    def button(window, name):
        if legacy:
            offset = window['width'] - {'close': 15, 'minimize': 75, 'green': 45}[name]
        else:
            offset = {'close': 22, 'minimize': 42, 'green': 62}[name]
        return window['x']+offset, window['y']+15

    def zoom(ident, point):
        if not legacy:
            keyboard('keydown', 'alt')
        try:
            tap(ident, point)
        finally:
            if not legacy:
                keyboard('keyup', 'alt')

    def settled(**properties):
        w = current()
        if w and w['buffer'] and not w['layout_pending'] and all(w[k] == v for k, v in properties.items()):
            return w
        return None

    def key(character):
        keyboard('key', character)
        wait(lambda: client.keys(xid, character) == 1, 'the original X11 client receives '+character)

    def client_size():
        info = subprocess.check_output(['xwininfo', '-id', str(xid)], env=env, text=True, timeout=5)
        return tuple(map(int, re.findall(r'^\s*(?:Width|Height):\s*(\d+)', info, re.M)))

    try:
        decoration(1)
        client.map(xid)
        original = wait(lambda: settled(visible=True, height=230), 'the decorated X11 client maps')
        trace = {'legacy_caption': legacy, 'x11_id': xid, 'window': original['id'], 'before': original, 'outputs': outputs}
        result['caption_touch'] = trace
        if dual:
            primary, secondary = outputs
            width = original['width']

            def relocate(ident, window, output):
                start = window['x']+100, window['y']+15
                target = (output['x']+(output['width']-width)//2+100,
                          output['work_area']['y']+165)
                final_x, final_y = target[0]-100, target[1]-15
                contact('touch_down', ident, start)
                contact('touch_motion', ident, target)
                w = wait(lambda: settled(x=final_x, y=final_y, width=width, height=230),
                         'the original window is fully on the target output while the contact is held')
                assert w['id'] == original['id'] and client_size() == (300, 200)
                return w

            move(*pixel((original['x']+100, original['y']+15)))
            wait(lambda: control.request('metrics')['pointer_window'] == original['id'], 'the starting title is exposed')
            secondary_window = relocate(112, original, secondary)
            trace['secondary_held'] = secondary_window
            record('a single held native contact moves the original title across the 1x to 1.5x seam')

            decoration(0)
            marker = 'Luma Touch Caption on Secondary'
            subprocess.run(['xprop', '-id', str(xid), '-f', '_NET_WM_NAME', '8u', '-set',
                            '_NET_WM_NAME', marker], env=env, check=True, timeout=5)
            wait(lambda: settled(title=marker, height=230), 'XWM sees the later title while drag keeps the old inset')
            send('touch_up', id=112)
            wait(lambda: settled(x=secondary_window['x'], y=secondary_window['y'], height=200),
                 'the deferred caption change applies on the secondary at release')
            assert client_size() == (300, 200)
            key('s')
            record('a deferred decoration change takes effect on the new output after the touch releases')

            decoration(1)
            secondary_window = wait(lambda: settled(height=230), 'the secondary title redraws')
            work = secondary['work_area']
            zoom(113, button(secondary_window, 'green'))
            filled = wait(lambda: settled(x=work['x'], y=work['y'], width=work['width'], height=work['height'],
                                            maximized_horizontal=True, maximized_vertical=True),
                          'a physical touch at the scaled button fills only the secondary work area')
            trace['secondary_filled'] = filled
            zoom(114, button(filled, 'green'))
            restored = wait(lambda: settled(x=secondary_window['x'], y=secondary_window['y'], width=width,
                                               height=230, maximized_horizontal=False, maximized_vertical=False),
                            'the secondary restore button recovers the original floating bounds')
            assert restored['id'] == original['id'] and client_size() == (300, 200)
            key('r')
            record('touching the scaled maximize and restore buttons preserves the original X11 client')

            relocate(115, restored, primary)
            send('touch_cancel')
            wait(lambda: settled(x=restored['x'], y=restored['y'], height=230),
                 'canceling the crossing returns the window to the secondary')
            record('host cancellation of a cross-output title drag restores the original secondary location')

            returned = relocate(116, restored, primary)
            send('touch_up', id=116)
            key('p')
            assert settled(x=returned['x'], y=returned['y'], height=230) and client_size() == (300, 200)
            trace['primary_return'] = returned
            record('a fresh drag back to the primary ends normally and the original client still receives input')
            return

        point = button(original, 'green')
        move(*pixel(point))
        wait(lambda: control.request('metrics')['pointer_window'] == original['id'], 'the caption is exposed')
        if not legacy:
            tap(119, point)
            wait(lambda: settled(fullscreen=True), 'green touch enters fullscreen')
            subprocess.run([sys.executable, str(ROOT/'scripts/x11-modal-state.py'), str(xid),
                            'remove', '--state', 'fullscreen'], env=env, check=True, timeout=5)
            wait(lambda: settled(fullscreen=False, x=original['x'], y=original['y'], width=300, height=230),
                 'fullscreen exit restores the same frame')
            record('the green touch enters fullscreen and exiting restores the X11 client')
        zoom(101, point)
        filled = wait(lambda: settled(maximized_horizontal=True, maximized_vertical=True),
                      'native touch activates the X11 maximize button', 4)
        result['caption_touch']['filled'] = filled
        record('a native touch tap maximizes the original X11 window')
        zoom(102, button(filled, 'green'))
        restored = wait(lambda: settled(x=original['x'], y=original['y'], width=300, height=230,
                                        maximized_horizontal=False, maximized_vertical=False),
                        'native touch restores the original floating bounds')
        assert restored['id'] == original['id']
        record('tapping the X11 restore button keeps the same client and floating rectangle')

        contact('touch_down', 103, point)
        contact('touch_motion', 103, (point[0]-63, point[1]+38))
        contact('touch_motion', 103, point)
        send('touch_up', id=103)
        contact('touch_down', 104, point)
        send('touch_cancel')
        contact('touch_down', 105, point)
        contact('touch_down', 106, point)
        send('touch_up', id=106)
        send('touch_up', id=105)
        key('c')
        assert settled(x=restored['x'], y=restored['y'], height=230, maximized_horizontal=False, fullscreen=False)
        record('motion outside the button, host cancellation and a second contact cancel the caption tap')

        start = restored['x']+100, restored['y']+15
        contact('touch_down', 107, start)
        contact('touch_motion', 107, (start[0]+62, start[1]+36))
        moved = wait(lambda: settled(x=restored['x']+62, y=restored['y']+36, height=230),
                     'the X11 frame moves with a held native contact')
        send('touch_up', id=107)
        result['caption_touch']['moved'] = moved
        key('g')
        record('dragging an X11 title moves the frame while preserving client size and input')

        contact('touch_down', 108, button(moved, 'green'))
        decoration(0)
        wait(lambda: settled(height=200), 'the original client becomes undecorated')
        decoration(1)
        wait(lambda: settled(height=230), 'the original client redraws its title bar')
        send('touch_up', id=108)
        key('h')
        assert settled(maximized_horizontal=False, fullscreen=False, x=moved['x'], y=moved['y'])
        record('a touch held across decoration replacement cannot activate the new button')

        start = moved['x']+100, moved['y']+15
        contact('touch_down', 111, start)
        contact('touch_motion', 111, (start[0]+26, start[1]+24))
        wait(lambda: settled(x=moved['x']+26, y=moved['y']+24), 'the canceled drag first moves')
        send('touch_cancel')
        wait(lambda: settled(x=moved['x'], y=moved['y'], height=230), 'touch cancellation restores the floating position')
        record('canceling a held title drag restores the original floating position')

        tap(109, button(moved, 'minimize'))
        wait(lambda: current() and current()['minimized'], 'native touch minimizes the original X11 client')
        subprocess.run(['xdotool', 'windowmap', str(xid)], env=env, check=True, timeout=5)
        wait(lambda: settled(visible=True, minimized=False), 'the original X11 client requests deiconification')
        record('the native minimize button hides the original client and it can be restored')

        point = button(current(), 'close')
        tap(110, point)
        key('j')
        assert settled(visible=True, minimized=False, can_close=False)
        record('touching disabled Close keeps the legacy X11 client editable')

        client.set_close_protocol(xid, True)
        wait(lambda: settled(can_close=True), 'the X11 client gains Close support')
        contact('touch_down', 117, point)
        client.set_close_protocol(xid, False)
        wait(lambda: settled(can_close=False), 'the X11 client revokes Close support while pressed')
        client.set_close_protocol(xid, True)
        wait(lambda: settled(can_close=True), 'the X11 client restores Close support')
        send('touch_up', id=117)
        assert client.close_requests(xid) == 0
        tap(118, point)
        wait(lambda: client.close_requests(xid) == 1, 'native touch requests a client-owned Close')
        assert settled(visible=True, can_close=True)
        client.destroy(xid)
        wait(lambda: current() is None, 'the X11 client completes closure itself')
        record('only a new touch requests graceful closure after the protocol changes')
    finally:
        client.close()


def exercise_workspace_touch(send, host, control, run, profile, note, record):
    def state():
        return control.state()['state']

    def workspaces():
        return state()['workspaces']

    wire = run/'compositor.log'
    host_offset = host['geometry_offset']
    outputs = state()['outputs']
    output = outputs[-1]
    seam = sum(item['physical_width'] for item in outputs[:-1])
    scale = output['scale']
    blank = (seam+output['physical_width']*.83, output['physical_height']*.43)
    next_id = 70

    def point(operation, ident, x, y):
        send(operation, id=ident, x=host['x']-host_offset['x']+x, y=host['y']-host_offset['y']+y)

    def begin(count, origin=blank):
        nonlocal next_id
        fingers = [(next_id+i, origin[0]+i*7, origin[1]+i*16) for i in range(count)]
        next_id += count
        for ident, x, y in fingers:
            point('touch_down', ident, x, y)
        return fingers

    def move(fingers, dx, dy=0):
        for ident, x, y in fingers:
            point('touch_motion', ident, x+dx, y+dy)

    def up(fingers):
        for ident, _, _ in reversed(fingers):
            send('touch_up', id=ident)
        wait(lambda: any('wl_touch@' in line and '.up(' in line and line.endswith(f', {fingers[0][0]})')
                         for line in wire.read_text().splitlines()), 'guest reads the last released touch')

    before = int(workspaces()['revision'])
    fingers = begin(3)
    move(fingers, -142*scale, 7*scale)
    up(fingers[1:])
    assert workspaces()['active'] == '1' and int(workspaces()['revision']) == before
    up(fingers[:1])
    wait(lambda: workspaces()['active'] == '2' and not any(w['id'] == note['id'] and w['visible'] for w in state()['windows']),
         'three direct desktop contacts switch only after the last release')
    assert int(workspaces()['revision']) == before+1
    wait(lambda: json.loads((profile/'state/workspaces.json').read_text())['active'] == 2,
         'the direct touch workspace selection persists')
    fingers = begin(3, (blank[0]-140*scale, blank[1]))
    move(fingers, 142*scale, -7*scale)
    up(fingers)
    wait(lambda: workspaces()['active'] == '1' and any(w['id'] == note['id'] and w['visible'] for w in state()['windows']),
         'the opposite direct swipe restores the original Notes')
    record('three direct contacts switch once on last release and the opposite swipe restores the original Notes')

    revision = int(workspaces()['revision'])
    for count, offsets in ((2, [(-145, 4)]), (4, [(-145, 4)]),
                           (3, [(-100, 155)]), (3, [(-165, 3), (-30, 3)]),
                           (3, [(140, 0)])):
        fingers = begin(count, (blank[0]-100*scale, blank[1]))
        for dx, dy in offsets:
            move(fingers, dx*scale, dy*scale)
        up(fingers)
    fingers = begin(3)
    move(fingers, -145*scale)
    send('touch_cancel')
    fingers = begin(3, (blank[0]-100*scale, blank[1]))
    move(fingers[:2], -140*scale)
    move(fingers[2:], 140*scale)
    up(fingers)
    fingers = begin(2, (blank[0]-100*scale, blank[1]))
    fingers += begin(1, (note['x']+155, note['y']+165))
    move(fingers, -145)
    up(fingers)
    assert workspaces()['active'] == '1' and int(workspaces()['revision']) == revision
    record('invalid contact count, direction, starting target, workspace edges and cancellation leave the workspace unchanged')

    if len(outputs) > 1:
        assert scale == 1.5
        fingers = begin(3, (seam+154, output['physical_height']*.66))
        move(fingers, -195)
        # Re-enter the original output before release. Crossing the seam
        # invalidates the entire gesture even though its endpoint is valid.
        move(fingers, -135)
        up(fingers)
        assert workspaces()['active'] == '1' and int(workspaces()['revision']) == revision
        record('crossing the physical seam cancels the gesture before it can return from the other output')

    demo = run/'demo.log'
    counts = lambda: sum('wl_touch@' in line and '.down(' in line for line in demo.read_text().splitlines())
    before_down = counts()
    fingers = begin(3, (note['x']+155, note['y']+165))
    move(fingers, -188)
    up(fingers)
    wait(lambda: counts()==before_down+3, 'all three contacts beginning on real Notes go to it')
    assert workspaces()['active'] == '1' and int(workspaces()['revision']) == revision
    record('a three-contact swipe beginning on Notes remains an application touch stream')


class WindowAdmission:
    """The isolated harness uses the ordinary native window owner protocol."""
    def __init__(self, control, environment):
        self.control = control
        reply = control.request('worker_register', core_epoch=control.epoch,
                                bootstrap_capability=environment['LUMA_APPLICATION_WORKER_CAPABILITY'],
                                service_incarnation=secrets.token_urlsafe(32))
        assert reply['status'] == 'accepted', reply
        self.generation = reply['worker_generation']
        self.handles = 0

    def window(self, pid, title):
        def matched(visible=False):
            if not Path('/proc', str(pid)).exists():
                raise AssertionError(f'{title} process exited')
            return next((w for w in self.control.state()['state']['windows']
                         if w['pid'] == pid and w['title'] == title
                         and w['mapped'] and w['buffer'] and (not visible or w['visible'])), None)

        window = wait(matched, 'mapped '+title)
        self.handles += 1
        reply = self.control.request('worker_bind_native_window_owner',
                                     worker_generation=self.generation, window=str(window['id']),
                                     client_generation=window['client_generation'], pid=pid,
                                     start_ticks=str(process_start(pid)),
                                     process_handle_generation=str(self.handles))
        assert reply['status'] == 'accepted', reply
        return wait(lambda: matched(visible=True), 'admitted '+title)


def browser_pinch_command(binary, home, engine):
    env = ['/usr/bin/env', 'WAYLAND_DEBUG=client']
    profile = home/'profile'
    page = BROWSER_PINCH_PAGE.as_uri()
    if engine == 'firefox':
        profile.mkdir(mode=0o700)
        (profile/'user.js').write_text(
            'user_pref("browser.shell.checkDefaultBrowser", false);\n'
            'user_pref("browser.aboutwelcome.enabled", false);\n'
            'user_pref("browser.startup.homepage_override.mstone", "ignore");\n'
            'user_pref("datareporting.policy.dataSubmissionEnabled", false);\n')
        return [*env, 'GDK_BACKEND=wayland', 'MOZ_ENABLE_WAYLAND=1', binary,
                '--no-remote', '--new-instance', '--profile', profile, '--new-window', page]
    return [*env, binary, '--ozone-platform=wayland', '--disable-gpu', '--no-first-run',
            '--no-default-browser-check', '--password-store=basic', '--disable-background-networking',
            '--disable-component-update', '--window-size=640,480', f'--user-data-dir={profile}', '--app='+page]


def exercise_browser_pinch(binary, engine, control, run, launch_click_probe, leave_host, blur_host,
                           move, click, keys, send,
                           result, record, *,
                           matrix=False, split_cancel=False, cancel_boundaries=False, check_clock=False,
                           clamp_probe=False):
    def read_state(file):
        try:
            return json.loads((run/file).read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    button = wait(lambda: read_state('shell-state.json').get('switcher_ui', {}).get('buttons', {}).get('launcher'),
                  'the Dock publishes the Applications button geometry')
    dock = wait(lambda: next((w for w in control.state()['state']['windows']
                             if w.get('shell_panel') == 'dock' and w['visible'] and w['buffer']), None),
                'the Dock is mapped')
    offset = dock['geometry_offset']
    click(dock['x']-offset['x']+button['x']+button['width']/2,
          dock['y']-offset['y']+button['y']+button['height']/2)
    wait(lambda: read_state('shell-state.json').get('switcher_ui', {}).get('catalog_popup_native_focused'),
         'the Applications catalog receives keyboard focus')
    keys('type', '--clearmodifiers', '--', BROWSER_PINCH_DESKTOP)
    wait(lambda: [item['desktop_id'] for item in read_state('shell-state.json').get('filtered_catalog', [])]
         == [BROWSER_PINCH_DESKTOP], 'the Launcher catalog finds the isolated browser entry')
    keys('key', 'Return')

    def owned():
        for window in control.state()['state']['windows']:
            if not (window['title'].startswith('Luma pinch ') and window['visible'] and window['buffer']
                    and window['backend'] == 'wayland'):
                continue
            for launch in read_state('application-service-state.json').get('launches', []):
                if (window['pid'] == launch['pid'] and launch['desktop_id'] == BROWSER_PINCH_DESKTOP
                        and window['launch_instance_generation'] == launch['instance_generation']):
                    return window, launch

    original, launch = wait(owned, 'the launched browser presents an owned Wayland window', 15)
    identity = (original['id'], original['pid'])
    assert Path('/proc', str(original['pid']), 'exe').resolve(strict=True) == binary
    wait(lambda: any(original['id'] in row['window_ids'] for row in
                     read_state('shell-state.json').get('dock_applications', [])), 'browser window is listed in the Dock')
    trace = run/'applications'/launch['instance']/'output.log'
    wait(trace.is_file, 'Wayland trace of the launched browser')
    proof = result['browser_pinch'] = dict(
        engine=engine, browser_sha256=digest(binary),
        version=subprocess.check_output([binary, '--version'], text=True, timeout=5).strip(),
        window=original['id'], pid=original['pid'], trace=str(trace.relative_to(run.parent)),
        samples=[], rollback_cases=[], matched_start_matrix=matrix, split_cancel=split_cancel)
    record('the normal Launcher maps the selected Wayland browser with its Dock identity')

    def viewport(expected_scale=None, *, presses=0, document=0):
        def current():
            owner = owned()
            if owner:
                window = owner[0]
                assert (window['id'], window['pid']) == identity
                fields = window['title'].split()[2:16]
                if len(fields) < 14:
                    return None
                scale, dpr, count, page_left, page_top, number, *geometry = fields
                labels = ('scroll_x', 'scroll_y', 'offset_x', 'offset_y', 'visual_width', 'visual_height',
                          'layout_width', 'layout_height')
                scale = float(scale)
                if (int(count) == presses and int(number) == document
                        and (expected_scale is None or abs(scale-expected_scale) < .02)):
                    return dict(scale=scale, dpr=float(dpr), presses=presses,
                                page_left=float(page_left), page_top=float(page_top), document=document,
                                **dict(zip(labels, map(float, geometry))))
        sample = wait(current, f'browser document {document} reports scale {expected_scale} and {presses} keys')
        proof['samples'].append(sample)
        return sample

    def events(offset):
        return re.findall(r'zwp_pointer_gesture_pinch_v1[#@]\d+\.(begin|update|end)\(([^\n]*)\)',
                          trace.read_text(errors='replace')[offset:])

    staged_delay = 100 if engine == 'firefox' else 50
    cancelled_kinds = ['begin', 'update', 'update', 'end']
    if engine == 'chromium':
        cancelled_kinds.insert(-1, 'update')

    def restore_interval(wire):
        first_reset = int(wire[2][1].split(', ')[0])
        finish = int(wire[len(cancelled_kinds)-1][1].split(', ')[1])
        return (finish - first_reset) % 2**32

    def cancel_before_leave(offset):
        wire = trace.read_text(errors='replace')[offset:]
        end = re.search(r'zwp_pointer_gesture_pinch_v1[#@]\d+\.end\([^\n]+, 1\)', wire)
        leave = re.search(r'wl_pointer[#@]\d+\.leave\(', wire)
        assert end and leave and end.end() < leave.start(), wire[-4000:]
        return wire

    def pinch(scale):
        send('pinch', x=0, y=0, scale=scale, rotation=0)

    def pointer_window():
        return control.request('metrics')['pointer_window']

    def over_browser():
        return pointer_window() == original['id']

    x, y = original['x'] + original['width']/2, original['y'] + original['height']*.68
    click(x, y)
    wait(over_browser, 'pointer hits the browser page')
    model = control.state()['state']
    canvas = model['output_canvas'] or model['outputs'][0]
    for leave_point in ((8, 150), (canvas['physical_width']-8, 150), (8, 8)):
        move(*leave_point)
        try:
            wait(lambda: not over_browser(), 'pointer moves outside the browser', .75)
            break
        except AssertionError:
            continue
    else:
        raise AssertionError(f'No pointer-leave coordinate outside the original browser window: {original}')
    proof['pointer_leave_point'] = leave_point
    move(x, y)
    wait(over_browser, 'pointer returns to the browser before the pinch')
    viewport(1)
    send('begin', kind='pinch', fingers=2)
    pinch(1.25)
    viewport(1.25)
    pinch(1.5)
    viewport(1.5)
    pinch(1.25)
    viewport(1.25)
    pinch(1.5)
    send('end', kind='pinch', cancelled=False)
    before = viewport(1.5)
    record('the browser follows absolute pinch scale and reverses direction within the same gesture')

    def verify_cancel(trigger, before, next_scale, *, probe=None):
        document = before['document']
        presses = before['presses']
        offset = len(trace.read_text(errors='replace'))
        started_ms = time.monotonic_ns() // 1_000_000
        send('begin', kind='pinch', fingers=2)
        pinch(1.25)
        during = viewport(before['scale']*1.25, presses=presses, document=document)
        assert abs(before['page_top']-during['page_top']) > 2, (before, during)
        before_end = None
        intermediate = None
        if trigger == 'pointer_leave':
            move(*leave_point)
            wait(lambda: not over_browser(), 'pointer leaves the original browser during the pinch')
        elif trigger == 'host_surface_leave':
            leave_host()
        elif trigger == 'host_surface_reentry':
            leave_host(reenter=(x, y))
        elif trigger == 'host_focus_loss':
            blur_host()
            assert over_browser(), 'the pointer stays over the browser when the host loses keyboard focus'
        else:
            if probe == 'queued_reset':
                neutral_frames = tuple(dict(operation='pinch', x=0, y=0, scale=scale, rotation=0)
                                       for scale in (1.1, 1))
                send('end', kind='pinch', cancelled=True, before=neutral_frames)
            elif split_cancel or probe == 'staged_reset':
                if probe == 'staged_reset':
                    pinch(1.1)
                    intermediate = viewport(before['scale'] * 1.1, presses=presses, document=document)
                pinch(1)
                keys('key', 'k')
                presses += 1
                before_end = viewport(presses=presses, document=document)
                send('end', kind='pinch', cancelled=True)
            else:
                send('end', kind='pinch', cancelled=True)
        wait(lambda: any(kind == 'end' and fields.endswith(', 1') for kind, fields in events(offset)),
             f'{trigger} delivers a protocol cancellation')
        pinch(2.5)
        send('end', kind='pinch', cancelled=False)
        if trigger in ('pointer_leave', 'host_surface_leave'):
            move(x, y)
        elif trigger == 'host_focus_loss':
            click(x, y)
        wait(over_browser, 'pointer is over the original browser')
        keys('key', 'k')
        after = viewport(presses=presses+1, document=document)
        cancelled_events = events(offset)
        finished_ms = time.monotonic_ns() // 1_000_000
        kinds = [kind for kind, _ in cancelled_events]
        if probe in ('staged_reset', 'queued_reset'):
            assert kinds == ['begin', 'update', 'update', 'update', 'end'], cancelled_events
        else:
            assert kinds[0] == 'begin' and kinds[-1] == 'end', cancelled_events
            assert kinds[1:-1] == ['update'] * (len(kinds) - 2) and len(kinds) in (3, 4, 5), cancelled_events
        if len(kinds) == 5:
            _, dx, dy, scale, rotation = map(float, cancelled_events[2][1].split(', '))
            assert dx == dy == rotation == 0 and 1 < scale < 1.25, cancelled_events
        if len(kinds) >= 4:
            _, dx, dy, scale, rotation = map(float, cancelled_events[-2][1].split(', '))
            assert (dx, dy, scale, rotation) == (0, 0, 1, 0), cancelled_events
        assert cancelled_events[-1][1].endswith(', 1'), cancelled_events
        assert any(abs(after['scale']-sample['scale']) < .02 for sample in (before, during)), after
        if trigger == 'pointer_leave':
            proof['cancelled_events'] = cancelled_events[1:]
            proof['scale_after_cancel'] = after['scale']
        restored = abs(after['scale']-before['scale']) < .02 and all(
            abs(after[axis]-before[axis]) <= 2 for axis in ('page_left', 'page_top'))
        case = dict(trigger=trigger, before=before, during=during, after=after, events=cancelled_events,
                    reset_update=len(kinds) >= 4, passed=restored)
        if cancel_boundaries and trigger != 'host_cancel':
            assert kinds == cancelled_kinds, cancelled_events
            interval = restore_interval(cancelled_events)
            assert interval >= staged_delay, (interval, cancelled_events)
            if trigger in ('host_surface_reentry', 'host_focus_loss'):
                assert not re.search(r'wl_pointer[#@]\d+\.leave\(', trace.read_text(errors='replace')[offset:])
            else:
                cancel_before_leave(offset)
            case['staged_leave_interval_ms'] = interval
        if check_clock:
            # Wayland times wrap at 32 bits. Compare the timestamp of each
            # event with the monotonic interval observed by this verifier.
            times = [int(fields.split(', ')[0 if kind == 'update' else 1])
                     for kind, fields in cancelled_events]
            offsets = [(timestamp - started_ms) % 2**32 for timestamp in times]
            window_ms = finished_ms - started_ms
            case['clock_window'] = dict(duration_ms=window_ms, offsets_ms=offsets,
                                        passed=offsets == sorted(offsets) and offsets[-1] <= window_ms)
        if before_end is not None:
            case['after_reset_before_end'] = before_end
        if intermediate is not None:
            case['intermediate'] = intermediate
        if probe is None:
            proof['rollback_cases'].append(case)
        else:
            proof['clamp_probes'][probe] = case
        record(f'{trigger} cancels the original browser pinch and suppresses its stale update and end')

        send('begin', kind='pinch', fingers=2)
        pinch(next_scale)
        send('end', kind='pinch', cancelled=False)
        try:
            viewport(after['scale'] * next_scale, presses=after['presses'], document=document)
        except AssertionError as error:
            if not matrix:
                raise
            case['next_pinch_error'] = str(error)
            return None
        # Read the settled viewport after a regular gesture has committed.
        keys('key', 'k')
        settled = viewport(after['scale'] * next_scale, presses=after['presses']+1, document=document)
        record('the original browser page accepts a key and a new pinch after cancellation')
        return settled

    def prepare_viewport(document, start):
        keys('key', 'r')
        initial = viewport(1, document=document)
        assert initial['page_left'] == initial['page_top'] == 0, initial
        send('begin', kind='pinch', fingers=2)
        pinch(1.5)
        send('end', kind='pinch', cancelled=False)
        viewport(1.5, document=document)
        if start == 1.125:
            send('begin', kind='pinch', fingers=2)
            pinch(.75)
            send('end', kind='pinch', cancelled=False)
            viewport(start, document=document)
        keys('key', 'k')
        return viewport(start, presses=1, document=document)

    if matrix:
        document = 0
        for start in (1.5, 1.125):
            reference = None
            for trigger in ('pointer_leave', 'host_surface_leave', 'host_focus_loss', 'host_cancel'):
                document += 1
                before = prepare_viewport(document, start)
                coordinates = tuple(before[name] for name in ('scale', 'page_left', 'page_top'))
                if reference is None:
                    reference = coordinates
                else:
                    assert coordinates == reference, (reference, coordinates)
                verify_cancel(trigger, before, 1.25)
        if cancel_boundaries:
            document += 1
            before = prepare_viewport(document, 1.125)
            verify_cancel('host_surface_reentry', before, 1.25)
        if clamp_probe:
            proof['clamp_probes'] = {}
            for probe in ('inside_limits', 'staged_reset', 'queued_reset'):
                document += 1
                move(x, y)
                wait(over_browser, 'the original browser receives the pinch setup')
                before = prepare_viewport(document, 1.125)
                if probe == 'inside_limits':
                    move(original['x'] + original['width'] * .30, original['y'] + original['height'] * .30)
                    wait(over_browser, 'the comparison anchor stays within the same browser')
                verify_cancel('host_cancel', before, 1.25, probe=probe)
    else:
        # Firefox can snap a zoom close to 1x back to its default on commit.
        before = verify_cancel('pointer_leave', before, .75)
        verify_cancel('host_cancel', before, 1.25)

    proof['rollback_passed'] = all(case['passed'] for case in proof['rollback_cases'])
    if cancel_boundaries:
        cancel = dict(operation='end', kind='pinch', cancelled=True)
        document = proof['samples'][-1]['document']
        boundaries = proof['cancel_boundaries'] = []
        for boundary in ('pointer_leave', 'next_begin'):
            document += 1
            keys('key', 'r')
            viewport(1, document=document)
            offset = len(trace.read_text(errors='replace'))
            send('begin', kind='pinch', fingers=2)
            pinch(1.5)
            viewport(1.5, document=document)
            expected = cancelled_kinds.copy()
            end_index = len(expected) - 1
            if boundary == 'pointer_leave':
                move(*leave_point, before=(cancel,))
                wait(lambda: not over_browser(), 'pointer exits while the cancelled end is pending')
                pinch(2.5)
                send('end', kind='pinch', cancelled=False)
            else:
                send('begin', kind='pinch', fingers=2, before=(cancel,))
                send('end', kind='pinch', cancelled=False)
                expected.extend(('begin', 'end'))
            # Allow time for the original deferred end to fire if it leaked.
            time.sleep(.16)
            wire = events(offset)
            assert [kind for kind, _ in wire] == expected, (boundary, wire)
            assert wire[end_index][1].endswith(', 1'), wire
            _, dx, dy, scale, rotation = map(float, wire[end_index-1][1].split(', '))
            assert (dx, dy, scale, rotation) == (0, 0, 1, 0), wire
            elapsed = restore_interval(wire)
            assert elapsed < staged_delay, (boundary, elapsed, wire)
            if boundary == 'next_begin':
                assert wire[-1][1].endswith(', 0'), wire
            else:
                serial = wire[end_index][1].split(', ')[0]
                assert re.search(rf'wl_pointer[#@]\d+\.leave\({serial},',
                                 trace.read_text(errors='replace')[offset:]), wire
                move(x, y)
                wait(over_browser, 'pointer returns after the deferred end was sent')
            boundaries.append(dict(boundary=boundary, interval_ms=elapsed, events=wire))
            record(f'{boundary} sends the pending browser cancellation once before continuing')

        document += 1
        keys('key', 'r')
        before_click = viewport(1, document=document)
        target, target_log = launch_click_probe()

        def dock_input(*actions):
            if actions[0] == 'mousemove':
                assert actions[3:] == ('click', 1), actions
                click(*actions[1:3])
            else:
                keys(*actions)

        activate_window(control, run, target['id'], dock_input, overflow='keyboard')
        point = (target['x']+target['width']/2, target['y']+target['height']/2)
        move(*point)
        wait(lambda: pointer_window() == target['id'], 'pointer hits the Wayland click probe')
        for px, py in ((.25, .5), (.75, .5), (.5, .25), (.5, .8)):
            browser_point = (original['x']+original['width']*px, original['y']+original['height']*py)
            move(*browser_point)
            try:
                wait(over_browser, 'pointer hits the browser beside the probe', .3)
                break
            except AssertionError:
                continue
        else:
            raise AssertionError('the click probe must leave some of the browser exposed')
        offset = len(trace.read_text(errors='replace'))
        send('begin', kind='pinch', fingers=2)
        pinch(1.5)
        viewport(1.5, document=document)
        probe_offset = len(target_log.read_text())
        move(*point, after=tuple(dict(operation='button', pressed=pressed) for pressed in (True, False)))
        buttons = wait(lambda: lines if len(lines := re.findall(
            r'^button .+$', target_log.read_text()[probe_offset:], re.MULTILINE)) >= 2 else None,
            'the Wayland probe receives both edges immediately after moving')
        assert buttons == ['button 272 1', 'button 272 0'], buttons
        time.sleep(.12)
        wire = events(offset)
        assert [kind for kind, _ in wire] == cancelled_kinds, wire
        assert wire[-1][1].endswith(', 1'), wire
        elapsed = restore_interval(wire)
        assert elapsed < staged_delay, (elapsed, wire)
        browser_trace = cancel_before_leave(offset)
        assert not re.search(r'wl_pointer[#@]\d+\.button\(', browser_trace)
        click(*browser_point)
        after_click = viewport(before_click['scale'], document=document)
        assert all(abs(after_click[axis]-before_click[axis]) <= 2
                   for axis in ('page_left', 'page_top')), (before_click, after_click)
        boundaries.append(dict(boundary='click_after_pointer_leave', interval_ms=elapsed, events=wire,
                               probe=str(target_log.relative_to(run.parent)), buttons=buttons,
                               before_click=before_click, after_click=after_click))
        record('a click before the reset timer ends reaches the new client and the browser viewport restores')


def exercise_scroll_lock(control, run, commands, app_log, window, move, send, native_keyboard, result, record):
    compositor_log = run/'compositor.log'
    wire_axis = re.compile(r'wl_pointer[#@]\d+\.axis_source\(')

    def scroll(x=0, y=0, *, stop_x=False, stop_y=False, wheel=False):
        before = len(wire_axis.findall(compositor_log.read_text(errors='replace')))
        send('scroll', source='wheel' if wheel else 'finger',
             horizontal=dict(value=x, stop=stop_x, ticks=120 if wheel else 0),
             vertical=dict(value=y, stop=stop_y))
        wait(lambda: len(wire_axis.findall(compositor_log.read_text(errors='replace'))) > before,
             'the guest receives the scroll frame from the host')

    def metrics():
        return control.request('metrics')

    def focus_probe():
        move(window['x']+window['width']/2, window['y']+window['height']/2)
        wait(lambda: metrics()['pointer_window'] == window['id'], 'pointer is over the scroll probe')

    def axes_from(offset):
        return re.findall(r'^axis .+$', app_log.read_text()[offset:], re.MULTILINE)

    def accepts_credentials():
        locked, keyboard = (commands/name for name in ('locked', 'keyboard'))
        if locked.is_file() and keyboard.is_file():
            locker = locked.read_text().strip()
            return locker and locker == keyboard.read_text().strip()

    checks = result['finger_scroll_lock'] = []
    stops = ['axis source 1', 'axis stop 1', 'axis stop 0', 'axis frame']
    for name in ('held_before_lock', 'finished_while_locked', 'started_while_locked'):
        focus_probe()
        start = app_log.stat().st_size
        expected = []
        if name != 'started_while_locked':
            scroll(3, -9)
            wait(lambda: 'axis value 0 -9.000' in axes_from(start), 'app receives the initial scroll')
            expected.extend(['axis source 1', 'axis direction 1 0', 'axis value 1 3.000',
                             'axis direction 0 0', 'axis value 0 -9.000', 'axis frame', *stops])

        for marker in ('locked', 'draw', 'keyboard'):
            (commands/marker).unlink(missing_ok=True)
        native_keyboard('key', 'Super_L+l')
        wait(lambda: metrics()['session_lock'] == 'locked', 'the normal session is locked')
        (commands/'draw').touch()
        wait(accepts_credentials, 'the locked session gives keyboard input to its test locker')
        if expected:
            wait(lambda: axes_from(start)[-4:] == stops, 'locking ends both scrolling axes at the original app')
        at_lock = axes_from(start)
        scroll(60, -50)
        if name == 'finished_while_locked':
            scroll(stop_x=True, stop_y=True)
        before_unlock = axes_from(start)
        native_keyboard('key', 'a', 'Return')
        wait(lambda: metrics()['session_lock'] == 'unlocked' and metrics()['presented_windows'],
             'the approved test credential unlocks the normal session')
        focus_probe()

        if name != 'finished_while_locked':
            scroll(90, -80)
        scroll(15, wheel=True)
        if name != 'finished_while_locked':
            scroll(stop_x=True)
            scroll(y=-70)
            scroll(stop_y=True)
        scroll(5, -14)
        scroll(stop_x=True, stop_y=True)
        wait(lambda: axes_from(start)[-6:] == ['axis value 0 -14.000', 'axis frame', *stops],
             'the fresh scroll ends at the application')
        observed = axes_from(start)
        during_lock = before_unlock[len(at_lock):]
        expected.extend(['axis source 0', 'axis ticks 1 120', 'axis direction 1 0',
                         'axis value 1 15.000', 'axis frame', 'axis source 1', 'axis direction 1 0',
                         'axis value 1 5.000', 'axis direction 0 0', 'axis value 0 -14.000', 'axis frame', *stops])
        passed = observed == expected and not during_lock
        checks.append(dict(case=name, expected=expected, observed=observed, delivered_while_locked=during_lock,
                           passed=passed))
        if passed:
            record(f'lock and unlock preserve finger scroll lifetime for {name}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', type=Path, required=True, help='compositor built with gesture-test-host')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--scroll', action='store_true', help='also observe the host Wayland scroll frames')
    parser.add_argument('--scroll-lock', action='store_true', help='exercise held finger scrolling across lock and unlock')
    parser.add_argument('--scroll-work-rail', action='store_true',
                        help='exercise two-axis finger scrolling across the grouped-work rail')
    parser.add_argument('--touch', action='store_true', help='also exercise direct touch through the nested host')
    parser.add_argument('--screen-keyboard', action='store_true', help='also tap the screen keyboard in the real session')
    parser.add_argument('--shell-touch', action='store_true', help='also tap actual Shell controls in the real session')
    parser.add_argument('--modal-touch', action='store_true', help='also exercise native touch with real GTK modal windows')
    parser.add_argument('--legacy-caption', action='store_true', help='check historical right-side X11 glyphs')
    parser.add_argument('--caption-touch', action='store_true', help='also exercise XWayland title bar touch')
    parser.add_argument('--caption-touch-dual', action='store_true', help='drag an XWayland title across mixed-scale outputs')
    parser.add_argument('--workspace-touch', action='store_true', help='also switch workspaces with raw touchscreen contacts')
    parser.add_argument('--workspace-touch-dual', action='store_true',
                        help='exercise raw workspace touch with a mixed-scale secondary output')
    parser.add_argument('--workspace-swipe-dual', action='store_true',
                        help='exercise a desktop trackpad swipe across a mixed-scale output boundary')
    parser.add_argument('--workspace-swipe-overlays', action='store_true',
                        help='exercise held desktop and application gestures while opening and dismissing previews')
    parser.add_argument('--browser-pinch', type=Path, metavar='BROWSER',
                        help='also verify pinch zoom in a real Wayland browser executable')
    parser.add_argument('--browser-pinch-engine', choices=('chromium', 'firefox'), default='chromium',
                        help='choose the browser launch arguments for --browser-pinch')
    parser.add_argument('--browser-pinch-matrix', action='store_true',
                        help='compare cancellation triggers from matching initial viewports')
    parser.add_argument('--browser-pinch-split-cancel', action='store_true',
                        help='sample the viewport between a neutral pinch update and host cancellation')
    parser.add_argument('--browser-pinch-cancel-boundaries', '--firefox-pinch-cancel-boundaries', action='store_true',
                        help='verify staged pointer leave and interruption by a move, new pinch or click')
    parser.add_argument('--browser-pinch-clock', action='store_true',
                        help='require pinch protocol timestamps to match the local monotonic clock')
    parser.add_argument('--chromium-pinch-clamp-probe', action='store_true',
                        help='compare viewport limits and one- or two-step Chromium pinch resets')
    parser.add_argument('--require-browser-pinch-rollback', action='store_true',
                        help='fail if the browser does not restore the viewport after a cancelled pinch')
    args = parser.parse_args()
    args.scroll |= args.scroll_lock
    args.workspace_touch |= args.workspace_touch_dual
    args.caption_touch |= args.caption_touch_dual
    args.touch |= args.screen_keyboard or args.shell_touch or args.workspace_touch or args.modal_touch or args.caption_touch
    if args.scroll and args.touch:
        parser.error('run scroll and direct touch probes separately')
    if args.browser_pinch and args.touch:
        parser.error('run browser pinch and the session-lock touch probe separately')
    if (args.require_browser_pinch_rollback or args.browser_pinch_matrix or args.browser_pinch_split_cancel
            or args.browser_pinch_clock
            ) and not args.browser_pinch:
        parser.error('browser pinch diagnostics require --browser-pinch')
    if args.browser_pinch_engine == 'firefox' and not args.browser_pinch:
        parser.error('--browser-pinch-engine firefox requires --browser-pinch')
    if args.browser_pinch_cancel_boundaries and not args.browser_pinch:
        parser.error('--browser-pinch-cancel-boundaries requires --browser-pinch')
    if args.chromium_pinch_clamp_probe and (not args.browser_pinch_matrix
            or args.browser_pinch_engine != 'chromium' or args.browser_pinch_split_cancel):
        parser.error('--chromium-pinch-clamp-probe requires Chromium matrix mode without split cancellation')
    if args.browser_pinch:
        args.browser_pinch = args.browser_pinch.resolve(strict=True)
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        with releases.use_bundle(name) as (_, product, bundle, _):
            launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                        'launch', '--bundle', name, '--']
            verify(args, product, launcher, bundle['profile'], bundle)
    else:
        verify(args, ROOT, [ROOT/'scripts/run-session.sh', '--profile', args.profile], args.profile)


def verify(args, product, launcher, build_profile, bundle=None):
    core = product/'target'/build_profile/'luma-compositor'
    run = Path(tempfile.mkdtemp(prefix='pointer-gestures-', dir=ROOT/'.local/verification'))
    print(run, flush=True)
    probe = build_probe(run)
    fixtures = [Path(__file__).resolve(), ROOT/'tests/clients/pointer_gestures.c']
    if args.workspace_swipe_overlays or args.scroll_work_rail:
        fixtures.append(ROOT/'scripts/validation_dock.py')
    if args.browser_pinch:
        fixtures.append(BROWSER_PINCH_PAGE)
    # An installed revision can have different modules and dependency inputs.
    # Enumerate its actual tree and keep the test driver in the fixture set.
    compositor = product/'crates/luma-compositor'
    rust = sorted((compositor/'src').rglob('*.rs'))
    if compositor/'src/main.rs' not in rust:
        raise FileNotFoundError(compositor/'src/main.rs')
    sources = [product/'scripts/run-session.py', product/'scripts/bootstrap-smithay.py',
               product/'Cargo.lock', product/'Cargo.toml', compositor/'Cargo.toml', *rust]
    for name in ('smithay-client-toolkit', 'winit', 'smithay'):
        directory = product/'dependencies'/name
        sources.extend((directory/'source.json', *sorted(directory.glob('*.patch'))))
    if args.touch or args.scroll_lock:
        fixtures.extend((ROOT/'scripts/verify-session-lock.py', ROOT/'tests/clients/session-lock.c'))
    if args.modal_touch:
        fixtures.extend(ROOT/'tests/clients'/name for name in ('gtk_modal_probe.py', 'gtk_probe.py'))
    if args.caption_touch:
        fixtures.append(ROOT/'scripts/x11_test_client.py')
    if args.screen_keyboard:
        sources.extend(product/path for path in ('shell/Shell.qml', 'shell/main.py', 'shell/ScreenKeyboard.qml'))
    if args.shell_touch:
        sources.extend(product/path for path in ('shell/Shell.qml', 'shell/TopPanel.qml',
                                                 'shell/main.py', 'shell/ControlCenter.qml'))
    source_files = {str(path.relative_to(product)): path for path in sources}
    source_files.update((str(path.relative_to(ROOT)), path) for path in fixtures)
    mixed_output = args.workspace_touch_dual or args.caption_touch_dual or args.workspace_swipe_dual
    result = dict(passed=False, gpu_validation=False, scroll=args.scroll, direct_touch=args.touch, shell_touch=args.shell_touch,
                  workspace_touch=args.workspace_touch, mixed_output=mixed_output, checks=[],
                  source_sha256={name: digest(path) for name, path in source_files.items()},
                  binaries={name: digest(path) for name, path in
                            [('outer_fixture', args.host), ('product_core', core), ('probe', probe)]})
    if bundle:
        result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
    reference = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = [path_identity(path) for path in reference]
    result['reference_before'] = before
    swipe_checks = result['workspace_swipe_cancellation'] = []
    scale_checks = result['workspace_swipe_scaling'] = []
    app_gesture_checks = result['application_gesture_coordinates'] = []
    app_layout_checks = result['application_gesture_layout'] = []
    app_button_checks = result['application_gesture_button'] = []
    app_overlay_checks = result['application_gesture_overlays'] = []
    scroll_projection_checks = result['precise_scroll_coordinates'] = []
    scroll_interleaved_checks = result['interleaved_scroll_sources'] = []
    scroll_layout_checks = result['scroll_layout_boundary'] = []
    scroll_focus_checks = result['scroll_focus_boundary'] = []
    scroll_workspace_checks = result['scroll_workspace_boundary'] = []
    scroll_host_focus_checks = result['scroll_host_focus_boundary'] = []
    scroll_overview_checks = result['scroll_overview_boundary'] = []
    scroll_switcher_checks = result['scroll_switcher_boundary'] = []
    scroll_work_rail_checks = result['scroll_work_rail_boundary'] = []

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    def check_swipe_revision(checks, name, before, after):
        # A fresh valid swipe switches once. Any extra revision records that
        # the invalid swipe and its opposite recovery also switched workspaces.
        passed = after == before + 1
        checks.append(dict(name=name, before=before, after=after, passed=passed))
        if passed:
            record(name)

    try:
        with tempfile.TemporaryDirectory(prefix='luma-gesture-') as runtime, ExitStack() as stack:
            outer_dir, inner_dir = (Path(runtime)/name for name in ('outer', 'inner'))
            for directory in (outer_dir, inner_dir):
                directory.mkdir(mode=0o700)
            lease = stack.enter_context(DisplayLease(100, 200))
            display, authority = f':{lease.number}', str(run/'Xauthority')
            subprocess.run(['xauth', '-f', authority, 'add', display, '.', secrets.token_hex(16)],
                           check=True, capture_output=True)
            env = dict(environment(outer_dir), DISPLAY=display, XAUTHORITY=authority,
                       LUMA_GESTURE_TEST_HOST='1')
            xvfb = launch(stack, run/'xvfb.log', ['Xvfb', display, '-screen', '0', '1600x960x24',
                          '-nolisten', 'tcp', '-auth', authority, '-noreset'], env, pass_fds=(lease.fd,))
            wait_xserver(xvfb, lease.number)
            snapshot = snapshot_xserver_paths(xvfb, lease.number)

            def cleanup_xvfb():
                stop(xvfb)
                result['display_cleanup'] = cleanup_xserver_paths(xvfb, snapshot)
            stack.callback(cleanup_xvfb)
            host_log = run/'outer.log'
            outer = launch(stack, host_log, [args.host.resolve()], env, stdin=True)
            host_socket = outer_dir/ready(outer, host_log)
            outer_control = stack.enter_context(ControlClient(outer_dir))
            outer_windows = WindowAdmission(outer_control, env)
            host_window = subprocess.check_output(['xdotool', 'search', '--pid', str(outer.pid)], env=env).strip()
            subprocess.run(['xdotool', 'windowsize', '--sync', host_window, '1600', '960'], env=env, check=True)
            wait(lambda: outer_control.state()['state']['outputs'][0]['width'] == 1600,
                 'larger outer canvas')
            layout = inner_dir/'workspaces.json'
            layout.touch(mode=0o600)
            layout.write_text(json.dumps(dict(version=1, active=1, ids=[1, 2, 3], next=4)))
            env = dict(environment(inner_dir), WAYLAND_DISPLAY=str(host_socket),
                       LUMA_WORKSPACE_LAYOUT_PATH=str(layout), WAYLAND_DEBUG='client')
            guest_log = run/'inner.log'
            inner = launch(stack, guest_log, [core], env)
            guest_socket = ready(inner, guest_log)
            guest_control = stack.enter_context(ControlClient(inner_dir))
            inner_windows = WindowAdmission(guest_control, env)
            host_target = outer_windows.window(inner.pid, 'Luma Desktop')
            clients = []
            for index in range(2):
                app_log = run/f'probe-{index}.log'
                flags = ['--touch'] if args.touch else ['--scroll'] if args.scroll else []
                child = launch(stack, app_log, [probe, *flags],
                               dict(env, WAYLAND_DISPLAY=guest_socket, WAYLAND_DEBUG='0'))
                clients.append((inner_windows.window(child.pid, 'Gesture Probe'), app_log))

            def state():
                return guest_control.state()['state']['workspaces']

            assert state()['active'] == '1' and len(state()['entries']) == 3
            sequence = 0

            def send(operation, *, before=(), after=(), **fields):
                nonlocal sequence
                commands = [*before, dict(operation=operation, **fields), *after]
                sequence += len(commands)
                outer.stdin.write(''.join(json.dumps(command) + '\n' for command in commands).encode())
                outer.stdin.flush()
                wait(lambda: host_log.read_text().count('GESTURE_TEST_ACK') >= sequence, operation+' host dispatch')

            def move(x, y, *, before=(), after=()):
                offset = host_target['geometry_offset']
                send('move', x=host_target['x']-offset['x']+x, y=host_target['y']-offset['y']+y,
                     before=before, after=after)

            def native_keyboard(*keys):
                subprocess.run(['xdotool', 'windowfocus', '--sync', host_window, *keys],
                               env=dict(os.environ, DISPLAY=display, XAUTHORITY=authority), check=True, timeout=5)

            def native_click(x, y):
                offset = host_target['geometry_offset']
                native_keyboard('mousemove', '--window', host_window,
                                str(round(host_target['x']-offset['x']+x)),
                                str(round(host_target['y']-offset['y']+y)), 'click', '1')

            def mouse_button(pressed):
                send('button', pressed=pressed)
                wait(lambda: guest_control.request('metrics')['pointer_buttons_pressed'] == int(pressed),
                     'the nested compositor receives the Wayland button edge')

            def destination(window):
                move(window['x']+window['width']/2, window['y']+window['height']/2)
                wait(lambda: guest_control.request('metrics')['pointer_window'] == window['id'], 'client pointer focus')

            def begin(kind, fingers):
                send('begin', kind=kind, fingers=fingers)

            def end(kind, cancelled=False):
                send('end', kind=kind, cancelled=cancelled)

            def expect(log, *lines):
                expected = '\n'.join(lines)+'\n'
                wait(lambda: expected in log.read_text(), 'receiving '+expected.rstrip())

            def check_app_gesture(log, name, display_scale):
                offset = log.stat().st_size
                begin('swipe', 3)
                send('swipe', x=-60*display_scale, y=24*display_scale)
                end('swipe')
                begin('pinch', 2)
                send('pinch', x=18*display_scale, y=-12*display_scale, scale=1.25, rotation=-7.5)
                end('pinch')
                gesture = re.compile(r'^(swipe|pinch) (begin|update|end) (.*)$', re.MULTILINE)
                lines = wait(lambda: found if (found := gesture.findall(log.read_text()[offset:]))
                             and found[-1] == ('pinch', 'end', '0') else None, name)
                expected = [('swipe', 'begin', [3]), ('swipe', 'update', [-60, 24]),
                            ('swipe', 'end', [0]), ('pinch', 'begin', [2]),
                            ('pinch', 'update', [18, -12, 1.25, -7.5]), ('pinch', 'end', [0])]
                observed = [(kind, phase, [float(item) for item in fields.split()])
                            for kind, phase, fields in lines]
                passed = len(observed) == len(expected) and all(
                    a_kind == b_kind and a_phase == b_phase and len(a_values) == len(b_values)
                    and all(abs(actual-wanted) < .02 for actual, wanted in zip(a_values, b_values))
                    for (a_kind, a_phase, a_values), (b_kind, b_phase, b_values) in zip(observed, expected))
                app_gesture_checks.append(dict(name=name, expected=expected, observed=observed, passed=passed))
                if passed:
                    record(name)

            def check_precise_scroll(log, name, display_scale):
                reply = guest_control.request('set_reverse_scrolling', reversed=False)
                assert reply['status'] == 'accepted', reply
                start = len(log.read_text())
                horizontal = dict(value=12*display_scale, inverted=True)
                vertical = dict(value=-24*display_scale)
                send('scroll', source='finger', horizontal=horizontal, vertical=vertical)
                send('scroll', source='finger', horizontal=dict(stop=True), vertical=dict(stop=True))
                send('scroll', source='continuous', horizontal=horizontal, vertical={})
                send('scroll', source='wheel', horizontal=dict(value=15, ticks=120), vertical={})

                def scroll_frames():
                    text = log.read_text()[start:]
                    if text.count('axis frame\n') == 4:
                        return [re.findall(r'^axis (.*)$', frame, re.MULTILINE)
                                for frame in text.split('axis frame\n')[:4]]

                frames = wait(scroll_frames, name)
                expected_metadata = [['source 1', 'direction 1 1', 'direction 0 0'],
                                     ['source 1', 'stop 0', 'stop 1'],
                                     ['source 2', 'direction 1 1'],
                                     ['source 0', 'ticks 1 120', 'direction 1 0']]
                expected_values = [{'1': 12, '0': -24}, {}, {'1': 12}, {'1': 15}]
                metadata = [[event for event in frame if not event.startswith('value ')] for frame in frames]
                values = [{axis: float(value) for _, axis, value in
                           (event.split() for event in frame if event.startswith('value '))}
                          for frame in frames]
                passed = all(sorted(observed) == sorted(expected)
                             for observed, expected in zip(metadata, expected_metadata)) and all(
                    observed.keys() == expected.keys() and all(abs(observed[axis]-value) < .04
                                                               for axis, value in expected.items())
                    for observed, expected in zip(values, expected_values))
                scroll_projection_checks.append(dict(name=name, expected=expected_values, observed=values,
                                                     metadata=metadata, passed=passed))
                if passed:
                    record(name)

            first, first_log = clients[0]
            second, second_log = clients[1]
            destination(second)
            if args.scroll:
                exercise_scroll(send, second_log, guest_control, record, scroll_interleaved_checks)
            begin('swipe', 3)
            send('swipe', x=-95.5, y=8.25)
            send('swipe', x=50.0, y=-1.25)
            end('swipe')
            expect(second_log, 'swipe begin 3', 'swipe update -95.500 8.250',
                   'swipe update 50.000 -1.250', 'swipe end 0')
            assert not first_log.read_text() and state()['active'] == '1'
            record('three-finger swipe over an app keeps begin, reversal and end with the focused client')

            begin('pinch', 2)
            send('pinch', x=4.25, y=-2.5, scale=1.375, rotation=6.5)
            send('pinch', x=-2.0, y=2.0, scale=.625, rotation=-7.5)
            end('pinch', cancelled=True)
            begin('hold', 2)
            end('hold')
            expect(second_log, 'pinch begin 2', 'pinch update 4.250 -2.500 1.375 6.500',
                   'pinch update -2.000 2.000 0.625 -7.500', 'pinch end 1', 'hold begin 2', 'hold end 0')
            assert not first_log.read_text()
            record('pinch preserves absolute scale, signed rotation, translation and cancellation; hold also routes')

            begin('swipe', 4)
            send('swipe', x=12, y=0)
            move(8, 100)
            wait(lambda: guest_control.request('metrics')['pointer_window'] is None, 'pointer leaves the app')
            end('swipe')
            expect(second_log, 'swipe begin 4', 'swipe update 12.000 0.000', 'swipe end 1')
            record('leaving the application cancels its stream and does not leak the subsequent end')

            def desktop_swipe(updates, *, cancelled=False):
                begin('swipe', 3)
                for x, y in updates:
                    send('swipe', x=x, y=y)
                end('swipe', cancelled=cancelled)

            def check_swipe_after_output_change(name, revision):
                end('swipe')
                desktop_swipe([(145, 3)])
                desktop_swipe([(-145, 3)])
                wait(lambda: state()['active'] == '2', 'a fresh swipe works after the output change')
                check_swipe_revision(scale_checks, name, revision, int(state()['revision']))
                desktop_swipe([(145, 3)])
                wait(lambda: state()['active'] == '1', 'restore the original workspace after checking output changes')

            revision = int(state()['revision'])
            desktop_swipe([(-120, 10)], cancelled=True)
            desktop_swipe([(-155, 10), (100, 0)])
            desktop_swipe([(-90, 110)])
            desktop_swipe([(150, 5)])
            desktop_swipe([(-130, 8)])
            wait(lambda: state()['active'] == '2', 'desktop left swipe selects next after end')
            assert int(state()['revision']) == revision + 1 and state()['entries'][1]['active']
            wait(lambda: json.loads(layout.read_text())['active'] == 2, 'first switch persists')
            record('desktop swipe commits the adjacent workspace with net horizontal displacement and no wrap')
            desktop_swipe([(-140, 3)])
            wait(lambda: state()['active'] == '3', 'further left swipe selects third')
            desktop_swipe([(-140, 3)])
            desktop_swipe([(130, -2)])
            wait(lambda: state()['active'] == '2', 'right swipe selects previous')
            desktop_swipe([(130, -2)])
            wait(lambda: state()['active'] == '1', 'right swipe returns to original')
            assert int(state()['revision']) == revision + 4
            wait(lambda: json.loads(layout.read_text())['active'] == 1, 'normal workspace storage drains')
            assert not first_log.read_text()
            assert second_log.read_text().count('swipe begin') == 2
            record('desktop gesture actions use existing workspace rendering and persistence without app delivery')

            swipe_revision = int(state()['revision'])
            app_events = second_log.read_text()
            begin('swipe', 3)
            send('swipe', x=-130, y=3)
            destination(second)
            move(8, 100)
            wait(lambda: guest_control.request('metrics')['pointer_window'] is None, 'pointer returns to blank desktop')
            end('swipe')
            desktop_swipe([(120, 3)])
            desktop_swipe([(-120, 3)])
            wait(lambda: state()['active'] == '2', 'fresh desktop swipe succeeds after crossing an application')
            check_swipe_revision(swipe_checks, 'crossing an application and returning cancels the original desktop swipe',
                                 swipe_revision, int(state()['revision']))
            desktop_swipe([(120, 3)])
            wait(lambda: state()['active'] == '1', 'the new swipe returns to the first workspace')
            assert second_log.read_text() == app_events

            swipe_revision = int(state()['revision'])
            begin('swipe', 3)
            send('swipe', x=-145, y=4)
            for scale in (1.25, 1.0):
                response = guest_control.request('set_scale', scale=scale)
                assert response['status'] == 'accepted', response
                wait(lambda: guest_control.state()['state']['outputs'][0]['scale'] == scale,
                     'the single output has the requested scale')
            check_swipe_after_output_change('changing and restoring a single output scale cancels the original swipe',
                                            swipe_revision)

            destination(second)
            begin('pinch', 2)
            send('pinch', x=1, y=0, scale=1.125, rotation=0)
            expect(second_log, 'pinch begin 2', 'pinch update 1.000 0.000 1.125 0.000')
            send('move', x=1490, y=80)
            expect(second_log, 'pinch begin 2', 'pinch update 1.000 0.000 1.125 0.000', 'pinch end 1')
            end('pinch')
            record('leaving the nested host surface cancels a pinch in the original guest application')

            response = guest_control.request('set_scale', scale=1.5)
            assert response['status'] == 'accepted', response
            scaled = wait(lambda: next((w for w in guest_control.state()['state']['windows']
                                       if w['id'] == second['id'] and w['visible'] and w['buffer']), None),
                          'the same client is visible at 1.5x')
            move((scaled['x']+scaled['width']/2)*1.5, (scaled['y']+scaled['height']/2)*1.5)
            wait(lambda: guest_control.request('metrics')['pointer_window'] == second['id'],
                 'pointer selects the original client on the scaled output')
            check_app_gesture(second_log, 'swipe and pinch use client translation on a 1.5x output', 1.5)
            if args.scroll:
                check_precise_scroll(second_log, 'precise scrolling uses client distances on a 1.5x output', 1.5)
            response = guest_control.request('set_scale', scale=1.0)
            assert response['status'] == 'accepted', response

            destination(second)
            gesture_log_start = len(second_log.read_text())
            begin('pinch', 2)
            send('pinch', x=3, y=1, scale=1.125, rotation=0)
            first_update = 'pinch update 3.000 1.000 1.125 0.000'
            expect(second_log, 'pinch begin 2', first_update)
            response = guest_control.request('set_scale', scale=1.0)
            assert response['status'] == 'accepted', response
            send('pinch', x=4, y=2, scale=1.25, rotation=0)
            unchanged_update = 'pinch update 4.000 2.000 1.250 0.000'
            expect(second_log, 'pinch begin 2', first_update, unchanged_update)
            record('reapplying the same guest scale keeps the active application pinch')

            for scale in (1.25, 1.0):
                response = guest_control.request('set_scale', scale=scale)
                assert response['status'] == 'accepted', response
                wait(lambda: guest_control.state()['state']['outputs'][0]['scale'] == scale,
                     'the active application output receives the requested scale')
            assert guest_control.request('metrics')['pointer_window'] == second['id']
            send('pinch', x=99, y=0, scale=2, rotation=0)
            end('pinch')
            begin('pinch', 2)
            send('pinch', x=-5, y=2, scale=.75, rotation=-4.5)
            end('pinch')
            fresh = ['pinch begin 2', 'pinch update -5.000 2.000 0.750 -4.500', 'pinch end 0']
            expect(second_log, *fresh)
            observed = second_log.read_text()[gesture_log_start:].splitlines()
            expected = ['pinch begin 2', first_update, unchanged_update, 'pinch end 1', *fresh]
            name = 'changing and restoring the scale cancels the old pinch and permits a fresh application pinch'
            app_layout_checks.append(dict(name=name, expected=expected, observed=observed, passed=observed == expected))
            if observed == expected:
                record(name)

            if args.scroll:
                start = len(second_log.read_text())
                send('scroll', source='finger', horizontal=dict(value=3), vertical=dict(value=-9))
                wait(lambda: 'axis value 0 -9.000' in second_log.read_text()[start:],
                     'both axes are active before the display change')
                response = guest_control.request('set_scale', scale=1.0)
                assert response['status'] == 'accepted', response
                send('scroll', source='finger', horizontal={}, vertical=dict(value=-10))
                wait(lambda: 'axis value 0 -10.000' in second_log.read_text()[start:],
                     'reapplying the same scale preserves the active finger scroll')
                for scale in (1.25, 1.0):
                    response = guest_control.request('set_scale', scale=scale)
                    assert response['status'] == 'accepted', response
                    wait(lambda: guest_control.state()['state']['outputs'][0]['scale'] == scale,
                         'the output receives the new scale during scrolling')
                assert guest_control.request('metrics')['pointer_window'] == second['id']

                send('scroll', source='finger', horizontal=dict(value=90), vertical=dict(value=-80))
                send('scroll', source='wheel', horizontal=dict(value=30, ticks=240), vertical={})
                send('scroll', source='finger', horizontal=dict(stop=True), vertical={})
                send('scroll', source='finger', horizontal={}, vertical=dict(value=-70))
                send('scroll', source='finger', horizontal={}, vertical=dict(stop=True))
                send('scroll', source='finger', horizontal=dict(value=5), vertical=dict(value=-14))
                send('scroll', source='finger', horizontal=dict(stop=True), vertical=dict(stop=True))
                fresh = 'axis value 0 -14.000\naxis frame\naxis source 1\naxis stop 1\naxis stop 0\naxis frame\n'
                wait(lambda: fresh in second_log.read_text()[start:], 'fresh two-axis input completes after the change')
                observed = re.findall(r'^axis .+$', second_log.read_text()[start:], re.MULTILINE)
                expected = ['axis source 1', 'axis direction 1 0', 'axis value 1 3.000',
                            'axis direction 0 0', 'axis value 0 -9.000', 'axis frame',
                            'axis source 1', 'axis direction 0 0', 'axis value 0 -10.000', 'axis frame',
                            'axis source 1', 'axis stop 1', 'axis stop 0', 'axis frame',
                            'axis source 0', 'axis ticks 1 240', 'axis direction 1 0',
                            'axis value 1 30.000', 'axis frame',
                            'axis source 1', 'axis direction 1 0', 'axis value 1 5.000',
                            'axis direction 0 0', *fresh.splitlines()]
                name = 'changing display scale retires finger scroll but permits wheel and fresh finger input'
                scroll_layout_checks.append(dict(name=name, expected=expected, observed=observed,
                                                 passed=observed == expected))
                if observed == expected:
                    record(name)

            move(8, 100)
            wait(lambda: guest_control.request('metrics')['pointer_window'] is None, 'mouse is over empty desktop')
            swipe_revision = int(state()['revision'])
            begin('swipe', 3)
            send('swipe', x=-135, y=0)
            mouse_button(True)
            mouse_button(False)
            end('swipe')
            desktop_swipe([(130, 0)])
            desktop_swipe([(-130, 0)])
            wait(lambda: state()['active'] == '2', 'a fresh swipe works after a click on the desktop')
            check_swipe_revision(swipe_checks, 'a desktop click cancels a held workspace swipe',
                                 swipe_revision, int(state()['revision']))
            desktop_swipe([(130, 0)])
            wait(lambda: state()['active'] == '1', 'the fresh swipe returns to the original workspace')

            destination(second)
            button_log_start = len(second_log.read_text())
            button_wire_start = len(guest_log.read_text())
            begin('pinch', 2)
            send('pinch', x=2, y=1, scale=1.25, rotation=0)
            pinch = 'pinch update 2.000 1.000 1.250 0.000'
            expect(second_log, 'pinch begin 2', pinch)
            mouse_button(True)
            mouse_button(False)
            send('pinch', x=95, y=0, scale=2, rotation=0)
            end('pinch')
            mouse_button(True)
            begin('pinch', 2)
            send('pinch', x=96, y=0, scale=1.5, rotation=0)
            mouse_button(False)
            end('pinch')
            begin('pinch', 2)
            send('pinch', x=-6, y=2, scale=.75, rotation=0)
            end('pinch')
            new_pinch = ['pinch begin 2', 'pinch update -6.000 2.000 0.750 0.000', 'pinch end 0']
            expect(second_log, *new_pinch)
            incoming = re.findall(r'zwp_pointer_gesture_pinch_v1@\d+\.update\(\d+, (-?\d+\.\d+),',
                                  guest_log.read_text()[button_wire_start:])
            assert [float(x) for x in incoming] == [2, 95, 96, -6], incoming
            observed = second_log.read_text()[button_log_start:].splitlines()
            buttons = ['button 272 1', 'button 272 0']
            expected = ['pinch begin 2', pinch, 'pinch end 1', *buttons, *buttons, *new_pinch]
            name = 'a mouse press cancels the application pinch before dispatch and blocks a pinch while held'
            app_button_checks.append(dict(name=name, expected=expected, observed=observed, passed=observed == expected))
            if observed == expected:
                record(name)

            if args.touch:
                def switch_desktop(target):
                    move(8, 100)
                    desktop_swipe([(-130 if target == '2' else 130, 0)])
                    wait(lambda: state()['active'] == target, 'touch fixture changes to desktop '+target)
                live = {w['id']: w for w in guest_control.state()['state']['windows']}
                exercise_touch(send, [(live[w['id']], log) for w, log in clients], host_target,
                               switch_desktop, record)

                fullscreen_log = run/'fullscreen-touch.log'
                child = launch(stack, fullscreen_log, [probe, '--fullscreen-touch'],
                               dict(env, WAYLAND_DISPLAY=guest_socket, WAYLAND_DEBUG='0'))
                mapped = inner_windows.window(child.pid, 'Gesture Probe')
                window = wait(lambda: next((w for w in guest_control.state()['state']['windows']
                                             if w['id'] == mapped['id'] and w['fullscreen']
                                             and not w['layout_pending'] and w['buffer']), None),
                              'the oversized raw Wayland client is fullscreen')
                output = guest_control.state()['state']['outputs'][0]
                ratio = min(output['width']/window['width'], output['height']/window['height'])
                assert ratio < 1
                left = output['x'] + (output['width'] - window['width'] * ratio)/2
                top = output['y'] + (output['height'] - window['height'] * ratio)/2
                host_offset = host_target['geometry_offset']

                def fitted_contact(operation, ident, x, y):
                    send(operation, id=ident, x=host_target['x']-host_offset['x']+left+x*ratio,
                         y=host_target['y']-host_offset['y']+top+y*ratio)

                def expect_contact(operation, ident, x, y):
                    prefix = f'touch {operation} {ident} '
                    line = wait(lambda: next((line for line in fullscreen_log.read_text().splitlines()
                                              if line.startswith(prefix)), None), prefix)
                    px, py = map(float, line.removeprefix(prefix).split())
                    assert abs(px-x) < .05 and abs(py-y) < .05, (line, x, y)

                right = window['width']-24
                fitted_contact('touch_down', 75, 24, 120)
                expect_contact('down', 75, 24, 120)
                fitted_contact('touch_down', 76, right, 120)
                expect_contact('down', 76, right, 120)
                fitted_contact('touch_motion', 76, right-50, 160)
                expect_contact('motion', 76, right-50, 160)
                send('touch_up', id=76)
                send('touch_up', id=75)
                wait(lambda: 'touch up 75' in fullscreen_log.read_text(), 'fitted contacts release normally')
                move(left+120*ratio, top+120*ratio)
                wait(lambda: guest_control.request('metrics')['pointer_window'] == window['id'],
                     'pointer focuses the fitted fullscreen surface')
                check_app_gesture(fullscreen_log, 'swipe and pinch use the fitted surface translation', ratio)
                check_precise_scroll(fullscreen_log, 'precise scrolling uses the fitted surface distances', ratio)
                stop(child)
                record('both fullscreen edges and held multi-touch motion map to the original client coordinate space')

            if args.scroll:
                for route in ('direct', 'through_desktop'):
                    windows = {w['id']: w for w in guest_control.state()['state']['windows']}
                    first_window, second_window = windows[first['id']], windows[second['id']]
                    destination(second_window)
                    source_start = second_log.stat().st_size
                    target_start = first_log.stat().st_size
                    send('scroll', source='finger', horizontal=dict(value=4), vertical=dict(value=-12))
                    wait(lambda: 'axis value 0 -12.000' in second_log.read_text()[source_start:],
                         'the original app receives the two-axis scroll')
                    move(second_window['x']+second_window['width']/2+20,
                         second_window['y']+second_window['height']/2)
                    wait(lambda: guest_control.request('metrics')['pointer_window'] == second['id'],
                         'pointer motion stays inside the same app')
                    send('scroll', source='finger', horizontal={}, vertical=dict(value=-13))
                    wait(lambda: 'axis value 0 -13.000' in second_log.read_text()[source_start:],
                         'motion within the same surface preserves the scroll')
                    if route == 'through_desktop':
                        move(8, 150)
                        wait(lambda: guest_control.request('metrics')['pointer_window'] is None,
                             'the pointer crosses the empty desktop')
                    # Restoring the scale can place the older window on either
                    # side. Move directly to an edge outside the newer window.
                    edge = next((x, y)
                                for x in (first_window['x'] + 10, first_window['x'] + first_window['width'] - 10)
                                for y in (first_window['y'] + 12, first_window['y'] + first_window['height'] - 12)
                                if not (second_window['x'] <= x < second_window['x'] + second_window['width']
                                        and second_window['y'] <= y < second_window['y'] + second_window['height']))
                    move(*edge)
                    wait(lambda: guest_control.request('metrics')['pointer_window'] == first['id'],
                         'the older app receives pointer focus at its exposed edge')
                    send('scroll', source='finger', horizontal=dict(value=90), vertical=dict(value=-80))
                    send('scroll', source='wheel', horizontal=dict(value=30, ticks=240), vertical={})
                    send('scroll', source='finger', horizontal=dict(stop=True), vertical={})
                    send('scroll', source='finger', horizontal={}, vertical=dict(value=-70))
                    send('scroll', source='finger', horizontal={}, vertical=dict(stop=True))
                    send('scroll', source='finger', horizontal=dict(value=5), vertical=dict(value=-16))
                    send('scroll', source='finger', horizontal=dict(stop=True), vertical=dict(stop=True))
                    fresh = 'axis value 0 -16.000\naxis frame\naxis source 1\naxis stop 1\naxis stop 0\naxis frame\n'
                    wait(lambda: fresh in first_log.read_text()[target_start:], 'a fresh scroll reaches the new app')

                    source_stops = re.findall(r'^axis stop [01]$', second_log.read_text()[source_start:], re.MULTILINE)
                    observed = first_log.read_text()[target_start:].splitlines()
                    expected = ['axis source 0', 'axis ticks 1 240', 'axis direction 1 0',
                                'axis value 1 30.000', 'axis frame', 'axis source 1', 'axis direction 1 0',
                                'axis value 1 5.000', 'axis direction 0 0', *fresh.splitlines()]
                    passed = source_stops == ['axis stop 1', 'axis stop 0'] and observed == expected
                    scroll_focus_checks.append(dict(route=route, source_stops=source_stops, observed=observed,
                                                     expected=expected, passed=passed))
                    if passed:
                        record(f'pointer focus change insulates the new app from the old scroll ({route})')

                destination(second)
                old_start = len(second_log.read_text())
                send('scroll', source='finger', horizontal=dict(value=3), vertical=dict(value=-9))
                wait(lambda: 'axis value 0 -9.000' in second_log.read_text()[old_start:],
                     'both axes in the original workspace are scrolling')
                move(8, 150)
                wait(lambda: guest_control.request('metrics')['pointer_window'] is None,
                     'pointer moves to the desktop during the scroll')
                desktop_swipe([(-130, 0)])
                wait(lambda: state()['active'] == '2', 'a workspace switch occurs before either finger axis stops')

                new_log = run/'scroll-workspace-probe.log'
                child = launch(stack, new_log, [probe, '--scroll'],
                               dict(env, WAYLAND_DISPLAY=guest_socket, WAYLAND_DEBUG='0'))
                next_window = inner_windows.window(child.pid, 'Gesture Probe')
                destination(next_window)
                send('scroll', source='finger', horizontal=dict(value=90), vertical=dict(value=-80))
                send('scroll', source='wheel', horizontal=dict(value=15, ticks=120), vertical={})
                send('scroll', source='finger', horizontal=dict(stop=True), vertical={})
                send('scroll', source='finger', horizontal={}, vertical=dict(value=-70))
                send('scroll', source='finger', horizontal={}, vertical=dict(stop=True))
                send('scroll', source='finger', horizontal=dict(value=5), vertical=dict(value=-10))
                send('scroll', source='finger', horizontal=dict(stop=True), vertical=dict(stop=True))
                wait(lambda: 'axis value 0 -10.000' in new_log.read_text() and
                     new_log.read_text().endswith('axis stop 0\naxis frame\n'),
                     'the new app receives a fresh two-axis scroll and its stops')

                old_stops = re.findall(r'^axis stop [01]$', second_log.read_text()[old_start:], re.MULTILINE)
                lines = new_log.read_text().splitlines()
                expected = ['axis source 0', 'axis ticks 1 120', 'axis direction 1 0',
                            'axis value 1 15.000', 'axis frame', 'axis source 1',
                            'axis direction 1 0', 'axis value 1 5.000', 'axis direction 0 0',
                            'axis value 0 -10.000', 'axis frame', 'axis source 1',
                            'axis stop 1', 'axis stop 0', 'axis frame']
                passed = sorted(old_stops) == ['axis stop 0', 'axis stop 1'] and lines == expected
                scroll_workspace_checks.append(dict(old_stops=old_stops, observed=lines, expected=expected, passed=passed))
                if passed:
                    record('a workspace switch retires old scroll motion while independent wheel and fresh finger input work')

                native_click(next_window['x']+next_window['width']/2, next_window['y']+next_window['height']/2)
                wait(lambda: re.search(r'wl_keyboard[#@]\d+\.enter\(', guest_log.read_text()),
                     'a native click gives keyboard focus to the nested host window')
                assert guest_control.request('metrics')['pointer_window'] == next_window['id']
                start = new_log.stat().st_size
                send('scroll', source='finger', horizontal=dict(value=3), vertical=dict(value=-9))

                def scroll_events():
                    return re.findall(r'^axis .+$', new_log.read_text()[start:], re.MULTILINE)

                wait(lambda: 'axis value 0 -9.000' in scroll_events(),
                     'the app receives two-axis finger motion before the host loses keyboard focus')
                wire_start = guest_log.stat().st_size
                send('focus_clear')
                wait(lambda: re.search(r'wl_keyboard[#@]\d+\.leave\(', guest_log.read_text()[wire_start:]),
                     'the nested compositor receives the host keyboard leave')
                assert guest_control.request('metrics')['pointer_window'] == next_window['id']

                send('scroll', source='finger', horizontal=dict(value=90), vertical=dict(value=-80))
                send('scroll', source='wheel', horizontal=dict(value=15, ticks=120), vertical={})
                send('scroll', source='finger', horizontal=dict(stop=True), vertical={})
                send('scroll', source='finger', horizontal={}, vertical=dict(value=-70))
                send('scroll', source='finger', horizontal={}, vertical=dict(stop=True))
                send('scroll', source='finger', horizontal=dict(value=5), vertical=dict(value=-14))
                send('scroll', source='finger', horizontal=dict(stop=True), vertical=dict(stop=True))
                stops = ['axis source 1', 'axis stop 1', 'axis stop 0', 'axis frame']
                fresh = ['axis source 1', 'axis direction 1 0', 'axis value 1 5.000', 'axis direction 0 0',
                         'axis value 0 -14.000', 'axis frame', *stops]
                wait(lambda: scroll_events()[-len(fresh):] == fresh,
                     'a fresh scroll completes while the pointer remains over the app')
                observed = scroll_events()
                expected = ['axis source 1', 'axis direction 1 0', 'axis value 1 3.000',
                            'axis direction 0 0', 'axis value 0 -9.000', 'axis frame', *stops,
                            'axis source 0', 'axis ticks 1 120', 'axis direction 1 0',
                            'axis value 1 15.000', 'axis frame', *fresh]
                pointer_stayed = not re.search(r'wl_pointer[#@]\d+\.leave\(', guest_log.read_text()[wire_start:])
                passed = observed == expected and pointer_stayed
                scroll_host_focus_checks.append(dict(expected=expected, observed=observed,
                                                     pointer_stayed=pointer_stayed, passed=passed))
                if passed:
                    record('host keyboard focus loss ends only the in-progress finger scroll')
                stop(child)

            stop(inner)
            profile = run/'profile'
            lease_profile = SessionProfile(profile)
            try:
                published_layout = profile/'state/workspaces.json'
                published_layout.touch(mode=0o600)
                published_layout.write_text(json.dumps(dict(version=1, active=1, ids=[1, 2], next=3)))
            finally:
                lease_profile.close()
            session_path = run/'session'
            session_log = run/'session.log'
            options = []
            session_env = environment(inner_dir)
            if args.scroll and args.workspace_swipe_overlays:
                session_env['WAYLAND_DEBUG'] = 'client'
            if args.browser_pinch:
                home = run/'browser-home'
                home.mkdir(mode=0o700)
                session_env['HOME'] = str(home)
                command = browser_pinch_command(args.browser_pinch, home, args.browser_pinch_engine)
                install_fixture_entry(profile/'data', BROWSER_PINCH_DESKTOP, 'Browser Pinch Probe', command,
                                      visible=True)
            if args.touch or args.scroll_lock:
                lock_helpers = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
                lock_fixture, _ = lock_helpers['build_fixture'](run)
                lock_commands = run/'lock-commands'
                lock_commands.mkdir(mode=0o700)
                locker = run/'locker'
                locker.write_text('#!/bin/sh\nexec '+shlex.join([str(lock_fixture), str(lock_commands)])+'\n')
                locker.chmod(0o700)
                options = ['--session-locker', locker]
                session_env['WAYLAND_DEBUG'] = 'client'
            if args.screen_keyboard:
                options.append('--with-screen-keyboard')
            if args.caption_touch:
                options.append('--with-x11')
            if mixed_output:
                options.extend(('--with-virtual-dual-output', '--virtual-secondary-scale', '1.5'))
            session = launch(stack, session_log, [*launcher, '--host-wayland',
                             host_socket, '--with-demo', '--session-profile', profile,
                             '--output-dir', session_path, *options], session_env)

            def manifest():
                if session.poll() is not None:
                    raise AssertionError(f'normal session exited, see {session_log}')
                try:
                    return json.loads((session_path/'session.json').read_text())
                except (FileNotFoundError, json.JSONDecodeError):
                    return None

            model = wait(manifest, 'normal host Wayland session')
            assert model['host_backend'] == 'wayland' and model['display'] is None
            assert model['host_window'] is None and model['remote'] is None
            assert model['compositor_build']['sha256'] == result['binaries']['product_core']
            guest_control = stack.enter_context(ControlClient(model['runtime']))
            host_target = outer_windows.window(model['compositor_pid'], 'Luma Desktop')
            note = wait(lambda: next((w for w in guest_control.state()['state']['windows']
                                      if w['pid'] == model['demo_pid'] and w['visible']), None),
                        'real Notes is visible in the normal session')

            def visible_notes():
                return next(w['visible'] for w in guest_control.state()['state']['windows'] if w['id'] == note['id'])

            move(8, 150)
            swipe_revision = int(state()['revision'])
            if args.workspace_swipe_dual:
                primary, secondary = guest_control.state()['state']['outputs']
                assert primary['scale'] == 1 and secondary['scale'] == 1.5
                secondary_blank = (primary['physical_width'] + secondary['physical_width']*.83,
                                   secondary['physical_height']*.43)
                move(*secondary_blank)
                begin('swipe', 3)
                send('swipe', x=-130, y=3)
                move(8, 150)
                move(*secondary_blank)
                end('swipe')
                desktop_swipe([(120, 3)])
            desktop_swipe([(-120, 3)])
            wait(lambda: state()['active'] == '2' and not visible_notes(),
                 'native swipe changes desktop and hides the real Notes window')
            if args.workspace_swipe_dual:
                check_swipe_revision(swipe_checks, 'crossing the mixed-scale seam and returning cancels the original swipe',
                                     swipe_revision, int(state()['revision']))
            desktop_swipe([(120, 3)])
            wait(lambda: state()['active'] == '1' and visible_notes(),
                 'opposite native swipe restores the real Notes window')
            assert not (session_path/'backend-display.json').exists()
            record('the standard launcher nests directly on Wayland and gestures switch the real desktop with Notes')

            if args.workspace_swipe_dual:
                move(8, 150)
                desktop_swipe([(-150, 4), (50, -1)])
                wait(lambda: state()['active'] == '2', 'net displacement of 100 switches on the 1x output')
                desktop_swipe([(140, 3)])
                wait(lambda: state()['active'] == '1', 'return from the primary output test')
                move(*secondary_blank)
                swipe_revision = int(state()['revision'])
                desktop_swipe([(-150, 4), (50, -1)])
                desktop_swipe([(140, 3)])
                desktop_swipe([(-140, 3)])
                wait(lambda: state()['active'] == '2', 'larger displacement switches on the 1.5x output')
                check_swipe_revision(scale_checks, 'workspace swipe threshold uses net displacement in output logical units',
                                     swipe_revision, int(state()['revision']))
                desktop_swipe([(140, 3)])
                wait(lambda: state()['active'] == '1', 'return from the secondary output test')

                swipe_revision = int(state()['revision'])
                begin('swipe', 3)
                send('swipe', x=-145, y=4)
                for scale in (2.0, 1.5):
                    response = guest_control.request('configure_virtual_output_scale',
                                                     output=secondary['name'], scale=scale)
                    assert response['status'] == 'accepted', response
                    wait(lambda: guest_control.state()['state']['outputs'][1]['scale'] == scale,
                         'the normal output configuration reaches the secondary')
                check_swipe_after_output_change('changing and restoring the secondary scale cancels the original swipe',
                                                swipe_revision)

                move(8, 150)
                swipe_revision = int(state()['revision'])
                begin('swipe', 3)
                send('swipe', x=-145, y=4)
                for connected in (False, True):
                    response = guest_control.request('set_virtual_secondary_connected', connected=connected)
                    assert response['status'] == 'accepted', response
                    wait(lambda: len(guest_control.state()['state']['outputs']) == (2 if connected else 1),
                         'the output layout reflects the new secondary connection state')
                check_swipe_after_output_change('disconnecting and reconnecting the secondary cancels the original swipe',
                                                swipe_revision)
                wait(visible_notes, 'Notes is visible again after the output checks')

            if args.workspace_swipe_overlays:
                def overview_active():
                    return guest_control.request('metrics')['overview'] is not None

                def switcher_active():
                    return guest_control.state()['state']['switcher']['active']

                native_click(note['x']+note['width']/2, note['y']+note['height']/2)
                wait(lambda: guest_control.state()['state']['shell_connected'], 'the real Shell is ready for shortcuts')
                previews = (
                    ('workspace overview', ('key', 'Super_L+F9'), ('key', 'Escape'), overview_active),
                    ('application switcher', ('keydown', 'Super_L', 'key', 'Tab'),
                     ('key', 'Escape', 'keyup', 'Super_L'), switcher_active),
                )
                for name, shortcut, dismiss, is_active in previews:
                    move(8, 150)
                    wait(lambda: guest_control.request('metrics')['pointer_window'] is None,
                         'pointer is on the blank desktop')
                    swipe_revision = int(state()['revision'])
                    begin('swipe', 3)
                    send('swipe', x=-130, y=3)
                    native_keyboard(*shortcut)
                    wait(is_active, f'the {name} opens during the swipe')
                    native_keyboard(*dismiss)
                    wait(lambda: not is_active(), f'the {name} closes before fingers lift')
                    end('swipe')
                    desktop_swipe([(120, 3)])
                    desktop_swipe([(-120, 3)])
                    wait(lambda: state()['active'] == '2' and not visible_notes(),
                         'a new desktop swipe works after dismissing the overlay')
                    check_swipe_revision(swipe_checks, f'opening the {name} cancels the held desktop swipe',
                                         swipe_revision, int(state()['revision']))
                    desktop_swipe([(120, 3)])
                    wait(lambda: state()['active'] == '1' and visible_notes(),
                         'a new swipe returns the original Notes window')

                preview_log = run/'preview-pinch-probe.log'
                preview_probe = launch(stack, preview_log, [probe, '--scroll'] if args.scroll else [probe],
                                       dict(session_env, WAYLAND_DISPLAY=model['wayland_display'], WAYLAND_DEBUG='0',
                                            XDG_RUNTIME_DIR=model['runtime']))
                window = wait(lambda: next((w for w in guest_control.state()['state']['windows']
                                            if w['pid'] == preview_probe.pid and w['title'] == 'Gesture Probe'
                                            and w['visible'] and w['buffer']), None),
                              'the Wayland pinch probe is visible in the normal session')
                activate_window_menu(guest_control, session_path, window['id'], native_keyboard)
                destination(window)
                for name, shortcut, dismiss, is_active in previews:
                    start = preview_log.stat().st_size
                    begin('pinch', 2)
                    send('pinch', x=0, y=0, scale=1.125, rotation=0)
                    initial = ['pinch begin 2', 'pinch update 0.000 0.000 1.125 0.000']
                    wait(lambda: all(line in preview_log.read_text()[start:] for line in initial),
                         'the original app receives a pinch before the preview opens')
                    native_keyboard(*shortcut)
                    wait(is_active, f'the {name} opens during the application pinch')
                    send('pinch', x=0, y=0, scale=1.5, rotation=0)
                    end('pinch')
                    begin('pinch', 2)
                    send('pinch', x=0, y=0, scale=1.25, rotation=0)
                    native_keyboard(*dismiss)
                    wait(lambda: not is_active(), f'the {name} closes while a new pinch is held')
                    send('pinch', x=0, y=0, scale=1.75, rotation=0)
                    end('pinch')
                    begin('pinch', 2)
                    send('pinch', x=0, y=0, scale=.75, rotation=0)
                    end('pinch')
                    fresh = ['pinch begin 2', 'pinch update 0.000 0.000 0.750 0.000', 'pinch end 0']
                    wait(lambda: preview_log.read_text()[start:].endswith('\n'.join(fresh)+'\n'),
                         'a fresh application pinch completes after the preview closes')
                    observed = re.findall(r'^pinch .+$', preview_log.read_text()[start:], re.MULTILINE)
                    expected = [*initial, 'pinch end 1', *fresh]
                    passed = observed == expected
                    description = f'the {name} cancels the original application pinch and blocks a new one while open'
                    app_overlay_checks.append(dict(name=description, expected=expected, observed=observed, passed=passed))
                    if passed:
                        record(description)
                if args.scroll:
                    compositor_log = session_path/'compositor.log'
                    def scroll_frame_seen(value):
                        wire_start = compositor_log.stat().st_size
                        send('scroll', source='finger', horizontal=dict(value=4), vertical=dict(value=value))
                        wait(lambda: re.search(rf'wl_pointer[#@]\d+\.axis\(\d+, 0, {value}\.0+\)',
                                               compositor_log.read_text()[wire_start:]),
                             'the guest reads the host scroll frame')

                    for name, shortcut, dismiss, is_active in previews:
                        switcher = is_active is switcher_active
                        checks = scroll_switcher_checks if switcher else scroll_overview_checks
                        for start_covered, stop_covered in ((False, False), (True, False), (True, True)):
                            start = preview_log.stat().st_size

                            def observed():
                                return re.findall(r'^axis (?:value|stop|ticks) .+$',
                                                  preview_log.read_text()[start:], re.MULTILINE)

                            if not start_covered:
                                scroll_frame_seen(-12)
                                wait(lambda: 'axis value 0 -12.000' in observed(), 'app receives the initial scroll')
                            native_keyboard(*shortcut)
                            wait(is_active, f'the {name} opens before the next scroll frame')
                            previous_switcher = guest_control.state()['state']['switcher'] if switcher else None
                            scroll_frame_seen(-16)
                            if stop_covered:
                                wire_start = compositor_log.stat().st_size
                                send('scroll', source='finger', horizontal=dict(stop=True), vertical=dict(stop=True))
                                wait(lambda: compositor_log.read_text()[wire_start:].count('.axis_stop(') >= 2,
                                     'the guest reads both axis stops')
                            preview_held = is_active()
                            if switcher:
                                current = guest_control.state()['state']['switcher']
                                selection_preserved = all(current[key] == previous_switcher[key]
                                                          for key in ('generation', 'selection_revision', 'selected'))
                            else:
                                selection_preserved = True

                            wheel_closes = switcher and stop_covered
                            if wheel_closes:
                                send('scroll', source='wheel', horizontal=dict(value=15, ticks=120), vertical={})
                                wait(lambda: not is_active(), 'an independent wheel still dismisses the switcher')
                                native_keyboard('keyup', 'Super_L')
                            else:
                                native_keyboard(*dismiss)
                                wait(lambda: not is_active(), f'the {name} closes over the original app')
                            destination(window)
                            if not stop_covered:
                                send('scroll', source='finger', horizontal=dict(value=90), vertical=dict(value=-80))
                                send('scroll', source='finger', horizontal=dict(stop=True), vertical={})
                                send('scroll', source='finger', horizontal={}, vertical=dict(value=-70))
                            if not wheel_closes:
                                send('scroll', source='wheel', horizontal=dict(value=15, ticks=120), vertical={})
                            if not stop_covered:
                                send('scroll', source='finger', horizontal={}, vertical=dict(stop=True))
                            send('scroll', source='finger', horizontal=dict(value=5), vertical=dict(value=-14))
                            send('scroll', source='finger', horizontal=dict(stop=True), vertical=dict(stop=True))
                            initial = [] if start_covered else [
                                'axis value 1 4.000', 'axis value 0 -12.000', 'axis stop 1', 'axis stop 0',
                            ]
                            fresh = ['axis value 1 5.000', 'axis value 0 -14.000', 'axis stop 1', 'axis stop 0']
                            wait(lambda: observed()[-len(fresh):] == fresh, 'the first new scroll after the preview completes')
                            expected = [*initial, 'axis ticks 1 120', 'axis value 1 15.000', *fresh]
                            actual = observed()
                            passed = preview_held and selection_preserved and actual == expected
                            checks.append(dict(start_covered=start_covered, stop_covered=stop_covered,
                                               preview_held=preview_held, selection_preserved=selection_preserved,
                                               expected=expected, observed=actual, passed=passed))
                            if passed:
                                record(f'the {name} keeps its preview and fences the old scroll '
                                       f'(starts inside: {start_covered}, stops inside: {stop_covered})')
                stop(preview_probe)

            if args.scroll_work_rail:
                # Notes can cover every probe after the preceding preview tests
                # restore its stacking position. Exercise the normal minimize path.
                activate_window_menu(guest_control, session_path, note['id'], native_keyboard, operation='minimize')
                wait(lambda: not visible_notes(), 'the probes have an unobstructed test area')
                probe_env = dict(session_env, WAYLAND_DISPLAY=model['wayland_display'], WAYLAND_DEBUG='0',
                                 XDG_RUNTIME_DIR=model['runtime'])
                probes = {}
                rail_clients = []
                for index in range(12):
                    log = run/f'work-rail-probe-{index}.log'
                    child = launch(stack, log, [probe, '--scroll'], probe_env)
                    rail_clients.append(child)
                    window = wait(lambda: next((w for w in guest_control.state()['state']['windows']
                                                if w['pid'] == child.pid and w['visible'] and w['buffer']), None),
                                  'each Wayland probe maps before enabling grouped work')
                    probes[window['id']] = window, log
                for point_window, _ in reversed(probes.values()):
                    native_click(point_window['x']+point_window['width']/2,
                                 point_window['y']+point_window['height']/2)
                    active = next((w['id'] for w in guest_control.state()['state']['windows'] if w['active']), None)
                    if active in probes:
                        window, rail_log = probes[active]
                        break
                else:
                    raise AssertionError('A real click did not focus any of the scroll probes')
                native_keyboard('key', 'Super_L+F12')

                def rail():
                    return guest_control.state()['state'].get('grouped_work') or {}

                state_rail = wait(lambda: scene if (scene := rail()).get('scroll') and scene['anchor'] == window['id']
                                  else None, 'the active probe has a populated work rail')
                assert state_rail['scroll']['total'] >= state_rail['scroll']['visible'] + 2
                card = state_rail['cards'][0]
                rail_point = card['x']+card['width']/2, card['y']+card['height']/2

                def offset():
                    return rail()['scroll']['offset']

                def observed_scroll(start):
                    return re.findall(r'^axis (?:value|stop|ticks) .+$',
                                      rail_log.read_text()[start:], re.MULTILINE)

                def complete_old_scroll():
                    send('scroll', source='finger', horizontal=dict(stop=True), vertical={})
                    send('scroll', source='finger', horizontal={}, vertical=dict(value=80))
                    send('scroll', source='wheel', horizontal=dict(value=15, ticks=120), vertical={})
                    send('scroll', source='finger', horizontal={}, vertical=dict(stop=True))

                def fresh_scroll():
                    send('scroll', source='finger', horizontal=dict(value=5), vertical=dict(value=14))
                    send('scroll', source='finger', horizontal=dict(stop=True), vertical=dict(stop=True))
                    return ['axis value 1 5.000', 'axis value 0 14.000', 'axis stop 1', 'axis stop 0']

                for return_to_rail in (False, True):
                    start = rail_log.stat().st_size
                    move(*rail_point)
                    send('scroll', source='finger', horizontal=dict(value=3), vertical=dict(value=-40))
                    wait(lambda: offset() == 0, 'finger scroll returns the rail to its first page')
                    send('scroll', source='finger', horizontal=dict(value=4), vertical=dict(value=40))
                    wait(lambda: offset() == 1, 'the same two-axis gesture scrolls the rail forward')
                    destination(window)
                    if return_to_rail:
                        move(*rail_point)
                    send('scroll', source='finger', horizontal=dict(value=90), vertical=dict(value=40))
                    destination(window)
                    complete_old_scroll()
                    fresh = fresh_scroll()
                    wait(lambda: observed_scroll(start)[-len(fresh):] == fresh,
                         'the first new two-axis app scroll completes')
                    expected = ['axis ticks 1 120', 'axis value 1 15.000', *fresh]
                    observed = observed_scroll(start)
                    actual_offset = offset()
                    passed = observed == expected and actual_offset == 1
                    scroll_work_rail_checks.append(dict(return_to_rail=return_to_rail, offset=actual_offset,
                                                        observed=observed, expected=expected, passed=passed))
                    if passed:
                        record('a rail scroll ends at the original boundary '
                               f'(pointer returns to rail: {return_to_rail})')
                native_keyboard('key', 'Super_L+F12')
                wait(lambda: not guest_control.state()['state'].get('grouped_work'),
                     'grouped work closes before restoring the original app')
                for client in rail_clients:
                    stop(client)
                activate_window_menu(guest_control, session_path, note['id'], native_keyboard)

            if args.browser_pinch:
                def leave_host_surface(*, reenter=None):
                    output = outer_control.state()['state']['outputs'][0]
                    assert output['scale'] == 1
                    left = host_target['x'] - host_target['geometry_offset']['x']
                    right = left + host_target['width']
                    width = output['physical_width']
                    assert left > 8 or width-right > 8, (host_target, output)
                    x = left/2 if left > width-right else (right+width)/2
                    if reenter is not None:
                        move(*reenter, before=(dict(operation='move', x=x, y=150),))
                        return
                    send('move', x=x, y=150)
                    wait(lambda: outer_control.request('metrics')['pointer_window'] != host_target['id'],
                         'the pointer leaves the nested host surface in the outer compositor')

                def launch_click_probe():
                    log = run/'browser-click-probe.log'
                    child = launch(stack, log, [probe], dict(
                        session_env, WAYLAND_DISPLAY=model['wayland_display'], WAYLAND_DEBUG='0',
                        XDG_RUNTIME_DIR=model['runtime']))
                    window = wait(lambda: next((w for w in guest_control.state()['state']['windows']
                                                if w['pid'] == child.pid and w['visible'] and w['buffer']), None),
                                  'the Wayland click probe maps in the browser session')
                    return window, log

                def blur_host_surface():
                    def host_is_active():
                        return any(w['id'] == host_target['id'] and w['active']
                                   for w in outer_control.state()['state']['windows'])

                    wait(host_is_active, 'the nested window has keyboard focus in the outer compositor')
                    send('focus_clear')
                    wait(lambda: not host_is_active(), 'the nested window loses keyboard focus in the outer compositor')

                exercise_browser_pinch(args.browser_pinch, args.browser_pinch_engine, guest_control,
                                       session_path, launch_click_probe, leave_host_surface, blur_host_surface, move,
                                       native_click, native_keyboard, send, result, record,
                                       matrix=args.browser_pinch_matrix, split_cancel=args.browser_pinch_split_cancel,
                                       cancel_boundaries=args.browser_pinch_cancel_boundaries,
                                       check_clock=args.browser_pinch_clock,
                                       clamp_probe=args.chromium_pinch_clamp_probe)

            if args.scroll_lock:
                assert guest_control.state()['state']['outputs'][0]['scale'] == 1
                scroll_log = run/'scroll-lock-probe.log'
                child = launch(stack, scroll_log, [probe, '--scroll'],
                               dict(session_env, WAYLAND_DISPLAY=model['wayland_display'], WAYLAND_DEBUG='0',
                                    XDG_RUNTIME_DIR=model['runtime']))
                window = wait(lambda: next((w for w in guest_control.state()['state']['windows']
                                            if w['pid'] == child.pid and w['title'] == 'Gesture Probe'
                                            and w['visible'] and w['buffer']), None),
                              'the Wayland scroll probe is visible in the normal session')
                native_click(window['x']+window['width']/2, window['y']+window['height']/2)
                exercise_scroll_lock(guest_control, session_path, lock_commands, scroll_log,
                                     window, move, send, native_keyboard, result, record)

            if args.touch:
                def touch_wire(log, suffix):
                    if not log.exists():
                        return []
                    return [line for line in log.read_text().splitlines() if 'wl_touch@' in line and suffix in line]

                def tap_notes(ident):
                    origin = host_target['geometry_offset']
                    offset = note['geometry_offset']
                    send('touch_down', id=ident, x=host_target['x']-origin['x']+note['x']-offset['x']+120,
                         y=host_target['y']-origin['y']+note['y']-offset['y']+180)

                if args.caption_touch:
                    exercise_caption_touch(send, move, native_keyboard, host_target, guest_control, model, result, record,
                                           dual=args.caption_touch_dual, legacy=args.legacy_caption)

                if args.modal_touch:
                    exercise_modal_touch(send, move, native_keyboard, host_target, guest_control, model,
                                         session_path, stack, result, record)
                    wait(lambda: not any(w['title'].startswith('Luma GTK') for w in guest_control.state()['state']['windows']),
                         'GTK modal fixture disconnects')

                if args.shell_touch:
                    def shell_state():
                        try:
                            return json.loads((session_path/'shell-state.json').read_text())
                        except (FileNotFoundError, json.JSONDecodeError):
                            return {}

                    def shell_root(role):
                        return next((w for w in guest_control.state()['state']['windows']
                                     if w.get('shell_panel') == role and w['visible'] and w['buffer']), None)

                    def center(box, window=None):
                        x, y = box['x']+box['width']/2, box['y']+box['height']/2
                        if window:
                            x += window['x']-window['geometry_offset']['x']
                            y += window['y']-window['geometry_offset']['y']
                        return x, y

                    def contact(operation, ident, point):
                        offset = host_target['geometry_offset']
                        send(operation, id=ident, x=host_target['x']-offset['x']+point[0],
                             y=host_target['y']-offset['y']+point[1])

                    def tap(ident, point):
                        contact('touch_down', ident, point)
                        send('touch_up', id=ident)

                    dock = wait(lambda: shell_root('dock'), 'actual Dock window')
                    launcher = wait(lambda: shell_state().get('switcher_ui', {}).get('buttons', {}).get('launcher'),
                                    'Apps geometry')
                    launcher_point = center(launcher, dock)
                    move(*launcher_point)
                    wait(lambda: (metrics := guest_control.request('metrics'))['pointer_window'] == dock['id']
                         and dock['id'] in metrics['presented_windows'], 'the visible Apps point hits the presented Dock')
                    tap(51, launcher_point)
                    wait(lambda: shell_state().get('switcher_ui', {}).get('catalog_popup_native_focused'),
                         'a Wayland tap opens the actual authenticated launcher')
                    native_keyboard('key', 'Escape')
                    wait(lambda: not shell_state().get('catalog_popup_visible'), 'launcher closes')
                    record('native touch opens the Dock Apps popup through the original Shell gesture path')

                    shell_log = session_path/'shell.log'
                    def pointer_buttons():
                        return [line for line in shell_log.read_text().splitlines()
                                if 'wl_pointer@' in line and '.button(' in line]

                    pointer_count = len(pointer_buttons())
                    contact('touch_down', 54, launcher_point)
                    contact('touch_motion', 54, (launcher_point[0]+50, launcher_point[1]))
                    contact('touch_motion', 54, launcher_point)
                    send('touch_up', id=54)
                    contact('touch_down', 55, launcher_point)
                    send('touch_cancel')
                    contact('touch_down', 56, launcher_point)
                    contact('touch_down', 57, launcher_point)
                    send('touch_up', id=57)
                    send('touch_up', id=56)
                    contact('touch_down', 58, launcher_point)
                    time.sleep(.8)  # Exceed the compositor's 700 ms tap limit with a live contact.
                    send('touch_up', id=58)
                    contact('touch_down', 59, launcher_point)
                    move(8, 150)
                    desktop_swipe([(-120, 3)])
                    wait(lambda: state()['active'] == '2' and not visible_notes(), 'workspace changes with tap held')
                    desktop_swipe([(120, 3)])
                    wait(lambda: state()['active'] == '1' and visible_notes(), 'origin workspace returns')
                    send('touch_up', id=59)
                    contact('touch_down', 62, launcher_point)
                    start = time.monotonic()
                    guest_log = session_path/'compositor.log'
                    wait(lambda: any(', 62,' in line for line in touch_wire(guest_log, '.down(')),
                         'guest receives the held tap before the repaint')
                    shell_pid = model['shell_pid']
                    appearance_log = session_path/'appearance'/f'{shell_pid}.json'
                    preference = profile/'config/luma/appearance.json'
                    preference.parent.mkdir(parents=True, exist_ok=True)
                    commits = shell_log.read_text().count('.commit()')
                    write_private_json(preference, {'version': 1, 'scheme': 'dark'})

                    def repainted():
                        try:
                            appearance = json.loads(appearance_log.read_text())
                        except (FileNotFoundError, json.JSONDecodeError):
                            return False
                        return appearance['scheme'] == 'dark' and shell_log.read_text().count('.commit()') > commits

                    wait(repainted, 'real Shell repaints during the held touch', .5)
                    assert time.monotonic()-start < .6
                    send('touch_up', id=62)
                    tap(60, launcher_point)
                    wait(lambda: shell_state().get('switcher_ui', {}).get('catalog_popup_native_focused'),
                         'fresh tap still opens the launcher')
                    wait(lambda: len(pointer_buttons()) >= pointer_count+2, 'Qt receives fresh pointer pair')
                    assert len(pointer_buttons()) == pointer_count+2
                    native_keyboard('key', 'Escape')
                    wait(lambda: not shell_state().get('catalog_popup_visible'), 'fresh launcher closes')
                    record('dragging, cancellation, multi-touch, long hold, workspace changes and repaint emit no Shell button edges')

                    def top():
                        return shell_state().get('top_panel', {})

                    panel = wait(lambda: shell_root('menu_bar'), 'actual menu bar')
                    controls = wait(lambda: top().get('control_button'), 'Controls geometry')
                    tap(52, center(controls, panel))
                    wait(lambda: (v := top().get('control_center', {})).get('native_focused') and v.get('opening'),
                         'real Control Center opens for touch')
                    entry = wait(lambda: top().get('control_center', {}).get('clipboard', {}).get('entry'),
                                 'clipboard entry geometry inside popup')
                    entry_point = center(entry)
                    move(*entry_point)
                    wait(lambda: guest_control.request('metrics')['pointer_window'] == panel['id'],
                         'the committed popup includes the actual Clipboard History entry')
                    tap(53, entry_point)
                    wait(lambda: top().get('control_center', {}).get('clipboard', {}).get('open'),
                         'touch selects a control inside the admitted popup')
                    demo_log = session_path/'demo.log'
                    before_dismiss = len(touch_wire(demo_log, '.down('))
                    tap(61, (note['x']+120, note['y']+180))
                    wait(lambda: not top().get('control_center', {}).get('visible'), 'outside touch dismisses Control Center')
                    assert len(touch_wire(demo_log, '.down(')) == before_dismiss
                    record('native touch opens the menu bar Controls and selects Clipboard History inside its popup')

                demo_log = session_path/'demo.log'
                if args.workspace_touch:
                    exercise_workspace_touch(send, host_target, guest_control, session_path, profile, note, record)

                original_downs = len(touch_wire(demo_log, '.down('))
                original_ups = len(touch_wire(demo_log, '.up('))
                tap_notes(40)
                send('touch_up', id=40)
                wait(lambda: len(touch_wire(demo_log, '.down(')) == original_downs+1
                     and len(touch_wire(demo_log, '.up(')) == original_ups+1,
                     'the ordinary Qt Notes Wayland connection receives the touch')
                native_keyboard('type', '--clearmodifiers', 'Luma touch')
                wait(lambda: (session_path/'input.txt').exists()
                     and (session_path/'input.txt').read_text() == 'Luma touch', 'Qt Notes accepts keyboard after touch')
                record('the standard Wayland session delivers native touch to Qt Notes and accepts typing')

                expected_text = 'Luma touch'
                if args.screen_keyboard:
                    def screen_keys(expanded):
                        session_state = guest_control.state()['state']
                        keys = session_state.get('screen_keyboard', {})
                        if keys.get('expanded') != expanded:
                            return None
                        return next(((w, keys) for w in session_state['windows']
                                     if w.get('shell_panel') == 'screen_keyboard' and w['visible']
                                     and w['buffer'] and [w['width'], w['height']] == keys['size']), None)

                    def tap_panel(window, x, y):
                        outer = host_target['geometry_offset']
                        inner = window['geometry_offset']
                        send('touch_down', id=50, x=host_target['x']-outer['x']+window['x']-inner['x']+x,
                             y=host_target['y']-outer['y']+window['y']-inner['y']+y)
                        send('touch_up', id=50)

                    window, _ = wait(lambda: screen_keys(False), 'actual keyboard pill appears')
                    tap_panel(window, window['width']/2, window['height']/2)
                    window, model = wait(lambda: screen_keys(True), 'touch alone opens the keyboard')
                    key = next(k for k in model['keys'] if k['label'] == 'x' and k['enabled'])
                    tap_panel(window, (key['x']+key['span']/2)*window['width']/model['columns'],
                              (key['row']+.5)*window['height']/model['rows'])
                    expected_text += 'x'
                    wait(lambda: (session_path/'input.txt').read_text() == expected_text,
                         'touching an on-screen key edits the original Qt Notes')
                    assert len(touch_wire(demo_log, '.down(')) == original_downs+1
                    record('direct Wayland touch opens the screen keyboard and types into Notes')

                # Lock shortcuts require a registered Shell. On a mixed-scale
                # display Notes can accept input before the Shell has mapped.
                wait(lambda: any(w.get('shell_panel') == 'menu_bar' and w['visible'] and w['buffer']
                                 for w in guest_control.state()['state']['windows']),
                     'Shell is ready before the held-touch lock test', 25)
                tap_notes(41)
                wait(lambda: len(touch_wire(demo_log, '.down(')) == original_downs+2,
                     'Qt sees a new held touch before lock')
                native_keyboard('key', 'Super_L+l')
                wait(lambda: guest_control.request('metrics')['session_lock'] == 'locked', 'real guest seat locks')
                wait(lambda: len(touch_wire(demo_log, '.cancel(')) == 1, 'locking cancels the framed Qt contact')
                compositor_log = session_path/'compositor.log'
                host_ups = len(touch_wire(compositor_log, '.up('))
                send('touch_up', id=41)
                tap_notes(42)
                send('touch_up', id=42)
                wait(lambda: len(touch_wire(compositor_log, '.up(')) >= host_ups+2,
                     'the locked guest has read both releases from the host')
                assert len(touch_wire(demo_log, '.down(')) == original_downs+2
                assert len(touch_wire(demo_log, '.up(')) == original_ups+1
                assert (session_path/'input.txt').read_text() == expected_text
                record('session lock cancels the held Qt stream and blocks later touch from the same host')

        result['reference_after'] = [path_identity(path) for path in reference]
        assert before == result['reference_after'], 'reference display paths changed during the isolated run'
        assert all(digest(path) == result['source_sha256'][name] for name, path in source_files.items())
        assert all(row['passed'] for row in swipe_checks), swipe_checks
        assert all(row['passed'] for row in scale_checks), scale_checks
        assert all(row['passed'] for row in app_gesture_checks), app_gesture_checks
        assert all(row['passed'] for row in app_layout_checks), app_layout_checks
        assert all(row['passed'] for row in app_button_checks), app_button_checks
        assert all(row['passed'] for row in app_overlay_checks), app_overlay_checks
        assert all(row['passed'] for row in scroll_projection_checks), scroll_projection_checks
        assert all(row['passed'] for row in scroll_interleaved_checks), scroll_interleaved_checks
        assert all(row['passed'] for row in scroll_layout_checks), scroll_layout_checks
        assert all(row['passed'] for row in scroll_focus_checks), scroll_focus_checks
        assert all(row['passed'] for row in scroll_workspace_checks), scroll_workspace_checks
        assert all(row['passed'] for row in scroll_host_focus_checks), scroll_host_focus_checks
        assert all(row['passed'] for row in scroll_overview_checks), scroll_overview_checks
        assert all(row['passed'] for row in scroll_switcher_checks), scroll_switcher_checks
        assert all(row['passed'] for row in scroll_work_rail_checks), scroll_work_rail_checks
        if args.scroll_lock:
            locked_scroll = result['finger_scroll_lock']
            assert all(row['passed'] for row in locked_scroll), locked_scroll
        if args.browser_pinch_matrix:
            rollback = result['browser_pinch']['rollback_cases']
            assert len(rollback) == 8 + int(args.browser_pinch_cancel_boundaries), rollback
            next_failures = [case['next_pinch_error'] for case in rollback if 'next_pinch_error' in case]
            assert not next_failures, f'new pinch failed after cancellation: {", ".join(next_failures)}'
        if args.browser_pinch_clock:
            rollback = result['browser_pinch']['rollback_cases']
            assert all(case['clock_window']['passed'] for case in rollback), 'browser pinch clock mismatch'
        if args.require_browser_pinch_rollback:
            rollback = result['browser_pinch']['rollback_cases']
            failed = [f"{case['trigger']} from {case['before']['scale']}x" for case in rollback if not case['passed']]
            assert not failed, f'browser did not restore the viewport after {", ".join(failed)}'
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        if bundle:
            record_bundle_seal(result, *args.installed_bundle, product, bundle)
        (run/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    if not result['passed']:
        raise RuntimeError(result.get('seal_error', 'Installed bundle changed during gesture verification'))


if __name__ == '__main__':
    main()
