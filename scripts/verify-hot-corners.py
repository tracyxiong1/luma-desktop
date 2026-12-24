#!/usr/bin/env python3
"""Exercise hot corner settings, output geometry and actual pointer input."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import time

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
ACTIONS = ('off', 'show_desktop', 'window_overview', 'application_overview')
MODIFIERS = ('none', 'super', 'control', 'shift', 'alt')
CONFIGURED = dict(top_left=dict(action='show_desktop', modifier='none'),
                  top_right=dict(action='window_overview', modifier='control'),
                  bottom_left=dict(action='show_desktop', modifier='alt'),
                  bottom_right=dict(action='application_overview', modifier='super'))


def exercise(desk, preference, restart, record):
    def state():
        return desk.state()

    def metrics():
        return desk.control.request('metrics')

    outputs = state()['outputs']
    primary = outputs[0]
    width, height = primary['physical_width'], primary['physical_height']
    outer = outputs[-1]
    right = sum(output['physical_width'] for output in outputs) - 2
    outside = dict(top_left=(1, 1), top_right=(right, 1),
                   bottom_left=(1, height - 2), bottom_right=(right, outer['physical_height'] - 2))

    def move(x, y):
        desk.send('mousemove', x, y)

    def center():
        move(width // 2, height // 2)

    def shown():
        return state()['workspaces']['desktop_shown']

    def overview():
        return metrics()['overview']

    def stays(condition, label):
        until = time.monotonic() + 0.65
        while time.monotonic() < until:
            assert condition(), label
            time.sleep(0.06)

    def neutral(label):
        stays(lambda: not shown() and overview() is None, label)

    def keys_released():
        value = metrics()
        keys = value['system_keys']
        return value['keyboard_pressed_count'] == keys['physical_keys'] == keys['consumed_keys'] == keys['pending_prefix'] == 0

    if restart:
        wait(lambda: state().get('hot_corners') == CONFIGURED, 'a new session applies all saved corners')
        center()
        move(*outside['top_left'])
        wait(shown, 'the saved corner works in the new session')
        assert SESSION['read'](preference)['reduce_motion'] is True
        record('a new session restores all four bindings and triggers the saved action')
        return

    center()
    move(*outside['top_left'])
    neutral('legacy profiles must leave hot corners off')
    assert 'hot_corners' not in SESSION['read'](preference)
    record('a legacy profile leaves every hot corner disabled')

    note = desk.open_app('Luma Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
    settings = desk.open_app('System Settings', 'org.luma.Settings')

    def ui():
        return SESSION['read'](desk.run / 'display-settings.json').get('ui', {})

    def rows():
        return {row['key']: row for row in ui().get('hot_corners', [])}

    wait(lambda: ui().get('native_focused'), 'Settings receives keyboard focus before search')
    desk.send('key', 'ctrl+f')
    wait(lambda: ui().get('finder', {}).get('field', {}).get('focused'), 'Settings search receives focus')
    desk.send('key', 'ctrl+a')
    desk.send('type', '--clearmodifiers', '--', 'hot corners')
    wait(lambda: ui()['finder']['names'][:1] == ['Hot Corners'], 'Settings finds Hot Corners')
    desk.send('key', 'Return')
    wait(lambda: ui()['section'] == 'appearance' and rows()['top_left']['action']['focused'],
         'search focuses the first real corner action')

    def snapshot(name):
        if not desk.remote:
            time.sleep(0.2)  # Let the focused row reach the host window.
            capture(desk.session['display'], desk.session['xauthority'], desk.run / (name + '.png'),
                    desk.session['host_window'])

    assert all(not row['modifier']['enabled'] for row in rows().values())
    snapshot('off')
    if not desk.remote:
        group = list(rows().values())
        assert len(group) == 4
        for key in ('action', 'modifier'):
            boxes = [row[key] for row in group]
            assert len({(item['x'], item['width']) for item in boxes}) == 1, boxes
            assert all(item['height'] >= 26 for item in boxes), boxes
            assert all(a['y'] + a['height'] < b['y'] for a,b in zip(boxes, boxes[1:])), boxes
            assert boxes[0]['y'] >= 40 and boxes[-1]['y'] + boxes[-1]['height'] <= 600, boxes

    def choose(corner, field, value, choices):
        row = rows()[corner]
        assert row[field]['focused'] and row[field]['enabled'], row
        desk.send('key', 'space')
        wait(lambda: rows()[corner][field + '_popup'], 'the real choice list opens')
        target = choices.index(value)
        for _ in choices:
            old = rows()[corner][field + '_highlighted']
            if old == target:
                break
            desk.send('key', 'Down' if old < target else 'Up')
            wait(lambda: rows()[corner][field + '_highlighted'] != old, 'the keyboard advances the choice')
        assert rows()[corner][field + '_highlighted'] == target
        desk.send('key', 'Return')
        wait(lambda: state()['hot_corners'][corner][field] == value and not rows()[corner][field + '_popup'],
             'the Settings change applies to the active compositor')

    for index, (corner, binding) in enumerate(CONFIGURED.items()):
        if index:
            desk.send('key', 'Tab')
            wait(lambda: rows()[corner]['action']['focused'], 'Tab reaches the next corner action')
        choose(corner, 'action', binding['action'], ACTIONS)
        desk.send('key', 'Tab')
        wait(lambda: rows()[corner]['modifier']['focused'], 'Tab reaches the matching modifier choice')
        if binding['modifier'] != 'none':
            choose(corner, 'modifier', binding['modifier'], MODIFIERS)

    snapshot('configured')
    saved = SESSION['read'](preference)
    assert saved['hot_corners'] == CONFIGURED and saved['reduce_motion'] is True
    assert desk.control.request('set_hot_corners', bindings={})['reason'] == 'shell_registration_required'
    record('search and keyboard configure all four corners, preserving the profile and Shell authority')

    activate_window_menu(desk.control, desk.run, note['id'], desk.send)
    if state()['dock_keyboard']['active']:
        desk.send('key', 'Escape')
    wait(lambda: note['id'] in metrics()['presented_windows'], 'the probe Notes window is really displayed')
    center()
    move(*outside['top_left'])
    center()
    neutral('crossing the corner without dwelling must not change the scene')
    record('passing through a configured corner leaves the original desktop scene')

    desk.click(desk.window('org.luma.Probe'), dict(x=70, y=65, width=20, height=20))
    desk.send('mousedown', 1)
    move(*outside['top_left'])
    wait(lambda: metrics()['pointer_buttons_pressed'] == 1, 'the real pointer button is held at the corner')
    neutral('an implicit pointer grab must block the hot corner')
    desk.send('mouseup', 1)
    neutral('releasing at the corner must not arm another dwell')
    record('an application pointer drag and its release do not trigger the corner')

    center()
    move(*outside['top_left'])
    wait(shown, 'Show Desktop enters after dwelling on the corner')
    wait(lambda: note['id'] not in metrics()['presented_windows'], 'the same application surface leaves the frame')
    stays(shown, 'the corner may only toggle once per visit')
    center()
    move(*outside['top_left'])
    wait(lambda: not shown() and note['id'] in metrics()['presented_windows'],
         'a second visit restores the same application window')
    record('Show Desktop hides and restores the original window once per visit')

    if len(outputs) > 1:
        center()
        desk.send('keydown', 'Control_L')
        move(width - 2, 1)
        neutral('the configured primary corner on the seam must not fire')
        desk.send('keyup', 'Control_L')
        record('the internal seam between mixed-scale outputs does not trigger the configured corner')

    center()
    move(*outside['top_right'])
    neutral('a protected corner needs its selected modifier')
    center()
    desk.send('keydown', 'Control_L')
    move(*outside['top_right'])
    desk.send('keyup', 'Control_L')
    neutral('releasing the modifier before dwell finishes cancels the visit')
    record('a protected corner requires the key for the entire dwell')

    center()
    desk.send('keydown', 'Control_L')
    move(*outside['top_right'])
    view = wait(overview, 'Ctrl and the exposed corner open Window Overview')
    assert view['scope'] == 'workspace'
    assert {note['id'], settings['id']} <= {slot['window'] for slot in view['slots']}
    assert len(view['outputs']) == len(outputs)
    desk.send('keyup', 'Control_L')
    wait(keys_released, 'the corner command leaves no held or forwarded control key')
    desk.send('key', 'Escape')
    neutral('escaping overview while parked does not reopen the overview')
    record('Window Overview includes both live apps and returns without leaving a held key')

    center()
    desk.send('keydown', 'Super_L')
    move(*outside['bottom_right'])
    view = wait(overview, 'Super and the exposed corner open Application Overview')
    assert view['scope'] == 'application'
    assert {slot['window'] for slot in view['slots']} == {note['id']}
    desk.send('keyup', 'Super_L')
    wait(keys_released, 'the buffered Super press drains without leaving a held key')
    desk.send('key', 'Escape')
    wait(lambda: overview() is None and desk.window('org.luma.Probe')['active'], 'Escape restores the original app')
    record('Application Overview uses only the original app and preserves focus')

    center()
    desk.send('keydown', 'alt')
    move(*outside['bottom_left'])
    wait(shown, 'Alt and the fourth corner show the desktop')
    desk.send('keyup', 'alt')
    wait(keys_released, 'the Alt press drains at the workspace boundary')
    record('the independently configured fourth corner runs its own modifier and action')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--dual-output', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    target = Path(tempfile.mkdtemp(prefix='hot-corners-', dir=ROOT / '.local/verification'))
    print(target, flush=True)
    home, profile = target / 'home', target / 'profile'
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    preference = profile / 'config/luma/appearance.json'
    preference.parent.mkdir(mode=0o700)
    write_private_json(preference, dict(version=1, scheme='light', reduce_motion=True))
    product, manifest, launch = (SESSION['installed_launch'](*args.installed_bundle)
                                 if args.installed_bundle else (ROOT, None, SESSION['launch']))
    result = dict(passed=False, remote_input=args.remote_input, dual_output=args.dual_output,
                  bundle=manifest, verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), checks=[])
    flags = ['--profile', 'release']
    if args.dual_output:
        flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    try:
        for phase in ('change', 'restart'):
            run = target / phase
            with launch(run, home, profile, remote=args.remote_input, demo=False, extra_args=flags) as (_, session):
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve().is_relative_to(product)
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        if remote and not args.dual_output:
                            remote.configure_output(1080, 720, 1.5)
                            wait(lambda: control.state()['state']['outputs'][0]['scale'] == 1.5,
                                 'the remote primary commits 1.5×')
                        desk = SESSION['Desktop'](run, session, control, remote)
                        exercise(desk, preference, phase == 'restart', record)
                    finally:
                        if remote:
                            remote.close(control)
        assert [path_identity(path) for path in references] == before
        if args.installed_bundle:
            assert SESSION['installed_launch'](*args.installed_bundle)[:2] == (product, manifest)
        result['passed'] = True
    finally:
        (target / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
