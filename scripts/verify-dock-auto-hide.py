#!/usr/bin/env python3
"""Verify Dock auto-hide through the live Settings and compositor input paths."""
import argparse
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time

from application_model import install_fixture_entry
from control_client import ControlClient
from profile_record import write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import wait
from validation_dock import bottom_dock_width, side_dock_height, activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
NOTES = 'org.luma.Probe'
SETTINGS = 'org.luma.Settings'
CHROME = 'org.luma.DockAutoHideChrome.desktop'


def exercise(desk, profile, phase, record, *, chrome, dual_output, position):
    title, app_id, desktop_id = (('Google Chrome', 'google-chrome', CHROME) if chrome
                                 else ('Luma Notes', NOTES, 'org.luma.Notes.desktop'))
    def state():
        return desk.state()

    def output():
        return state()['outputs'][0]

    def dock():
        return next((w for w in state()['windows'] if w['shell_panel'] == 'dock' and w['buffer']), {})

    def ui():
        return SESSION['read'](desk.run/'display-settings.json')['ui']

    def shell_ui():
        return SESSION['read'](desk.run/'shell-state.json').get('switcher_ui', {})

    def application():
        return desk.window(app_id) or {}

    def maximize():
        app = open_app(title, app_id, desktop_id=desktop_id)
        to_content()
        desk.send('key', 'Super_L+F6')
        wait(lambda: state()['dock_keyboard']['active'] and dock().get('visible'),
             'real keyboard entry reveals the Dock regardless of its preference')
        desk.send('key', 'Escape')
        wait(lambda: application().get('active'), 'keyboard leave returns to the original app')
        # Refresh the original row's presented hitboxes before the shared
        # menu helper reads them, including on the auto-hide restart.
        to_edge()
        wait_dock(True)
        activate_window_menu(desk.control, desk.run, app['id'], desk.send, operation='maximize')
        wait(lambda: application().get('maximized') and not application()['layout_pending'],
             'the original window commits maximize')
        if state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
            wait(lambda: not state()['dock_keyboard']['active'], 'leave the menu navigation after maximizing')
        to_content()
        return app['id']

    def move(x, y):
        scale = output()['scale']
        desk.send('mousemove', round(x * scale), round(y * scale))

    def to_edge():
        out = output()
        if position == 'bottom':
            move(out['x'] + out['width']/2, out['y'] + out['height'] - 2)
        else:
            x = out['x'] + (2 if position == 'left' else out['width'] - 2)
            move(x, out['y'] + (28 + out['height'])/2)

    def dock_geometry(out):
        if position == 'bottom':
            snapshot = desk.state()
            width = bottom_dock_width(snapshot, out['width'])
            thickness = snapshot.get('dock_bottom_thickness', 88)
            return (out['x']+(out['width']-width)//2, out['y']+out['height']-snapshot.get('dock_bottom_edge_inset', 16)-thickness, width, thickness)
        height = side_dock_height(desk.state(), out['height'])
        inset = 16 if position == 'left' else out['width']-104
        return (out['x']+inset, out['y']+28+(out['height']-28-height)//2, 88, height)

    def to_content():
        out = output()
        move(out['x'] + out['width']/2, out['y'] + 80)

    def wait_dock(visible):
        return wait(lambda: item if (item := dock()).get('visible') is visible else None,
                    'Dock is presented' if visible else 'Dock is hidden')

    def open_app(title, app_id, **options):
        if not dock().get('visible'):
            to_edge()

        def ready():
            panel = dock()
            view = shell_ui()
            launcher = view.get('buttons', {}).get('launcher', {})
            if (not panel.get('visible') or not launcher.get('visible') or not launcher.get('enabled')
                    or view.get('dock_scroll', {}).get('vertical', False) != (position != 'bottom')):
                return False
            if tuple(panel[key] for key in ('x', 'y', 'width', 'height')) != dock_geometry(output()):
                return False
            if panel['id'] in desk.control.request('metrics')['presented_windows']:
                return panel, launcher

        panel, launcher = wait(ready, 'the revealed Dock presents the Launcher for the configured edge')
        offset = panel['geometry_offset']
        move(panel['x']-offset['x']+launcher['x']+launcher['width']/2,
             panel['y']-offset['y']+launcher['y']+launcher['height']/2)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == panel['id'],
             'the projected Launcher coordinate hits the presented Dock')
        return desk.open_app(title, app_id, **options)

    def work_area(auto_hide, window_id):
        def current():
            out, window = output(), application()
            if state().get('dock_auto_hide') is not auto_hide or window.get('id') != window_id:
                return None
            area = out['work_area']
            reserve = 0 if auto_hide else 120
            if not auto_hide and position == 'bottom':
                reserve = 16 + state().get('dock_bottom_edge_inset', 16) + state().get('dock_bottom_thickness', 88)
            expected = dict(x=out['x']+(reserve if position == 'left' else 0), y=out['y']+28,
                            width=out['width']-(0 if position == 'bottom' else reserve),
                            height=out['height']-28-(reserve if position == 'bottom' else 0))
            if (area == expected and not window['layout_pending']
                    and all(window[key] == area[key] for key in ('x', 'y', 'width', 'height'))):
                return area
        return wait(current, 'the maximized window matches the actual work area')

    def set_preference(desired):
        open_app('System Settings', SETTINGS)
        wait(lambda: SESSION['read'](desk.run/'display-settings.json')
             and desk.window(SETTINGS)['active'] and ui()['native_focused'], 'live Settings is focused')
        desk.send('key', 'ctrl+f')
        wait(lambda: ui()['finder']['field']['focused'], 'the real Settings search gets focus')
        desk.send('type', '--clearmodifiers', '--', 'automatically hide the dock')
        wait(lambda: ui()['finder']['names'][:1] == ['Automatically hide the Dock'],
             'Settings finds the exact Dock preference')
        desk.send('key', 'Return')
        wait(lambda: ui()['section'] == 'appearance' and ui()['dock_auto_hide_control']['focused'],
             'Settings opens Appearance and focuses the actual preference')
        for _ in range(15):
            view = ui()
            box = view['dock_auto_hide_control']
            viewport = view['viewport']
            if box['y'] >= viewport['y'] and box['y'] + box['height'] <= view['window_height']:
                break
            window = desk.window(SETTINGS)
            move(window['x'] - window['geometry_offset']['x'] + viewport['x'] + viewport['width']/2,
                 window['y'] - window['geometry_offset']['y'] + viewport['y'] + viewport['height']/2)
            previous = view['content_y']
            desk.send('click', 5)
            wait(lambda: ui()['content_y'] != previous, 'scroll the actual Appearance page')
            wait(lambda: not ui()['scrolling'], 'Appearance scrolling settles')
        else:
            raise AssertionError('Dock setting did not scroll into view')
        assert ui()['dock_auto_hide'] is not desired
        desk.click(desk.window(SETTINGS), box)
        wait(lambda: ui()['dock_auto_hide'] is desired and state()['dock_auto_hide'] is desired,
             'the saved preference is applied to the compositor')
        configuration = SESSION['read'](profile/'config/luma/appearance.json')
        assert configuration.get('dock_auto_hide', False) is desired
        assert configuration.get('dock_position', 'bottom') == position

    def fullscreen_reveal(window_id, verify_drag=True):
        activate_window_menu(desk.control, desk.run, window_id, desk.send)
        to_content()
        desk.send('key', 'F11')
        wait(lambda: application().get('fullscreen') and not application()['layout_pending'],
             'the app is actually fullscreen')
        wait_dock(False)

        to_edge()
        wait(lambda: desk.control.request('metrics')['pointer_window'] == window_id,
             'the fullscreen app receives the pointer at its edge before the dwell')
        assert not dock().get('visible')
        to_content()
        time.sleep(.55)
        assert not dock().get('visible')
        if verify_drag:
            desk.send('mousedown', 1)
            try:
                to_edge()
                time.sleep(.55)
                assert not dock().get('visible')
                assert desk.control.request('metrics')['pointer_window'] == window_id
            finally:
                desk.send('mouseup', 1)
            to_content()
            record('fullscreen edge transit and a held application drag leave the Dock hidden')

        enter = time.monotonic()
        to_edge()
        revealed = wait_dock(True)
        assert time.monotonic() - enter >= .35
        assert application()['id'] == window_id and application()['fullscreen'] and application()['active']
        assert not state()['dock_keyboard']['active']
        launcher = wait(lambda: shell_ui()['buttons'].get('launcher') or None,
                        'the revealed fullscreen Dock exposes its Launcher button')
        offset = revealed['geometry_offset']
        move(revealed['x'] - offset['x'] + launcher['x'] + launcher['width']/2,
             revealed['y'] - offset['y'] + launcher['y'] + launcher['height']/2)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == revealed['id'],
             'the real pointer hits the revealed fullscreen Dock')
        desk.send('click', 1)
        wait(lambda: shell_ui().get('catalog_popup_native_focused'), 'the fullscreen Dock Launcher opens by pointer')
        to_content()
        wait_dock(True)
        desk.send('key', 'Escape')
        wait_dock(False)
        wait(lambda: application()['fullscreen'] and application()['active'],
             'dismissing the pointer-opened Launcher returns the original fullscreen focus')
        record('the fullscreen edge dwell reveals an interactive Dock without changing the original fullscreen window')

        to_edge()
        wait_dock(True)
        desk.send('key', 'F11')
        wait(lambda: not application()['fullscreen'] and not application()['layout_pending'],
             'the fullscreen scene exits without moving the pointer')
        desk.send('key', 'F11')
        wait(lambda: application()['fullscreen'] and not application()['layout_pending'],
             'the same application re-enters fullscreen without pointer motion')
        assert not dock().get('visible'), 're-entering fullscreen inherited the previous pointer reveal'
        to_content()
        record('re-entering fullscreen with a stationary pointer requires a new edge gesture')

        desk.send('key', 'Super_L+F6')
        wait(lambda: shell_ui().get('dock_focus') == 'launcher', 'keyboard opens the Dock over fullscreen')
        wait_dock(True)
        desk.send('key', 'Escape')
        wait(lambda: application().get('fullscreen') and application()['active'],
             'the same fullscreen app gets focus back')
        wait_dock(False)
        to_content()
        desk.send('key', 'F11')
        wait(lambda: not application().get('fullscreen', True) and not application()['layout_pending'],
             'the same app exits fullscreen')
        record('the keyboard Dock still opens and restores the same fullscreen application')

    wait(lambda: state().get('dock_position', 'bottom') == position, 'the saved Dock edge is applied')
    if phase == 'reopen':
        wait(lambda: state()['dock_auto_hide'], 'the saved setting is read by the new Shell')
        wait_dock(False)
    window_id = maximize()
    if phase == 'reopen':
        work_area(True, window_id)
        wait_dock(False)
        record('a new session restores auto-hide and the expanded maximized work area')
        set_preference(False)
        wait_dock(True)
        work_area(False, window_id)
        record('turning auto-hide off restores the persistent Dock reservation')
        fullscreen_reveal(window_id, verify_drag=False)
        return

    work_area(False, window_id)
    original = wait_dock(True)
    reply = desk.control.request('set_dock_auto_hide', enabled=True)
    assert reply['status'] == 'rejected' and reply['reason'] == 'shell_registration_required'
    record('the existing control observer cannot change the Dock preference')
    set_preference(True)
    work_area(True, window_id)
    wait_dock(False)
    record('the real Settings checkbox hides the Dock and expands an existing maximized window')

    desk.send('key', 'Super_L+F6')
    wait(lambda: shell_ui().get('dock_focus') == 'launcher', 'the hidden Dock obtains actual keyboard focus')
    wait_dock(True)
    desk.send('key', 'Escape')
    wait(lambda: desk.window(SETTINGS)['active'], 'the Settings window regains keyboard focus')
    wait_dock(False)
    record('Super+F6 reveals the Dock and Escape returns focus to the original application')

    center = (original['x'] + original['width']/2, original['y'] + original['height']/2)
    move(*center)
    wait(lambda: desk.control.request('metrics')['pointer_window'] == window_id,
         'the hidden Dock rectangle is hit-tested against the maximized app')
    wait_dock(False)
    to_edge()
    assert wait_dock(True)['id'] == original['id']
    move(*center)
    wait(lambda: desk.control.request('metrics')['pointer_window'] == original['id'],
         'the original visible Dock receives the pointer')
    work_area(True, window_id)
    record(f'the {position} edge reveals the same hitbox without changing window geometry')

    launcher = shell_ui()['buttons']['launcher']
    desk.click(dock(), launcher)
    wait(lambda: shell_ui().get('catalog_popup_native_focused'), 'the actual Launcher popup opens')
    to_content()
    wait_dock(True)
    desk.send('key', 'Escape')
    wait(lambda: not shell_ui().get('catalog_popup_native_focused'), 'actual Launcher dismissal')
    wait_dock(False)
    record('the Dock stays visible while its Launcher popup is open and hides after dismissal')

    fullscreen_reveal(window_id)

    if dual_output:
        primary, secondary = state()['outputs']
        assert primary['scale'] == 1 and secondary['scale'] == 1.5
        for connected in (False, True):
            to_edge()
            revealed = wait_dock(True)
            reply = (desk.remote.set_secondary_connected(connected) if desk.remote else
                     desk.control.request('set_virtual_secondary_connected', connected=connected))
            assert reply['status'] == 'accepted', reply
            expected = primary['width'] if connected else primary['physical_width'] + secondary['physical_width']
            wait(lambda: output()['presented_configuration_id'] == reply['configuration_id']
                 and output()['width'] == expected and len(state()['outputs']) == (2 if connected else 1),
                 'the connector change presents the new primary work area')
            hidden = wait_dock(False)
            assert hidden['id'] == revealed['id'] == original['id']
            work_area(True, window_id)
            # The old right sidebar can lie wholly on the reconnected output.
            # In that case sample its new hitbox on the primary before revealing it.
            old_left = max(revealed['x'], output()['x'])
            old_right = min(revealed['x'] + revealed['width'], output()['x'] + output()['width'])
            x, y, width, height = dock_geometry(output())
            point = ((old_left + old_right)/2, revealed['y'] + revealed['height']/2) if old_left < old_right else (
                x + width/2, y + height/2)
            move(*point)
            wait(lambda: desk.control.request('metrics')['pointer_window'] == window_id,
                 'the hidden hitbox reaches the original maximized window')
            to_edge()
            shifted = wait_dock(True)
            assert shifted['id'] == original['id']
            assert tuple(shifted[key] for key in ('x', 'y', 'width', 'height')) == dock_geometry(output())
            move(shifted['x'] + shifted['width']/2, shifted['y'] + shifted['height']/2)
            wait(lambda: desk.control.request('metrics')['pointer_window'] == original['id'],
                 'the current Dock receives the pointer at its new location')
            record('secondary reconnect repositions and reveals the same Dock' if connected else
                   'secondary disconnect repositions and reveals the same Dock')

        primary, secondary = state()['outputs']
        assert secondary['scale'] == 1.5
        x = primary['physical_width'] + secondary['physical_width']//2
        y = secondary['physical_height'] - 2
        def x11_point(command):
            report = subprocess.check_output(['xdotool', *command], env=desk.env, text=True, timeout=5)
            fields = dict(line.split('=', 1) for line in report.splitlines() if '=' in line)
            return int(fields['X']), int(fields['Y'])

        origin = x11_point(['getwindowgeometry', '--shell', str(desk.session['host_window'])])
        desk.send('mousemove', x, y)
        wait(lambda: x11_point(['getmouselocation', '--shell']) == (origin[0] + x, origin[1] + y),
             'the actual Xvfb pointer reaches the secondary bottom edge')
        wait_dock(False)
        record('the secondary bottom edge leaves the primary Dock hidden')
        to_edge()
        wait_dock(True)
    else:
        if desk.remote:
            desk.remote.configure_output(640, 480, 1.5)
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], 640, 480)
        wait(lambda: (output()['width'], output()['height']) == (640, 480), 'the new actual output size')
        wait_dock(False)
        to_edge()
        wait_dock(True)
        # Visibility can change before the resized surface commits its buffer.
        def compact_ready():
            panel = dock()
            if not panel or not panel['visible'] or panel['layout_pending']:
                return None
            return panel if tuple(panel[k] for k in ('x', 'y', 'width', 'height')) == dock_geometry(output()) else None
        compact = wait(compact_ready, 'the resized Dock commits at the new edge')
        assert compact['id'] == original['id']
        work_area(True, window_id)
        record('after resizing the same Dock reveals at the new edge and the work area stays expanded')

    if desk.remote:
        desk.remote.close(desk.control)
        wait_dock(False)
        record('disconnecting the RFB pointer hides the revealed Dock')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--chrome', action='store_true', help='use a dedicated Wayland Google Chrome profile')
    parser.add_argument('--dual-output', action='store_true', help='exercise secondary-display disconnect and reconnect')
    parser.add_argument('--dock-position', choices=('left', 'bottom', 'right'), default='bottom')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    reports = ROOT/'.local/verification'
    target = Path(tempfile.mkdtemp(prefix='dock-auto-hide-', dir=reports))
    print(target, flush=True)
    result = dict(passed=False, remote_input=args.remote_input, chrome=args.chrome, dual_output=args.dual_output,
                  dock_position=args.dock_position,
                  checks=[], compositor={})
    launcher, product = None, ROOT
    if args.installed_bundle:
        store, name = args.installed_bundle
        release = Releases(Path(store))
        product, manifest = release.validate(name)
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(release.store),
                    'launch', '--bundle', name, '--']
        result['bundle'] = manifest

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    try:
        with tempfile.TemporaryDirectory(prefix='profile-', dir=target) as directory:
            home, profile = Path(directory)/'home', Path(directory)/'profile'
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            if args.dock_position != 'bottom':
                config = profile/'config/luma'
                config.mkdir(mode=0o700)
                write_private_json(config/'appearance.json',
                                   dict(version=1, scheme='light', dock_position=args.dock_position))
            if args.chrome:
                install_fixture_entry(profile/'data', CHROME, 'Google Chrome', [
                    '/usr/bin/google-chrome-stable', '--ozone-platform=wayland', '--no-first-run',
                    '--no-default-browser-check', '--disable-background-networking', '--disable-gpu',
                    '--password-store=basic', f'--user-data-dir={profile.parent / "chrome"}', 'about:blank',
                ], visible=True, app_ids=('google-chrome',))
            flags = ['--profile', 'release']
            if args.dual_output:
                flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']
            for phase in ('create', 'reopen'):
                run = target/phase
                with SESSION['launch'](run, home, profile, remote=args.remote_input, demo=False,
                                       launcher=launcher, session_root=product,
                                       extra_args=flags) as (_, session):
                    result['compositor'][phase] = session['compositor_build']
                    if args.installed_bundle:
                        core = Path('/proc', str(session['compositor_pid']), 'exe').resolve()
                        assert core.is_relative_to(product), core
                    with ControlClient(session['runtime']) as control:
                        remote = RemoteInput(session, run, control) if args.remote_input else None
                        try:
                            exercise(SESSION['Desktop'](run, session, control, remote), profile, phase, record,
                                     chrome=args.chrome, dual_output=args.dual_output, position=args.dock_position)
                        finally:
                            if remote:
                                remote.close(control)
        if args.installed_bundle:
            assert release.validate(name) == (product, manifest)
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (target/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
