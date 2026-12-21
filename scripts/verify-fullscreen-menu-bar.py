#!/usr/bin/env python3
"""Exercise the actual menu bar over a fullscreen Notes window."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time

from PIL import ImageChops

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from session_profile import SessionProfile
from profile_record import write_private_json
from validation import path_identity, wait
from validation_remote import RemoteInput
from validation_dock import activate_window_menu

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))


def exercise(desk, dual_output, record, *, check_hover, contrast):
    notes = wait(lambda: desk.window('org.luma.Probe'), 'the Notes probe is mapped')
    note_id = notes['id']

    def window():
        return next(w for w in desk.state()['windows'] if w['id'] == note_id)

    def panel():
        return next(w for w in desk.state()['windows'] if w['shell_panel'] == 'menu_bar' and w['buffer'])

    def menu_state():
        return SESSION['read'](desk.run / 'shell-state.json')['top_panel']

    def metrics():
        return desk.control.request('metrics')

    def move(y, x_offset=0):
        primary = desk.state()['outputs'][0]
        factor = primary['scale']
        desk.send('mousemove', round((primary['x'] + primary['width'] / 2 + x_offset) * factor),
                  round((primary['y'] + y) * factor))

    def shown(desired):
        return wait(lambda: (panel()['id'] in metrics()['presented_windows']) is desired,
                    'the fullscreen menu bar is presented' if desired else 'the fullscreen menu bar is hidden')

    def fullscreen(desired):
        wait(lambda: window()['active'], 'the original window owns keyboard input')
        desk.send('key', 'F11')
        return wait(lambda: w if (w := window())['fullscreen'] is desired and not w['layout_pending'] else None,
                    'the original window commits its fullscreen state')

    def open_window_menu():
        button = wait(lambda: menu_state().get('window_button'), 'the real Window menu header')
        desk.click(panel(), button)
        menu = wait(lambda: m if (m := menu_state()['menu'])['visible'] and m['native_focused'] else None,
                    'the pointer opens the real Window menu over fullscreen')
        assert menu['page'] == 'window' and menu['window'] == str(note_id)

    desk.click(notes, dict(x=0, y=0, width=notes['width'], height=notes['height']))
    wait(lambda: SESSION['read'](desk.run / 'qt-ime.json').get('focused'), 'the original editor is the pointer focus')
    move(96)
    geometry = ('id', 'x', 'y', 'width', 'height')
    original = tuple(window()[k] for k in geometry)
    full = fullscreen(True)
    bar_id = panel()['id']
    shown(False)
    def check_chrome(revealed, name, *, symbols=False):
        if desk.remote or dual_output:
            return
        def painted():
            session = desk.session
            frame = capture(session['display'], session['xauthority'], None, session['host_window'])
            corner = frame.crop((0, 0, 86, 42)).convert('RGB')
            if revealed:
                red, green, _ = corner.split()
                if ImageChops.subtract(red, green).getextrema()[1] < 100:
                    return None
                # Check both enabled discs. Minimize stays disabled in fullscreen.
                for x in (22, 62):
                    disc = corner.crop((x-4, 18, x+4, 26)).convert('L')
                    darkest = disc.getextrema()[0]
                    if (symbols or contrast) and darkest > 85:
                        return None
                    if not (symbols or contrast) and darkest < 125:
                        return None
            elif contrast == 'dark':
                if corner.convert('L').getextrema()[1] > 45:
                    return None
            elif corner.convert('L').getextrema()[0] < 245:
                return None
            return frame
        wait(painted, 'fullscreen title buttons follow the pointer').save(desk.run / name)

    check_chrome(False, 'immersive.png')
    move(14)
    check_chrome(True, 'revealed.png')
    wait(lambda: metrics()['pointer_window'] == note_id, 'the fullscreen client handles the hidden panel band')
    shown(False)
    move(96)
    check_chrome(False, 'retracted.png')
    desk.send('mousedown', 1)
    try:
        move(1)
        wait(lambda: metrics()['pointer_internal_pressed_count'] == 1, 'the fullscreen app holds the press')
        time.sleep(.25)
        assert bar_id not in metrics()['presented_windows']
        assert metrics()['pointer_window'] == note_id
    finally:
        desk.send('mouseup', 1)
    record('the hidden band and a held application drag leave the original window in control')

    move(96)
    desk.send('key', 'Super_L+F2')
    wait(lambda: menu_state()['native_focused'], 'the keyboard shortcut borrows the actual menu bar')
    shown(True)
    desk.send('key', 'Escape')
    wait(lambda: window()['active'] and window()['fullscreen'], 'the keyboard shortcut returns to the fullscreen app')
    shown(False)
    record('the existing keyboard entry and Escape still return to the original fullscreen window')

    if dual_output:
        primary, secondary = desk.state()['outputs']
        assert secondary['scale'] == 1.5
        x = primary['physical_width'] + secondary['physical_width'] // 2
        def pointer_coords(*command):
            response = subprocess.check_output(['xdotool', *command], env=desk.env, text=True, timeout=5)
            values = dict(line.split('=', 1) for line in response.splitlines() if '=' in line)
            return int(values['X']), int(values['Y'])

        origin = pointer_coords('getwindowgeometry', '--shell', str(desk.session['host_window']))
        desk.send('mousemove', x, 1)
        wait(lambda: pointer_coords('getmouselocation', '--shell') == (origin[0] + x, origin[1] + 1),
             'the actual isolated pointer is on the secondary top edge')
        assert bar_id not in metrics()['presented_windows']
        record('the top edge of the mixed-scale secondary does not expose the primary menu bar')

    move(96)
    move(1)
    shown(True)
    assert panel()['id'] == bar_id and window()['active']
    assert tuple(window()[key] for key in ('id', 'x', 'y', 'width', 'height')) == tuple(
        full[key] for key in ('id', 'x', 'y', 'width', 'height'))
    move(14)
    wait(lambda: metrics()['pointer_window'] == bar_id, 'the actual pointer reaches the exposed bar')
    move(96)
    shown(False)
    wait(lambda: metrics()['pointer_window'] == note_id, 'pointer input returns to the fullscreen client')
    record('the top edge exposes the original bar without resizing the fullscreen window')

    move(1)
    shown(True)
    open_window_menu()
    move(96)
    shown(True)
    desk.send('key', 'Escape')
    wait(lambda: not menu_state()['menu']['visible'], 'Escape closes the pointer-opened menu')
    shown(False)
    wait(lambda: window()['active'] and window()['fullscreen'], 'the original fullscreen window has keyboard focus')
    wait(lambda: SESSION['read'](desk.run / 'qt-ime.json').get('focused'),
         'the original editor has real keyboard focus')
    desk.send('type', '--clearmodifiers', '--', 'fullscreen-menu-return')
    wait(lambda: (desk.run / 'input.txt').exists()
         and (desk.run / 'input.txt').read_text().endswith('fullscreen-menu-return'),
         'actual typing returns to the original fullscreen Notes editor')
    record('the pointer-opened Window menu keeps its bar and returns real input on Escape')

    move(1)
    shown(True)
    open_window_menu()
    move(96)
    move(14)
    wait(lambda: metrics()['pointer_window'] == bar_id, 'the pointer returns from the popup to its original bar')
    desk.send('key', 'Escape')
    wait(lambda: not menu_state()['menu']['visible'], 'the popup closes with the pointer back on its bar')
    shown(True)
    move(96)
    shown(False)
    record('returning to the bar from a popup keeps the bar until the pointer leaves')

    move(1)
    shown(True)
    open_window_menu()
    exit_action = wait(lambda: next((row['geometry'] for row in menu_state()['menu']['actions']
                                     if row['name'] == 'Exit Full Screen' and row['visible'] and row['enabled']), None),
                       'the revealed menu offers the actual Exit Full Screen action')
    if check_hover:
        bounds = wait(lambda: metrics().get('shell_popup_geometry'), 'fullscreen menu has a native surface')
        assert bounds['width'] == (276 if contrast else 240), bounds
        assert exit_action['height'] == (32 if contrast else 26), exit_action
        names = {row['name'] for row in menu_state()['menu']['actions']}
        assert not names & {'Full Screen', 'Fill', 'Restore from Fill', 'Center Window',
                            'Restore from Tile'}, names
        assert not any(name.startswith(('Tile ', 'Arrange ')) for name in names), names
        if not desk.remote and not dual_output:
            session = desk.session
            def painted_menu():
                frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                if not contrast:
                    return frame
                menu = menu_state()['menu']
                selected = next((row for row in menu['actions'] if row['name'] == 'Activate Window'), None)
                if not selected or menu['focused_action'] != selected['name']:
                    return None
                box = selected['geometry']
                x, y, width = (round(box[key]) for key in ('x', 'y', 'width'))
                # Probe the straight section away from the corner and the label.
                stripe = [frame.getpixel((x + width - 32, y + dy))[:3] for dy in range(4)]
                if stripe != [ink('accent'), ink('focusContrast'), ink('focusContrast'), ink('accent')]:
                    return None
                for row, color in ((box, 'onAccent'), (exit_action, 'text')):
                    top = round(row['y'])
                    text = frame.crop((x+32, top+5, x+width-10, top+27)).convert('RGB')
                    if sum(n for n, c in text.getcolors(text.width*text.height) if c == ink(color)) < 10:
                        return None
                return frame
            if contrast:
                palette = SESSION['read'](ROOT / 'ui/tokens.json')['highContrastColors'][contrast]
                def ink(key):
                    return tuple(bytes.fromhex(palette[key][1:]))
            wait(painted_menu, 'Window commands and focus outline are painted').save(
                desk.run / 'fullscreen-window-menu.png')
    desk.click(panel(), exit_action)
    wait(lambda: not window()['fullscreen'] and not window()['layout_pending'],
         'a real menu action exits fullscreen on the original window')
    assert tuple(window()[k] for k in geometry) == original
    record('the revealed Window menu executes Exit Full Screen on the original window')

    if check_hover:
        for operation, desired in (('fullscreen', True), ('unfullscreen', False)):
            move(96)
            reply = activate_window_menu(desk.control, desk.run, note_id, desk.send, operation=operation)
            assert reply['window_action']['action_state'] == 'submitted', reply
            wait(lambda: (w := window())['fullscreen'] is desired and not w['layout_pending'],
                 'Dock commits '+operation)
            if desk.state()['dock_keyboard']['active']:
                desk.send('key', 'Escape')
                wait(lambda: not desk.state()['dock_keyboard']['active'], 'Dock returns keyboard focus')
        assert tuple(window()[k] for k in geometry) == original
        record('Dock enters and exits fullscreen on the same window and restores its original frame')

    move(96)
    fullscreen(True)
    move(1)
    shown(True)
    fullscreen(False)
    fullscreen(True)
    shown(False)
    move(1, 10)
    shown(True)
    record('re-entering fullscreen with a stationary pointer needs a new edge motion')

    if not desk.remote and not dual_output:
        move(96)
        shown(False)
        desk.send('mousemove', 62, 22)
        check_chrome(True, 'green-hover.png', symbols=True)
        if check_hover:
            def choices():
                return SESSION['read'](desk.run / 'qt-ime.json')['chrome']['chrome']['layoutActions']
            row = wait(lambda: rows[0] if (rows := choices()) and len(rows) == 1
                       and rows[0]['name'] == 'Exit fullscreen' else None,
                       'a stationary hover on the revealed green button opens the exit menu')
            desk.send('mousemove', round(row['x'] + row['width']/2), round(row['y'] + row['height']/2))
            # Outlast the popup's 220 ms leave timer.
            time.sleep(.32)
            assert choices() == [row] and row['y'] >= 36, row
            check_chrome(True, 'fullscreen-exit-menu.png')
            move(96)
            wait(lambda: not choices(), 'leaving the exit menu dismisses it')
            check_chrome(False, 'exit-menu-retracted.png')
            record('the fullscreen menu holds its title bar in place until the pointer leaves')
        move(22)
        check_chrome(True, 'title-hover.png')
        desk.send('mousemove', 62, 22)
        check_chrome(True, 'green-return.png', symbols=True)
        desk.send('click', 1)
        wait(lambda: not window()['fullscreen'] and not window()['layout_pending'],
             'revealed green button leaves fullscreen')
        record('stationary pointer hides chrome, hovering reveals working window buttons')

    if desk.remote:
        desk.remote.close(desk.control)
        shown(False)
        assert window()['fullscreen']
        record('retiring the RFB pointer hides the menu bar in the existing fullscreen session')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--high-contrast', choices=('light', 'dark'))
    parser.add_argument('--dual-output', action='store_true')
    parser.add_argument('--fractional', action='store_true', help='verify a remote 1.5× primary output')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.fractional and (not args.remote_input or args.dual_output):
        parser.error('--fractional uses a single remote output')
    directory = Path(tempfile.mkdtemp(prefix='fullscreen-menu-bar-', dir=ROOT / '.local/verification'))
    print(directory, flush=True)
    home = directory / 'home'
    home.mkdir(mode=0o700)
    if args.high_contrast:
        profile = directory / 'profile'
        SessionProfile(profile).close()
        config = profile / 'config/luma'
        config.mkdir(mode=0o700, exist_ok=True)
        write_private_json(config/'appearance.json', dict(version=1, scheme=args.high_contrast, high_contrast=True))
    result = dict(passed=False, high_contrast=args.high_contrast, remote_input=args.remote_input, dual_output=args.dual_output,
                  fractional=args.fractional, verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  checks=[])
    product, launcher = ROOT, None
    if args.installed_bundle:
        store, name = args.installed_bundle
        release = Releases(Path(store))
        product, manifest = release.validate(name)
        result['bundle'] = manifest
        launcher = [sys.executable, '-B', str(ROOT / 'scripts/releasectl.py'), '--store', str(release.store),
                    'launch', '--bundle', name, '--']
    flags = ['--profile', 'release']
    if args.dual_output:
        flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    try:
        run = directory / 'live'
        with SESSION['launch'](run, home, directory / 'profile', remote=args.remote_input,
                               session_root=product, launcher=launcher,
                               extra_args=flags) as (_, session):
            result['compositor'] = session['compositor_build']
            if args.installed_bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve().is_relative_to(product)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    if args.fractional:
                        remote.configure_output(1080, 720, 1.5)
                        wait(lambda: control.state()['state']['outputs'][0]['scale'] == 1.5,
                             'the remote primary commits its fractional scale')
                    exercise(SESSION['Desktop'](run, session, control, remote), args.dual_output, record,
                             check_hover=not args.installed_bundle, contrast=args.high_contrast)
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in references] == before
        if args.installed_bundle:
            assert release.validate(name) == (product, manifest)
        result['passed'] = True
    finally:
        (directory / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
