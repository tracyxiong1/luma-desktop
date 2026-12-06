#!/usr/bin/env python3
"""Verify every menu-bar visibility mode through the live Appearance page."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import sys
import tempfile

from control_client import ControlClient
from profile_record import write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
MODES = ('always', 'desktop', 'fullscreen', 'never')
SETTINGS = 'org.luma.Settings'
FRAME = ('x', 'y', 'width', 'height')


def exercise(desk, profile, restart, record):
    def state():
        return desk.state()

    def output():
        return state()['outputs'][0]

    def bar():
        return next((w for w in state()['windows'] if w['shell_panel'] == 'menu_bar' and w['buffer']), None)

    def shown(desired):
        wait(lambda: (panel := bar()) and
             (panel['id'] in desk.control.request('metrics')['presented_windows']) is desired,
             'the menu bar is in the displayed frame' if desired else 'the menu bar leaves the displayed frame')

    def move(y):
        primary = output()
        scale = primary['scale']
        desk.send('mousemove', round((primary['x'] + primary['width']/2)*scale),
                  round((primary['y'] + y)*scale))

    def activate(window, operation='activate'):
        activate_window_menu(desk.control, desk.run, window['id'], desk.send, operation=operation)
        if state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
            wait(lambda: not state()['dock_keyboard']['active'], 'the actual Dock entry is closed')

    preference = profile / 'config/luma/appearance.json'
    if restart:
        wait(lambda: state().get('menu_bar_auto_hide') == 'always', 'a new Shell applies the saved mode')
        move(96)
        shown(False)
        assert output()['work_area']['y'] == output()['y']
        move(1)
        shown(True)
        assert SESSION['read'](preference)['reduce_motion'] is True
        record('a new session restores the saved visibility mode and the unreserved top edge')
        return

    move(96)
    shown(True)
    assert state().get('menu_bar_auto_hide', 'fullscreen') == 'fullscreen'
    assert output()['work_area']['y'] == output()['y'] + 28
    assert 'menu_bar_auto_hide' not in SESSION['read'](preference)
    record('the existing profile keeps desktop reservation and the fullscreen-only default')

    note = desk.open_app('Luma Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
    settings = desk.open_app('System Settings', SETTINGS)
    activate(note, 'maximize')

    def original_note():
        return next(w for w in state()['windows'] if w['id'] == note['id'])

    def ui():
        return SESSION['read'](desk.run / 'display-settings.json')['ui']

    def choose(mode):
        activate(settings)
        desk.send('key', 'ctrl+f')
        wait(lambda: ui()['finder']['field']['focused'], 'Settings search receives focus')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', 'hide menu bar')
        wait(lambda: ui()['finder']['names'][:1] == ['Hide menu bar'],
             'Settings finds the menu bar visibility preference')
        desk.send('key', 'Return')
        wait(lambda: ui()['section'] == 'appearance' and ui()['menu_bar_auto_hide_control']['focused'],
             'Appearance focuses the real menu bar setting')
        desk.send('key', 'space')
        wait(lambda: ui()['menu_bar_auto_hide_popup'], 'the menu bar mode choices open')
        target = MODES.index(mode)
        for _ in MODES:
            old = ui()['menu_bar_auto_hide_highlighted']
            if old == target:
                break
            desk.send('key', 'Down' if old < target else 'Up')
            wait(lambda: ui()['menu_bar_auto_hide_highlighted'] != old, 'the keyboard advances the actual choice')
        assert ui()['menu_bar_auto_hide_highlighted'] == target
        desk.send('key', 'Return')
        wait(lambda: ui()['menu_bar_auto_hide'] == mode and state()['menu_bar_auto_hide'] == mode,
             'Settings and compositor apply the same mode')
        saved = SESSION['read'](preference)
        assert saved.get('menu_bar_auto_hide', 'fullscreen') == mode and saved['reduce_motion'] is True
        assert desk.control.request('set_menu_bar_auto_hide', mode='never')['reason'] == 'shell_registration_required'

    def check_bar(hidden):
        move(96)
        shown(not hidden)
        move(1)
        shown(True)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == bar()['id'],
             'the real pointer reaches the menu bar surface')
        move(96)
        shown(not hidden)

    for mode in ('desktop', 'never', 'fullscreen', 'always'):
        choose(mode)
        hide_desktop = mode in ('desktop', 'always')
        hide_fullscreen = mode in ('fullscreen', 'always')
        reservation = 0 if hide_desktop else 28

        def settled():
            area = output()['work_area']
            note_view = original_note()
            return (area['y'] == output()['y'] + reservation
                    and note_view['maximized'] and not note_view['layout_pending']
                    and all(note_view[key] == area[key] for key in FRAME))

        wait(settled, 'the live maximized Notes window matches the newly reserved work area')
        check_bar(hide_desktop)
        activate(note)
        if mode == 'always':
            desk.send('key', 'Super_L+F2')
            wait(lambda: state()['dock_keyboard'].get('panel') == 'menu_bar', 'the hidden desktop bar accepts keyboard entry')
            shown(True)
            desk.send('key', 'Escape')
            wait(lambda: original_note()['active'], 'Escape restores the original desktop window')
            shown(False)
            record('Super+F2 borrows the hidden desktop bar and Escape restores the app')
        desk.send('key', 'F11')
        wait(lambda: original_note()['fullscreen'] and not original_note()['layout_pending'],
             'the original Notes window commits fullscreen')
        assert tuple(original_note()[key] for key in FRAME) == tuple(output()[key] for key in FRAME)
        check_bar(hide_fullscreen)
        desk.send('key', 'F11')
        wait(settled, 'exiting fullscreen restores the current maximized work area')
        record(f'{mode} applies the matching desktop work area and fullscreen visibility to the same window')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    args = parser.parse_args()
    target = Path(tempfile.mkdtemp(prefix='menu-bar-auto-hide-', dir=ROOT / '.local/verification'))
    print(target, flush=True)
    home, profile = target / 'home', target / 'profile'
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    preference = profile / 'config/luma/appearance.json'
    preference.parent.mkdir(mode=0o700)
    write_private_json(preference, dict(version=1, scheme='light', reduce_motion=True))
    store, name = args.installed_bundle
    release = Releases(Path(store))
    product, manifest = release.validate(name)
    launcher = [sys.executable, '-B', str(ROOT / 'scripts/releasectl.py'), '--store', str(release.store),
                'launch', '--bundle', name, '--']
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
            with SESSION['launch'](run, home, profile, remote=args.remote_input, demo=False,
                                   session_root=product, launcher=launcher, extra_args=('--profile', 'release')
                                   ) as (_, session):
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve().is_relative_to(product)
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        if remote and phase == 'change':
                            remote.configure_output(1080, 720, 1.5)
                            wait(lambda: control.state()['state']['outputs'][0]['scale'] == 1.5,
                                 'the remote primary commits 1.5×')
                        desk = SESSION['Desktop'](run, session, control, remote)
                        exercise(desk, profile, phase == 'restart', record)
                    finally:
                        if remote:
                            remote.close(control)
        assert [path_identity(path) for path in references] == before
        assert release.validate(name) == (product, manifest)
        result['passed'] = True
    finally:
        (target / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
