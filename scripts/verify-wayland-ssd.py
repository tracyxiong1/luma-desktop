#!/usr/bin/env python3
"""Compare native Wayland frames in isolated sessions using unmodified external clients."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import tempfile
import time
import traceback

from PIL import ImageChops

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window, activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
FLAG = 'LUMA_EXPERIMENTAL_WAYLAND_SSD'
CHROME = '/usr/bin/google-chrome-stable'
HEIGHT = 38


def frame(desk):
    live = desk.session
    return capture(live['display'], live['xauthority'], None, live['host_window']).convert('RGB')


def rect(w):
    return [w[field] for field in ('x', 'y', 'width', 'height')]


def command(name, args, home):
    if name == 'linguist':
        return [args.linguist]
    if name == 'chrome':
        return [CHROME, '--ozone-platform=wayland', '--disable-gpu', '--no-first-run',
                '--no-default-browser-check', '--disable-background-networking', '--disable-component-update',
                '--window-size=880,560', f'--user-data-dir={home / "chrome-data"}', 'about:blank']
    return [args.electron, '--disable-gpu', '--disable-setuid-sandbox', '--ozone-platform=wayland',
            ROOT / 'tests/clients/electron_probe.cjs']


@contextmanager
def application(desk, name, args, home, report):
    live = desk.session
    home.mkdir(mode=0o700)
    env = dict(os.environ, XDG_RUNTIME_DIR=live['runtime'], WAYLAND_DISPLAY=live['wayland_display'],
               DBUS_SESSION_BUS_ADDRESS=live['dbus_address'], XDG_SESSION_TYPE='wayland',
               XDG_CURRENT_DESKTOP='Luma', HOME=str(home), XDG_CONFIG_HOME=str(home / 'config'),
               XDG_DATA_HOME=str(home / 'data'), XDG_CACHE_HOME=str(home / 'cache'),
               XDG_STATE_HOME=str(home / 'state'), WAYLAND_DEBUG='client', LANG='C.UTF-8',
               QT_QPA_PLATFORM='wayland', LUMA_ELECTRON_PROBE_TITLE='Luma SSD Trial',
               LUMA_ELECTRON_PROBE_STATE=str(home / 'editor.json'))
    for var in ('DISPLAY', 'XAUTHORITY', 'WAYLAND_SOCKET', 'CHROME_USER_DATA_DIR', 'CHROME_CONFIG_HOME',
                FLAG, 'LUMA_ELECTRON_PROBE_FRAMELESS'):
        env.pop(var, None)
    if name == 'frameless':
        env['LUMA_ELECTRON_PROBE_FRAMELESS'] = '1'
    path = home / 'client.log'
    with path.open('wb') as log:
        process = subprocess.Popen(command(name, args, home), env=env, stdout=log, stderr=log, start_new_session=True)
    try:
        def find():
            if process.poll() is not None:
                raise RuntimeError(f'{name} exited {process.returncode} before mapping')
            return next((w for w in desk.state()['windows'] if w['pid'] == process.pid and w['mapped']
                         and w['visible'] and w['buffer'] and not w['layout_pending']), None)

        wait(find, name + ' window')
        # Skip transient splash frames. Record the settled toplevel's identity before input.
        time.sleep(.45)
        window = wait(find, name + ' ready')
        if not window['active']:
            activate_window(desk.control, desk.run, window['id'], desk.send, overflow='keyboard')
            window = wait(lambda: w if (w := find()) and w['active'] else None, 'original window active')
        assert window['backend'] == 'wayland', window
        report['window'] = window
        report['executable'] = str(Path('/proc', str(process.pid), 'exe').resolve(strict=True))
        if name == 'linguist':
            from PySide6.QtCore import qVersion
            report['qt_version'] = qVersion()
        if name == 'chrome':
            report['chrome_version'] = subprocess.check_output([CHROME, '--version'], text=True,
                                                               timeout=5, env=env).strip()
        if name in ('electron', 'frameless'):
            editor = wait(lambda: SESSION['read'](home / 'editor.json'), 'Electron WebContents ready')
            report['versions'] = {k: editor['versions'][k] for k in ('electron', 'chrome')}
            report['client_inset'] = editor['content']['y'] - editor['frame']['y']
        yield window
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
            raise
        # Full client logs stay in the disposable HOME. Retain only decoration protocol traffic.
        lines = path.read_text(errors='replace').splitlines()
        report['trace'] = [l for l in lines if 'zxdg_' in l and 'decoration' in l]


def exercise(desk, directory, name, report, home):
    original = report['window']
    identity = original['id']
    checks = report['checks'] = []
    output = desk.state()['outputs'][0]
    area, scale = output['work_area'], output['scale']

    def current():
        return next((w for w in desk.state()['windows'] if w['id'] == identity and w['mapped']), None)

    def layout(full=False, filled=False, restored=None, require_focus=True):
        def ready():
            w = current()
            if (w and (w['active'] or not require_focus) and not w['layout_pending'] and not w['minimized']
                    and w['fullscreen'] == full and w['maximized'] == filled
                    and w['ssd_height'] == (0 if full else HEIGHT)
                    and (restored is None or rect(w) == rect(restored))):
                return w
        try:
            return wait(ready, f'{name} committed layout full={full}, fill={filled}, restore={restored is not None}', 4)
        except AssertionError:
            report['failed_window'] = current()
            raise

    def point(w, offset):
        return round((w['x'] + offset) * scale), round((w['y'] - HEIGHT / 2) * scale)

    def move(w, offset):
        desk.send('mousemove', *point(w, offset), 'sleep', .09)

    def caption():
        image = frame(desk)
        counts = []
        for offset, color in zip((22, 42, 62), ((255, 95, 87), (254, 188, 46), (40, 200, 64))):
            cx, cy = point(original, offset)
            r = round(7 * scale)
            pixels = image.crop((cx-r, cy-r, cx+r, cy+r)).getcolors(4*r*r)
            counts.append(sum(n for n, rgb in pixels if max(abs(a-b) for a, b in zip(rgb, color)) < 42))
        report['caption_pixels'] = counts
        return image if min(counts) > 36 * scale ** 2 else None

    assert original['y'] - HEIGHT >= area['y'], original
    assert original['y'] + original['height'] <= area['y'] + area['height'], original
    active = wait(caption, 'red, yellow and green button pixels on the active title bar', 3)
    active.save(directory / f'{name}.png')
    checks.append('visible buttons and work area bounds')
    move(original, 22)
    def hovered():
        image = frame(desk)
        counts = []
        for offset in (22, 42, 62):
            cx, cy = point(original, offset)
            r = round(6 * scale)
            box = (cx-r, cy-r, cx+r, cy+r)
            diff = ImageChops.difference(active.crop(box), image.crop(box)).convert('L')
            counts.append(sum(n for n, delta in diff.getcolors(256) if delta > 25))
        report['hover_pixels'] = counts
        return image if min(counts) > 7 * scale ** 2 else None

    wait(hovered, 'hover changes all three button glyphs', 3).save(directory / f'{name}-hover.png')
    checks.append('group hover')
    desk.send('mousedown', 1, 'sleep', .06)
    try:
        desk.send('mousemove', round((original['x']+105)*scale), round((original['y']+56)*scale), 'sleep', .08)
    finally:
        desk.send('mouseup', 1)
    time.sleep(.12)
    layout(restored=original)
    checks.append('release in content cancels close')

    move(original, 42)
    desk.send('click', 1)
    wait(lambda: (w := current()) and w['minimized'], 'yellow minimizes the original window', 4)
    activate_window(desk.control, desk.run, identity, desk.send, overflow='keyboard')
    layout(restored=original)
    checks.append('yellow minimizes and Dock restores')

    for action in ('Alt+green', 'double click'):
        for filled in (True, False):
            w = current()
            move(w, 62 if action == 'Alt+green' else 128)
            if action == 'Alt+green':
                desk.send('keydown', 'alt')
                try:
                    desk.send('click', 1)
                finally:
                    desk.send('keyup', 'alt')
            else:
                time.sleep(.4)
                desk.send('click', 1, 'sleep', .10, 'click', 1)
            changed = layout(filled=filled, restored=None if filled else original)
            if filled:
                report['filled'] = rect(changed)
                assert rect(changed) == [area['x'], area['y'] + HEIGHT, area['width'], area['height'] - HEIGHT]
        checks.append(action + ' fills and restores')

    move(original, 62)
    desk.send('click', 1)
    fullscreen = layout(full=True)
    report['fullscreen'] = rect(fullscreen)
    assert rect(fullscreen) == rect(output)
    activate_window_menu(desk.control, desk.run, identity, desk.send, operation='unfullscreen')
    layout(restored=original, require_focus=False)
    checks.append('green enters fullscreen and Dock restores geometry')
    time.sleep(.2)
    report['focused_after_dock_menu'] = current()['active']
    state = desk.state()
    report['focus_owner_after_dock_menu'] = [w.get('shell_panel') or w['app_id']
                                            for w in state['windows'] if w['active']]
    report['dock_keyboard'] = state['dock_keyboard']
    if not report['focused_after_dock_menu']:
        assert report['focus_owner_after_dock_menu'] == ['dock'] and state['dock_keyboard']['active']
        assert state['dock_keyboard']['return_window'] == identity
    # Drag directly from the keyboard menu, without a preliminary activation click.
    move(original, 144)
    desk.send('mousedown', 1)
    try:
        for dx in (10, 24, 42, 56):
            move(original, 144 + dx)
    finally:
        desk.send('mouseup', 1)
    changed = wait(lambda: w if (w := current()) and w['x'] > original['x'] + 20 else None, 'title drag', 4)
    assert rect(changed)[2:] == rect(original)[2:] and changed['active'] and not desk.state()['dock_keyboard']['active']
    report['dragged'] = rect(changed)
    checks.append('title drag')

    # Hit the right edge of the frame, then shrink into free space.
    edge = changed['width'] - 2
    move(changed, edge)
    desk.send('mousedown', 1)
    try:
        for dx in (8, 20, 32, 44):
            move(changed, edge - dx)
    finally:
        desk.send('mouseup', 1)
    try:
        resized = wait(lambda: w if (w := current()) and not w['layout_pending']
                       and w['width'] <= changed['width'] - 32 else None, 'right frame edge resizes', 4)
    except AssertionError:
        report['failed_window'] = current()
        raise
    assert resized['height'] == changed['height'] and rect(resized)[:2] == rect(changed)[:2]
    report['resized'] = rect(resized)
    checks.append('right edge resize')

    if name == 'electron':
        def editor():
            return SESSION['read'](home / 'editor.json')
        assert report['client_inset'] == 0
        box = wait(lambda: e['box'] if (e := editor())['frame']['width'] == resized['width'] else None,
                   'Electron received the new width')
        x = round((resized['x'] + box['x'] + box['width']/2) * scale)
        y = round((resized['y'] + box['y'] + box['height']/2) * scale)
        desk.send('mousemove', x, y, 'click', 1)
        wait(lambda: editor()['focused'], 'Electron editor is focused')
        desk.send('type', 'restored')
        wait(lambda: editor()['text'] == 'restored', 'Electron client receives keyboard input')
        assert any(event['trusted'] and event['type'] == 'input' for event in editor()['events'])
        checks.append('resized editor receives trusted input')
    move(resized, 22)
    desk.send('click', 1)
    wait(lambda: not current(), 'red closes the original window', 5)
    checks.append('red closes')


def verify(name, desk, directory, args, home, report):
    with application(desk, name, args, home / name, report) as w:
        print(name, w['title'], rect(w), 'ssd_height', w.get('ssd_height'), flush=True)
        frame(desk).save(directory / f'{name}.png')
        assert ('ssd_height' in w) == args.ssd, 'wrong compositor configuration'
        height = w.get('ssd_height', 0)
        if args.ssd and name in ('linguist', 'electron'):
            assert height == HEIGHT, f'{name} did not get a system frame'
        if name == 'frameless':
            assert not height, 'frameless content gained a title bar'
        if height:
            assert height == HEIGHT
            exercise(desk, directory, name, report, home / name)
    trace = '\n'.join(report['trace'])
    if not args.ssd:
        assert not trace, trace
    else:
        assert 'zxdg_decoration_manager_v1' in trace, 'global is absent from registry'
        modes = [int(v) for v in re.findall(r'zxdg_toplevel_decoration_v1[@#]\d+\.configure\((\d+)\)', trace)]
        requested = [int(v) for v in re.findall(r'zxdg_toplevel_decoration_v1[@#]\d+\.set_mode\((\d+)\)', trace)]
        assert requested and modes and requested[0] == modes[0], trace
        assert height == (HEIGHT if modes[0] == 2 else 0), trace
        report['mode'] = 'SSD' if modes[0] == 2 else 'CSD'
    print(name, report.get('checks', []), flush=True)


def run_case(directory, args, result):
    with tempfile.TemporaryDirectory(prefix='luma-ssd-') as temp:
        home = Path(temp)
        run = directory / 'live'
        flags = ['--profile', args.profile]
        if not args.remote and args.scale != 1:
            flags += ['--max-output-size', '3200x2400']
        env = {FLAG: '1' if args.ssd else '0'}
        with SESSION['launch'](run, home, None, demo=False, extra_args=flags, remote=args.remote,
                               extra_env=env) as (_, live), ControlClient(live['runtime']) as control:
            result['core_sha256'] = live['compositor_build']['sha256']
            remote = RemoteInput(live, run, control) if args.remote else None
            try:
                desk = SESSION['Desktop'](run, live, control, remote)
                if args.scale != 1:
                    helpers = runpy.run_path(str(ROOT / 'scripts/verify-electron-window-frame.py'))
                    helpers['configure_scale'](desk, args.scale)
                result['output'] = desk.state()['outputs'][0]
                for name in args.apps:
                    report = result[name] = {}
                    try:
                        verify(name, desk, directory, args, home, report)
                    except Exception:
                        report['error'] = traceback.format_exc()
                        frame(desk).save(directory / f'{name}-failure.png')
                        print(report['error'][-650:], flush=True)
            finally:
                if remote:
                    assert remote.close(control)['phase'] == 'fenced'
            assert all('error' not in result[n] for n in args.apps), 'client validation failed'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--ssd', action='store_true')
    parser.add_argument('--remote', action='store_true')
    parser.add_argument('--scale', type=float, choices=(1, 1.25, 1.5, 2), default=1)
    parser.add_argument('--electron', type=Path)
    parser.add_argument('--apps', nargs='+', choices=('linguist', 'chrome', 'electron', 'frameless'))
    args = parser.parse_args()
    if not args.apps:
        args.apps = ['linguist', 'chrome'] + (['electron', 'frameless'] if args.electron else [])
    if 'linguist' in args.apps:
        args.linguist = next((ROOT / '.local/venv/lib').glob('python*/site-packages/PySide6/linguist'), None)
        if not args.linguist:
            parser.error('Qt Linguist was not found in the project virtual environment')
    if any(n in args.apps for n in ('electron', 'frameless')) and not args.electron:
        parser.error('Electron windows require --electron PATH')
    directory = ROOT / '.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='wayland-ssd-', dir=directory))
    print(directory, flush=True)
    result = {'passed': False, 'ssd': args.ssd, 'input': 'RFB' if args.remote else 'XTEST'}
    try:
        run_case(directory, args, result)
        result['passed'] = True
    finally:
        (directory / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
