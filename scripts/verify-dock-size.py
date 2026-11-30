#!/usr/bin/env python3
"""Exercise Dock density through Settings and verify the live geometry and hit region."""
import argparse
import json
from pathlib import Path
import runpy
import sys
import tempfile

from control_client import ControlClient
from releasectl import Releases
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
SIZES = {'small': (448, 76), 'medium': (520, 88), 'large': (616, 104)}
NOTES = 'org.luma.Probe'
SETTINGS = 'org.luma.Settings'
RECT = ('x', 'y', 'width', 'height')


def exercise(desk, profile, phase, record):
    def output():
        return desk.state()['outputs'][0]

    def dock():
        return next((w for w in desk.state()['windows'] if w['shell_panel'] == 'dock' and w['buffer']), {})

    def settings():
        return SESSION['read'](desk.run/'display-settings.json').get('ui', {})

    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def move(x, y):
        scale = output()['scale']
        desk.send('mousemove', round(x * scale), round(y * scale))

    def edge():
        out = output()
        move(out['width']/2, out['height']-2)

    def visible():
        return wait(lambda: d if (d := dock()).get('visible') else None, 'visible Dock with a committed buffer')

    def hidden():
        return wait(lambda: d if (d := dock()).get('visible') is False else None, 'the Dock is hidden')

    def layout(size, *, auto_hide=False, shown=True, note=None):
        def check():
            state = desk.state()
            out = state['outputs'][0]
            panel = dock()
            width, height = SIZES[size]
            width = min(width, out['width']-32)
            dock_rect = ((out['width']-width)//2, out['height']-height-16, width, height)
            reserved = 0 if auto_hide else height+32
            if not panel or panel['visible'] is not shown:
                return None
            if (state['dock_size'] != size or state['dock_auto_hide'] is not auto_hide
                    or tuple(panel[key] for key in RECT) != dock_rect
                    or out['work_area'] != dict(x=0, y=28, width=out['width'], height=out['height']-28-reserved)):
                return None
            if shown:
                buffer = panel['buffer']
                if (buffer['width'], buffer['height']) != tuple(round(d*out['scale']) for d in dock_rect[2:]):
                    return None
                if panel['id'] not in desk.control.request('metrics')['presented_windows']:
                    return None
            if note:
                client = desk.window(NOTES) or {}
                if (client.get('id') != note or client['layout_pending'] or not client['maximized']
                        or {key: client[key] for key in RECT} != out['work_area']):
                    return None
            return panel
        return wait(check, f'{size} Dock and its actual work area settle')

    def real_launcher(panel, size):
        expected = round(54*SIZES[size][1]/88)
        def ready():
            ui = shell().get('switcher_ui', {})
            button = ui.get('buttons', {}).get('launcher', {})
            if button.get('visible') and button['width'] == expected and button['height'] == expected:
                return button
        box = wait(ready, 'Launcher button size follows the new committed Dock height')
        desk.click(panel, box)
        wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused'),
             'the actual new Launcher hitbox opens a focused popup')
        desk.send('key', 'Escape')
        wait(lambda: not shell().get('catalog_popup_visible'), 'the new Launcher closes normally')

    def keyboard_panel(expanded):
        def positioned():
            state = desk.state()
            model, out = state['screen_keyboard'], state['outputs'][0]
            panel = next((w for w in state['windows'] if w['shell_panel'] == 'screen_keyboard'
                          and w['visible'] and w['buffer']), None)
            if (panel and model['expanded'] is expanded and [panel['width'],panel['height']] == model['size']
                    and panel['y']+panel['height'] == out['height']-104-32):
                return panel, model
        return wait(positioned, 'screen keyboard fits above the actual Large Dock')

    def settings_hit(name):
        for _ in range(18):
            wait(lambda: not settings()['scrolling'], 'Settings scrolling settles before hit testing')
            view = settings()
            box, viewport = view[name], view['viewport']
            window = desk.window(SETTINGS)
            if box['y'] >= viewport['y'] and box['y']+box['height'] <= view['window_height']:
                desk.click(window, box)
                return
            offset = window['geometry_offset']
            move(window['x']-offset['x']+viewport['x']+viewport['width']/2,
                 window['y']-offset['y']+viewport['y']+viewport['height']/2)
            previous = view['content_y']
            desk.send('click', 5 if box['y']+box['height'] > view['window_height'] else 4)
            wait(lambda: settings()['content_y'] != previous, 'scroll to the actual Settings control')
        raise AssertionError(f'Settings control is outside the viewport: {name}')

    if phase == 'reopen':
        wait(lambda: desk.state()['dock_size'] == 'large' and desk.state()['dock_auto_hide'],
             'the next Shell applies both saved Dock preferences')
        hidden()
        edge()
        real_launcher(layout('large', auto_hide=True), 'large')
        record('reopening the profile keeps Large Dock and auto-hide without a new settings action')
        return

    original = layout('medium')
    assert desk.control.request('set_dock_layout', auto_hide=False, size='small')['reason'] == 'shell_registration_required'
    note = desk.open_app('Luma Notes', NOTES, desktop_id='org.luma.Notes.desktop')['id']
    activate_window_menu(desk.control, desk.run, note, desk.send, operation='maximize')
    layout('medium', note=note)
    desk.open_app('System Settings', SETTINGS)
    wait(lambda: settings().get('appearance'), 'the actual Appearance navigation is ready')
    settings_hit('appearance')
    wait(lambda: settings()['section'] == 'appearance', 'Settings opens the Appearance page')

    for size in ('small', 'large', 'medium', 'large'):
        settings_hit('dock_size_control')
        wait(lambda: settings()['dock_size_popup'], 'the real size list opens')
        target = tuple(SIZES).index(size)
        for _ in range(len(SIZES)):
            highlighted = settings()['dock_size_highlighted']
            if highlighted == target:
                break
            desk.send('key', 'Down' if highlighted < target else 'Up')
            wait(lambda: settings()['dock_size_highlighted'] != highlighted,
                 'the size list highlights the next option')
        assert settings()['dock_size_highlighted'] == target
        desk.send('key', 'Return')
        wait(lambda: settings()['dock_size'] == size, 'Settings saves the chosen size')
        panel = layout(size, note=note)
        assert (panel['id'], panel['pid']) == (original['id'], original['pid'])
        real_launcher(panel, size)
        record(f'live {size} size preserves the Dock identity, app geometry and Launcher click')

    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
    else:
        desk.send('windowsize', '--sync', desk.session['host_window'], 640, 480)
    wait(lambda: (output()['width'], output()['height']) == (640, 480), 'narrow desktop is actually applied')
    clipped = layout('large', note=note)
    assert clipped['width'] == 608
    real_launcher(clipped, 'large')
    record('the narrow output limits width while preserving the chosen height and real pointer target')

    pill, _ = keyboard_panel(False)
    desk.click(pill, dict(x=0, y=0, width=pill['width'], height=pill['height']))
    keyboard, model = keyboard_panel(True)
    hide = next(key for key in model['keys'] if key['label'] == 'Hide')
    cell = dict(x=hide['x']*keyboard['width']/model['columns'],
                y=hide['row']*keyboard['height']/model['rows'],
                width=hide['span']*keyboard['width']/model['columns'],
                height=keyboard['height']/model['rows'])
    desk.click(keyboard, cell)
    keyboard_panel(False)
    record('the screen keyboard opens and closes at its new hitboxes above the Large Dock')

    settings_hit('dock_auto_hide_control')
    layout('large', auto_hide=True, shown=False, note=note)
    edge()
    real_launcher(layout('large', auto_hide=True, note=note), 'large')
    move(600, 190)
    layout('large', auto_hide=True, shown=False, note=note)
    configuration = SESSION['read'](profile/'config/luma/appearance.json')
    assert configuration['dock_size'] == 'large' and configuration['dock_auto_hide'] is True
    record('auto-hide keeps the full work area and reveals the chosen size from the bottom edge')

    if desk.remote:
        reply = desk.remote.configure_output(640, 480, 2)
        wait(lambda: output()['presented_configuration_id'] == reply['configuration_id']
             and output()['scale'] == 2, 'the 2x output is actually presented')
    else:
        desk.send('windowsize', '--sync', desk.session['host_window'], 320, 480)
        wait(lambda: output()['width'] == 320, 'the narrow native output really reaches 320 px')
    hidden()
    edge()
    real_launcher(layout('large', auto_hide=True), 'large')
    record('Large auto-hide stays reachable at 2x RFB scale or on a 320 px native output')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix='dock-size-', dir=ROOT/'.local/verification'))
    print(root, flush=True)
    result = dict(passed=False, remote_input=args.remote_input, checks=[], compositor={})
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
        with tempfile.TemporaryDirectory(prefix='profile-', dir=root) as directory:
            home, profile = Path(directory)/'home', Path(directory)/'profile'
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            for phase in ('create', 'reopen'):
                run = root/phase
                with SESSION['launch'](run, home, profile, remote=args.remote_input, demo=False,
                                       launcher=launcher, session_root=product,
                                       extra_args=('--profile', 'release', '--with-screen-keyboard')) as (_, session):
                    result['compositor'][phase] = session['compositor_build']
                    if args.installed_bundle:
                        core = Path('/proc', str(session['compositor_pid']), 'exe').resolve()
                        assert core.is_relative_to(product), core
                    with ControlClient(session['runtime']) as control:
                        remote = RemoteInput(session, run, control) if args.remote_input else None
                        try:
                            exercise(SESSION['Desktop'](run, session, control, remote), profile, phase, record)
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
        (root/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
