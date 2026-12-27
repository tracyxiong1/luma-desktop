#!/usr/bin/env python3
"""Exercise X11 file drags across real native root, popup and subsurface boundaries."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile

from control_client import ControlClient
from validation import DesktopTarget, owned_process, source_digests, verification_root, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
CLIENT = 'tests/clients/xdnd_site_probe.c'
DRIVERS = (CLIENT, 'scripts/verify-x11-drop-sites.py', 'scripts/verify-session-profile.py',
           'scripts/validation.py', 'scripts/validation_dock.py', 'scripts/validation_remote.py',
           'scripts/control_client.py', 'scripts/verify-remote-input-integration.py')


def build(base):
    scanner = ROOT/'.local/sysroot/usr/bin/wayland-scanner'
    xml = ROOT/'.local/qt-sdk/share/qt6/wayland/protocols/xdg-shell/xdg-shell.xml'
    for mode, name in [('client-header', 'xdg-shell-client.h'), ('private-code', 'xdg-shell.c')]:
        subprocess.run([scanner, mode, xml, base/name], check=True)
    binary = base/'xdnd-site-probe'
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', ROOT/'.local/sysroot/usr/include',
                    '-I', base, ROOT/CLIENT, base/'xdg-shell.c', '-l:libwayland-client.so.0', '-o', binary], check=True)
    return binary


def exercise(desk, client, payload, case, checks):
    run, control = desk.run, desk.control

    def events():
        assert client.poll() is None, client.returncode
        return (run/'site-events.log').read_text().splitlines()

    def command(op):
        previous = len(events())
        client.stdin.write((op+'\n').encode())
        client.stdin.flush()
        wait(lambda: 'done '+op in events()[previous:], 'native surface sync after '+op)

    def window(window_id):
        return next(w for w in desk.state()['windows'] if w['id'] == window_id)

    def tile(pid, side):
        # GTK's drag icon shares the source PID. Pin the original application window.
        window_id = wait(lambda: next((w['id'] for w in desk.state()['windows']
                                       if w['pid'] == pid and w['role'] == 'application'
                                       and w['visible'] and w['buffer']), None), 'fixture mapped')
        activate_window_menu(control, run, window_id, desk.send, operation='tile_'+side)
        wait(lambda: (w := window(window_id)).get('tile') == side and not w['layout_pending'], 'fixture tiled')
        return window_id

    source = tile(desk.session['x11_pid'], 'right')
    receiver = tile(client.pid, 'left')
    assert window(source)['backend'] == 'x11' and window(receiver)['backend'] == 'wayland'
    root = window(receiver)
    bounds = {k: root[k] for k in ('x', 'y', 'width', 'height')}
    width = bounds['width']
    assert width > 192 and bounds['height'] > 150, bounds
    px = width - 192

    def gtk():
        return HELPERS['read'](run/'x11-state.json')

    def drag(name, x, y, origin=(0, 0), change=None):
        start, offset = gtk(), len(events())
        geom = HELPERS['read'](run/'x11-geometry.json')['file_drag_source']
        sx, sy = desk.hit_point(window(source), dict(zip(('x', 'y', 'width', 'height'), geom)))
        dest = desk.hit_point(window(receiver), dict(x=origin[0]+x, y=origin[1]+y, width=0, height=0))
        check = dict(surface=name, change=change, destination=dest, root=bounds, passed=False)
        checks.append(check)
        desk.send('mousemove', sx, sy)
        wait(lambda: control.request('metrics')['pointer_window'] == source, 'pointer reaches the original X11 window')
        desk.send('mousedown', 1)
        wait(lambda: control.request('metrics')['pointer_internal_pressed_count'] == 1, 'physical press routed')
        for dx in (8, 16, 24, 32):
            desk.send('sleep', .06, 'mousemove', sx+dx, sy)
            if gtk()['file_drags_started'] > start['file_drags_started']:
                break
        wait(lambda: gtk()['file_drags_started'] == start['file_drags_started']+1, 'one real X11 drag started')
        desk.send('sleep', .10, 'mousemove', *dest)
        entered = f'enter {name} {x} {y}'
        wait(lambda: gtk()['file_drag_accepted'] and entered in events()[offset:], 'both sides accept '+entered)
        if change:
            assert window(receiver)['popup_count'] == 1
            command(change)
            if change == 'close':
                assert window(receiver)['popup_count'] == 0
            elif change == 'resize':
                assert 'repositioned 1' in events()[offset:] and f'popup {px} 30 124 120' in events()[offset:]
        current = window(receiver)
        assert all(current[k] == v for k, v in bounds.items()), bounds
        assert 'drop' not in events()[offset:] and gtk()['file_drag_reads'] == start['file_drag_reads']
        assert control.request('metrics')['pointer_internal_pressed_count'] == 1
        desk.send('mouseup', 1)
        wait(lambda: gtk()['file_drags_finished'] == start['file_drags_finished']+1, 'the original gesture ended')
        command('sync')
        lines = events()[offset:]
        reads = gtk()['file_drag_reads'] - start['file_drag_reads']
        check.update(events=lines, reads=reads)
        assert gtk()['file_drags_started'] == start['file_drags_started']+1
        expected = int(change != 'resize')
        assert [line for line in lines if line.startswith('enter ')] == [entered], check
        assert reads == lines.count('drop') == expected, check
        received = [line for line in lines if line.startswith('read ')]
        assert received == [f'read {payload.stat().st_size}']*expected, check
        check['passed'] = True

    if case in ('all', 'hint'):
        command('hint')
        assert f'popup {width-102} 30 144 120' in events() and window(receiver)['popup_count'] == 1
        drag('root', 130, 110, change='close')
    if case in ('all', 'resize'):
        command('popup')
        assert f'popup {px} 30 144 120' in events() and window(receiver)['popup_count'] == 1
        drag('popup', 70, 65, (px, 30))
        command('child')
        drag('child', 45, 24, (px+20, 58))
        command('remove')
        # The point stays inside the popup and the parent's union never changes.
        drag('popup', 70, 65, (px, 30), 'resize')
        command('close')
    drag('root', 130, 110)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--profile', choices=('release', 'debug'), default='release')
    parser.add_argument('--case', choices=('all', 'hint', 'resize'), default='all')
    args = parser.parse_args()
    target = DesktopTarget(HELPERS, args.installed_bundle)
    base = Path(tempfile.mkdtemp(prefix='x11-drop-sites-', dir=verification_root(ROOT)))
    print(base, flush=True)
    home, run, payload = base/'home', base/'session', base/'uris'
    home.mkdir(mode=0o700)
    path = home/'Sample file.txt'
    path.write_text('Isolated drop site probe')
    payload.write_bytes((path.as_uri()+'\r\n').encode('ascii'))

    def hashes():
        return source_digests(ROOT, target.root, drivers=DRIVERS, runtime=('tests/clients/gtk_probe.py',))

    result = dict(passed=False, case=args.case, input_mode='authenticated RFB', checks=[], sources=hashes())
    try:
        binary = build(base)
        env = dict(LUMA_GTK_FILE_DRAG_PATH=str(payload), LUMA_COMPOSITOR_LOG=os.environ.get(
            'LUMA_COMPOSITOR_LOG', 'info,smithay::xwayland::xwm::xdnd_import=debug'))
        with target.launch(run, home, base/'profile', demo=False, remote=True, extra_env=env,
                           extra_args=['--profile', args.profile, '--with-x11']) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            child_env = dict(XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'])
            with (ControlClient(session['runtime']) as control,
                  (run/'site-events.log').open('wb') as log, (run/'site-stderr.log').open('wb') as errors,
                  owned_process([binary, payload], env=child_env, stdin=subprocess.PIPE, stdout=log, stderr=errors) as client):
                desk = HELPERS['Desktop'](run, session, control, RemoteInput(session, run, control))
                try:
                    with closing(client.stdin):
                        exercise(desk, client, payload, args.case, result['checks'])
                    assert client.wait(timeout=3) == 0
                    assert path.read_text() == 'Isolated drop site probe'
                finally:
                    desk.remote.close(control)
        result['passed'] = True
    except Exception as error:
        result['error'] = type(error).__name__
        if isinstance(error, AssertionError):
            result['error'] += ' ' + str(error)
        raise
    finally:
        try:
            target.check_seal(result)
            result['sources_unchanged'] = hashes() == result['sources']
            assert result['sources_unchanged']
        except Exception:
            result['passed'] = False
            raise
        finally:
            (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
