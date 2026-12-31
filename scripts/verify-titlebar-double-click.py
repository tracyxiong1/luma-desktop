#!/usr/bin/env python3
"""Verify the live title bar preference on Qt and server-decorated XWayland."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
ACTIONS = ('fill', 'minimize', 'none')
FRAME = ('x', 'y', 'width', 'height')
LABEL = 'Double-click title bar'


def exercise(desk, client, preference, restart, record):
    def state():
        return desk.state()

    def metrics():
        return desk.control.request('metrics')

    def window(identity):
        return next((w for w in state()['windows'] if w['id'] == identity), None)

    def frame(identity):
        return tuple(window(identity)[key] for key in FRAME)

    def create_x11(title, *, minimized_allowed=True):
        xid = client.create(title)
        env = dict(os.environ, DISPLAY=desk.session['xwayland_display'],
                   XAUTHORITY=desk.session['xwayland_authority'])
        # Request every decoration and optionally disable the minimize function.
        functions = 1 if minimized_allowed else 1 | (1 << 3)
        subprocess.run(['xprop', '-id', str(xid), '-f', '_MOTIF_WM_HINTS', '32c',
                        '-set', '_MOTIF_WM_HINTS', f'3, {functions}, 1, 0, 0'],
                       env=env, check=True, timeout=5)
        client.map(xid)
        row = wait(lambda: next((w for w in state()['windows']
                                if w.get('x11_id') == xid and w['visible'] and w['buffer']), None),
                   'the real decorated X11 client is presented')
        assert row['height'] == 230 and row['width'] == 300, row
        return row['id']

    def activate(identity, operation='activate'):
        activate_window_menu(desk.control, desk.run, identity, desk.send, operation=operation)
        if state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
            wait(lambda: not state()['dock_keyboard']['active'], 'Dock focus is released')
        wait(lambda: window(identity) and window(identity)['active'], 'the original window becomes active')

    def title(identity):
        row = window(identity)
        scale = state()['outputs'][0]['scale']
        if row.get('x11_id'):
            return round((row['x'] + 120) * scale), round((row['y'] + 15) * scale)
        drag = wait(lambda: SESSION['read'](desk.run / 'qt-ime.json').get('chrome', {}).get('chrome', {}).get('drag'),
                    'the original Qt title drag area is laid out')
        offset = row['geometry_offset']
        return (round((row['x'] - offset['x'] + drag['x'] + drag['width'] / 2) * scale),
                round((row['y'] - offset['y'] + drag['y'] + drag['height'] / 2) * scale))

    def move_to_title(identity):
        x, y = title(identity)
        desk.send('mousemove', x, y)
        wait(lambda: metrics()['pointer_window'] == identity, 'the real pointer hits the original title bar')

    def double_click(identity):
        move_to_title(identity)
        desk.send('sleep', .45, 'click', 1, 'sleep', .07, 'click', 1)

    def minimized(identity):
        return window(identity)['minimized'] and identity not in metrics()['presented_windows']

    def stays_floating(identity, before, label):
        end = time.monotonic() + .32
        while time.monotonic() < end:
            assert not window(identity)['minimized'] and not window(identity)['maximized'], label
            assert frame(identity) == before, label
            time.sleep(.04)

    note_id = wait(lambda: next((w['id'] for w in state()['windows']
                                if w['pid'] == desk.session['demo_pid'] and w['buffer'] and w['visible']), None),
                   'the live Qt Notes window appears')
    x11_id = create_x11('Luma title bar verification')
    if restart:
        wait(lambda: state().get('title_bar_double_click') == 'minimize', 'the new Shell reapplies the saved title action')
        for identity in (note_id, x11_id):
            activate(identity)
            double_click(identity)
            wait(lambda: minimized(identity), 'the restored preference minimizes the new session window')
        assert SESSION['read'](preference)['reduce_motion'] is True
        record('a new session applies the saved action on both title bar implementations')
        return

    def check_fill(identity):
        activate(identity)
        before = frame(identity)
        work_area = state()['outputs'][0]['work_area']
        double_click(identity)
        wait(lambda: window(identity)['maximized'] and not window(identity)['layout_pending']
             and frame(identity) == tuple(work_area[key] for key in FRAME),
             'double-click fills the work area on the same window')
        double_click(identity)
        wait(lambda: not window(identity)['maximized'] and not window(identity)['layout_pending']
             and frame(identity) == before, 'a second double-click restores the original geometry')

    assert 'title_bar_double_click' not in SESSION['read'](preference)
    for identity in (note_id, x11_id):
        check_fill(identity)
    record('legacy settings fill and restore both Qt and X11 windows using the real work area')

    settings = desk.open_app('System Settings', 'org.luma.Settings')

    def ui():
        return SESSION['read'](desk.run / 'display-settings.json').get('ui', {})

    def choose(action):
        if not window(settings['id'])['active']:
            activate(settings['id'])
        # A mapped window can precede presentation and the Qt focus event.
        wait(lambda: (owner := window(settings['id'])) and owner['active']
             and not owner['layout_pending'] and owner['id'] in metrics()['presented_windows']
             and (view := ui()).get('native_focused')
             and view.get('finder', {}).get('field', {}).get('enabled'),
             'Settings is presented and has native keyboard focus before search')
        desk.send('key', 'ctrl+f')
        wait(lambda: ui()['finder']['field']['focused'], 'Settings search receives focus')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', 'double-click title bar')
        wait(lambda: ui()['finder']['names'][:1] == [LABEL], 'Settings finds the title bar preference')
        desk.send('key', 'Return')
        wait(lambda: ui()['section'] == 'appearance' and ui()['title_bar_double_click_control']['focused'],
             'search focuses the real title bar preference')
        desk.send('key', 'space')
        wait(lambda: ui()['title_bar_double_click_popup'], 'the real action choices open')
        target = ACTIONS.index(action)
        for _ in ACTIONS:
            old = ui()['title_bar_double_click_highlighted']
            if old == target:
                break
            desk.send('key', 'Down' if old < target else 'Up')
            wait(lambda: ui()['title_bar_double_click_highlighted'] != old, 'the keyboard advances the choice')
        assert ui()['title_bar_double_click_highlighted'] == target
        desk.send('key', 'Return')
        wait(lambda: ui()['title_bar_double_click'] == action and state()['title_bar_double_click'] == action,
             'Settings and compositor apply the same choice')
        saved = SESSION['read'](preference)
        assert saved.get('title_bar_double_click', 'fill') == action and saved['reduce_motion'] is True

    choose('none')
    assert desk.control.request('set_title_bar_double_click', action='minimize')['reason'] == 'shell_registration_required'
    for identity in (note_id, x11_id):
        activate(identity)
        before = frame(identity)
        double_click(identity)
        stays_floating(identity, before, 'No action preserves the original floating window')
    record('No action is live on both existing windows and only the registered Shell can change the compositor mode')

    choose('fill')
    for identity in (note_id, x11_id):
        check_fill(identity)
    record('explicitly selecting Fill restores work-area behavior without restarting either window')

    choose('minimize')
    for identity in (note_id, x11_id):
        activate(identity)
        before = frame(identity)
        move_to_title(identity)
        desk.send('click', 1)
        stays_floating(identity, before, 'a single click cannot minimize a window')
        double_click(identity)
        wait(lambda: minimized(identity), 'the correct existing window minimizes and leaves the frame')
        activate(identity)
        wait(lambda: not window(identity)['minimized'] and identity in metrics()['presented_windows'],
             'the same window restores from the real Dock')
        assert frame(identity) == before
    record('Minimize takes two clicks, withdraws both kinds of window and preserves their Dock return geometry')

    blocked = create_x11('Luma title bar without minimize', minimized_allowed=False)
    activate(blocked)
    before = frame(blocked)
    double_click(blocked)
    stays_floating(blocked, before, 'the X11 client deliberately disables minimize through its Motif function mask')
    record('the server caption respects a live X11 client that disables the minimize function')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    args = parser.parse_args()
    target = Path(tempfile.mkdtemp(prefix='title-bar-double-click-', dir=ROOT / '.local/verification'))
    print(target, flush=True)
    home, profile = target / 'home', target / 'profile'
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    preference = profile / 'config/luma/appearance.json'
    preference.parent.mkdir(mode=0o700)
    write_private_json(preference, dict(version=1, scheme='light', reduce_motion=True))
    product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, bundle=manifest,
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), checks=[])

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    try:
        for phase in ('change', 'restart'):
            run = target / phase
            with launch(run, home, profile, remote=args.remote_input,
                        extra_args=('--profile', 'release', '--with-x11')) as (_, session):
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve().is_relative_to(product)
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    client = X11Windows(session['xwayland_display'], session['xwayland_authority'])
                    try:
                        desk = SESSION['Desktop'](run, session, control, remote)
                        if remote:
                            remote.configure_output(1080, 720, 1.5)
                            wait(lambda: desk.state()['outputs'][0]['scale'] == 1.5, 'the primary commits 1.5×')
                        exercise(desk, client, preference, phase == 'restart', record)
                    finally:
                        client.close()
                        if remote:
                            remote.close(control)
        assert [path_identity(path) for path in references] == before
        assert SESSION['installed_launch'](*args.installed_bundle)[:2] == (product, manifest)
        result['passed'] = True
    finally:
        (target / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
