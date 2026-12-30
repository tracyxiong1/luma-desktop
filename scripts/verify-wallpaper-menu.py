#!/usr/bin/env python3
"""Exercise the native wallpaper context menu with an isolated seat and XDG Desktop."""
import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import runpy
import shlex
import sys
import tempfile
import time

from PIL import ImageChops

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import path_identity, source_digests, verification_root, wait
from validation_remote import RemoteInput
from validation_wallpaper import filled, near
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
FILES = 'org.luma.Files'
BLANK = (32, 100)


def exercise(desk, directory, commands, record, *, reconnect=False):
    session, send, run = desk.session, desk.send, desk.run

    def read(name):
        return SESSION['read'](run/(name+'.json'))

    def metrics():
        return desk.control.request('metrics')

    def menu():
        return read('shell-state').get('wallpaper_ui', {})

    def image():
        return capture(session['display'], session['xauthority'], None, session['host_window'])

    def shown():
        return desk.state()['workspaces']['desktop_shown']

    def diagnostic(name):
        m = metrics()
        image().save(run/(name+'-failure.png'))
        print(name, menu(), {key: m[key] for key in ('shell_popup_geometry', 'pointer_grabbed',
              'pointer_buttons_pressed', 'pointer_internal_pressed_count', 'pointer_window')},
              m['shell_input']['popup_authority'], flush=True)

    def press(point, owner=None):
        send('mousemove', *point)
        wait(lambda: metrics()['pointer_window'] == owner, 'the intended surface owns the pointer')
        send('mousedown', 3)
        wait(lambda: metrics()['pointer_buttons_pressed'] == 1, 'right press reaches the seat')
        assert not menu().get('menu'), 'a press alone opened the menu'

    def release():
        send('mouseup', 3)
        wait(lambda: (m := metrics())['pointer_buttons_pressed'] == m['pointer_internal_pressed_count'] == 0,
             'both the physical and seat button sets drain')

    def closed():
        def released():
            shell, m = read('shell-state'), metrics()
            return (not shell.get('wallpaper_ui', {}).get('menu')
                    and not m['shell_popup_geometry'] and not m['pointer_grabbed']
                    and shell['launch_actions']['presses'] == 0
                    and all(shell['popup_authority'][k] == 0 for k in ('captures', 'openings', 'bound_windows')))
        wait(released, 'popup and input authority dismissed')

    def no_launch(*, other_popup=False, disabled=False):
        # Sample after delivery so delayed opening is also a failure.
        until = time.monotonic() + .3
        while True:
            assert (disabled or not menu().get('menu')) and not desk.window(FILES) and not shown()
            if not other_popup:
                assert not metrics()['shell_popup_geometry']
            if time.monotonic() >= until:
                return
            time.sleep(.025)

    def open_menu(enabled=True, origin=BLANK):
        press(origin)
        release()

        def ready():
            ui = menu()
            popup = metrics()['shell_popup_geometry']
            box = ui.get('open_desktop', {})
            if (popup and ui.get('menu') and box.get('enabled') is enabled
                    and (not enabled or box.get('focused')) and box.get('width') and box.get('height')):
                x = round(box['x'] + box['width']/2)
                y = round(box['y'] + box['height']/2)
                # QML can report the row before the popup's first native configure.
                if (0 <= box['x'] < box['x'] + box['width'] <= popup['width']
                        and 0 <= box['y'] < box['y'] + box['height'] <= popup['height']):
                    return popup['x'] + x, popup['y'] + y

        try:
            point = wait(ready, 'native popup and matching Open Desktop Folder button', timeout=4)
        except AssertionError:
            diagnostic('opening')
            raise
        assert not shown() and not desk.window(FILES)
        return point

    note = wait(lambda: next((w for w in desk.state()['windows'] if w['pid'] == session['demo_pid']
                              and w['visible'] and w['buffer'] and not w['layout_pending']), None), 'live Notes')
    assert desk.state()['outputs'][0]['scale'] == 1
    wait(lambda: desk.state().get('wallpaper_click') == 'always', 'primary click policy enabled')
    send('mousemove', *BLANK)
    wait(lambda: metrics()['pointer_window'] is None, 'exposed wallpaper')

    if reconnect:
        assert len(desk.state()['outputs']) == 2

        def connect_secondary(connected):
            reply = (desk.remote.set_secondary_connected(connected) if desk.remote else
                     desk.control.request('set_virtual_secondary_connected', connected=connected))
            assert reply['status'] == 'accepted', reply
            wait(lambda: len(outputs := desk.state()['outputs']) == (2 if connected else 1)
                 and outputs[0]['presented_configuration_id'] == reply['configuration_id'],
                 'the requested display configuration is presented')

        # Rebuilding the wallpaper while it owns a menu or a pending press
        # must retire both the popup and its input capture, without a restart.
        for opened in (True, False):
            if opened:
                open_menu()
                connect_secondary(False)
            else:
                press(BLANK)
                try:
                    connect_secondary(False)
                finally:
                    release()
            closed()
            no_launch()
            connect_secondary(True)
            closed()
            no_launch()
            open_menu()
            send('key', 'Escape')
            closed()
            no_launch()
            live = read('session')
            assert live['shell_pid'] == session['shell_pid'] and live['shell_restarts'] == 0
            record('reconnecting a display retires the '+('open menu' if opened else 'held press')
                   +' and the original Shell accepts another right click')
        return

    def painted():
        frame = image()
        return frame if near(frame.getpixel(BLANK), filled(frame.size).getpixel(BLANK)) else None

    before = wait(painted, 'visible bundled wallpaper at the target pixel')
    before.save(run/'desktop.png')
    point = open_menu()
    wait(lambda: (frame := image()).getpixel(point) != before.getpixel(point) and frame,
         'popup is actually painted').save(run/'menu.png')
    send('key', 'Escape')
    closed()
    no_launch()
    record('the exposed wallpaper opens its menu on release and Escape closes it without launching')

    press(BLANK)
    send('mousemove', 32, 180, 'sleep', .12, 'mousemove', *BLANK)
    release()
    no_launch()
    send('keydown', 'Shift_L')
    try:
        press(BLANK)
        release()
    finally:
        send('keyup', 'Shift_L')
    no_launch()
    send('click', 4)
    no_launch()
    record('returning drag, modified right click and scroll preserve the window scene')

    press(BLANK)
    send('mousedown', 1)
    try:
        wait(lambda: metrics()['pointer_buttons_pressed'] == 2, 'both buttons reach the compositor')
        assert not menu().get('menu') and not shown()
    finally:
        send('mouseup', 1)
    wait(lambda: metrics()['pointer_buttons_pressed'] == 1, 'the secondary button is still down')
    release()
    no_launch()
    open_menu()
    send('key', 'Escape')
    closed()
    record('overlapping right and left clicks drain without action and the next right click works')

    def retired():
        try:
            wait(lambda: not menu().get('menu') and not (m := metrics())['shell_popup_geometry']
                 and not m['pointer_grabbed'] and not m['pointer_buttons_pressed'],
                 'the original popup and input grab both retire', timeout=3)
        except AssertionError:
            diagnostic('retired')
            raise

    for opened in (True, False):
        if opened:
            open_menu()
        else:
            press(BLANK)
        if desk.remote:
            desk.remote.close(desk.control)
            desk.remote = None
            retired()
            desk.remote = RemoteInput(session, run, desk.control)
        else:
            peer = X11Windows(session['display'], session['xauthority'])
            try:
                other = peer.create('Isolated wallpaper focus target')
                send('windowmove', other, 880, 40)
                peer.map(other)
                send('windowfocus', '--sync', other)
                if not opened:
                    release()
                retired()
            finally:
                send('windowfocus', '--sync', session['host_window'])
                peer.close()
        if opened:
            send('key', 'Return')
        no_launch()
        open_menu()
        send('key', 'Escape')
        closed()
        no_launch()
        record(('input retirement' if desk.remote else 'host focus loss') +
               (' dismisses the original menu and permits a fresh click' if opened else ' cancels a held click'))

    handle = wait(lambda: next((h for h in read('qt-ime').get('chrome', {}).get('resizeFrame', {}).get('handles', [])
                                if h['name'] == 'left'), None), 'actual Notes resize handle')
    edge = note['x'] + handle['x'] + handle['w']//2, note['y'] + handle['y'] + handle['h']//2
    for target in (edge, (note['x'] + 94, note['y'] + 168)):
        press(target, note['id'])
        release()
        no_launch()
        send('key', 'Escape')
    record('Notes and its actual resize edge receive their own right clicks')

    panel = wait(lambda: next((w for w in desk.state()['windows'] if w['shell_panel'] == 'desktop_items'
                               and w['visible'] and w['buffer']), None), 'visible desktop icon surface')
    row = wait(lambda: next((row for row in read('shell-state')['desktop_items_ui']['rows']
                             if row['name'] == 'Brief.txt'), None), 'desktop icon')
    press(desk.hit_point(panel, row), panel['id'])
    release()
    wait(lambda: metrics()['shell_popup_geometry'], 'the existing icon context menu opens')
    no_launch(other_popup=True)
    send('key', 'Escape')
    closed()
    record('the desktop icon retains its distinct context menu')

    send('mousemove', *BLANK, 'click', 1)
    wait(lambda: shown() and note['id'] not in metrics()['presented_windows'], 'primary click reveals the desktop')
    send('click', 1)
    wait(lambda: not shown() and note['id'] in metrics()['presented_windows'], 'primary click restores Notes')
    record('both directions of primary-click Show Desktop still work')

    open_menu()
    send('key', 'Super_L+l')
    wait(lambda: metrics()['session_lock'] == 'locked', 'the isolated native locker takes the seat')
    closed()
    (commands/'draw').touch()
    wait(lambda: image().getextrema() == tuple((v, v) for v in LOCK['LOCK_COLOR']), 'locker fills the output')
    send('mousemove', *BLANK, 'click', 3)
    no_launch()
    assert metrics()['session_lock'] == 'locked'
    send('key', 'a', 'Return')
    wait(lambda: metrics()['session_lock'] == 'unlocked', 'test locker releases the seat')
    no_launch()
    record('locking dismisses the popup and a locked right click cannot replay after unlock')

    identity = path_identity(directory)
    windows = set()
    for method in ('keyboard', 'pointer'):
        # Make the second listing distinguishable from the first state file.
        (directory/(method+'.txt')).write_text(method)
        expected = sorted(p.name for p in directory.iterdir())
        point = open_menu()
        if method == 'keyboard':
            send('keydown', 'Return')
            release_action = ('keyup', 'Return')
        else:
            send('mousemove', *point, 'mousedown', 1)
            release_action = ('mouseup', 1)
        try:
            wait(lambda: read('shell-state')['launch_actions']['presses'] == 1,
                 'the menu has captured the real '+method+' press')
            assert not desk.window(FILES) and menu()['menu']
        finally:
            send(*release_action)
        closed()

        def opened():
            app = desk.window(FILES)
            state = read('files-state')
            return (app and app['active'] and app['id'] not in windows and not state.get('busy', True)
                    and not state.get('error') and state['path'] == str(directory)
                    and sorted(row['name'] for row in state['rows']) == expected and app)

        app = wait(opened, 'new foreground Files window with the exact custom Desktop listing')
        assert path_identity(directory) == identity and (directory/'Brief.txt').read_text() == 'Planning\n'
        windows.add(app['id'])

        def painted_listing():
            # The reader can commit a complete directory before the client
            # presents it. Check the last name cell in the actual frame.
            rows = read('files-state').get('ui', {}).get('visibleRows', [])
            if sorted(row['name'] for row in rows) != expected:
                return None
            box = rows[-1]['detailCells'][0]
            x, y = app['x'] + round(box['x']), app['y'] + round(box['y'])
            frame = image()
            cell = frame.crop((x, y, x + round(box['width']), y + round(box['height'])))
            low, high = cell.convert('L').getextrema()
            return frame if high - low > 70 else None

        wait(painted_listing, 'the last filename is rendered').save(run/(method+'.png'))
        send('key', 'ctrl+w')
        wait(lambda: not desk.window(FILES), 'Files closes before the next activation')
        record(method+' opens the configured XDG Desktop, not HOME or its Desktop decoy')

    def feedback(name, baseline):
        # Native popup geometry is reported only for the active grab. Also
        # inspect the part of the message that would disappear behind Notes.
        def painted_message():
            ui, m = menu(), metrics()
            popup, row = m['shell_popup_geometry'], ui.get('open_desktop')
            if not (ui.get('menu') and row and popup and m['pointer_grabbed']
                    and (ui['error'] or not row['enabled'])
                    and all(popup[k] == round(ui[k]) for k in ('width', 'height'))):
                return None
            left = max(popup['x'] + 12, note['x'] + 10)
            top = round(popup['y'] + row['y'] + row['height']) + 3
            right = min(popup['x'] + popup['width'] - 14, note['x'] + note['width'] - 10)
            bottom = popup['y'] + popup['height'] - 7
            if bottom <= top or right <= left:
                return None
            region = left, top, right, bottom
            frame = image()
            message = frame.crop(region)
            low, high = message.convert('L').getextrema()
            diff = ImageChops.difference(message, baseline.crop(region)).convert('L')
            if high - low > 70 and sum(diff.histogram()[3:]) > (right-left)*(bottom-top)/2:
                return frame

        try:
            wait(painted_message, name+' message painted above Notes', timeout=3).save(run/(name+'.png'))
        except AssertionError:
            diagnostic(name)
            raise

    @contextmanager
    def stale_press(name):
        baseline = image()
        open_menu()
        send('keydown', 'Return')
        try:
            wait(lambda: read('shell-state')['launch_actions']['presses'] == 1, 'action held before change')
            last = read('shell-state')['launch_actions']['last']
            yield
        finally:
            send('keyup', 'Return')
        outcome = wait(lambda: (action := read('shell-state')['launch_actions'])['presses'] == 0
                       and action['last'] != last and action['last'], 'release checks the original directory')
        assert outcome['event'] == 'local_rejection' and not outcome['sent']
        no_launch(other_popup=True, disabled=True)
        feedback(name, baseline)
        send('key', 'Escape')
        closed()

    moved = directory.with_name('Moved')
    with stale_press('removed'):
        directory.rename(moved)
    record('a folder removed between press and release cancels the pending launch')
    baseline = image()
    open_menu(enabled=False)
    feedback('disabled', baseline)
    send('key', 'Return')
    no_launch(other_popup=True, disabled=True)
    send('key', 'Escape')
    closed()
    screen = desk.state()['outputs'][0]
    corner = 40, screen['height'] - 8
    open_menu(enabled=False, origin=corner)

    def above_edge():
        ui, popup = menu(), metrics()['shell_popup_geometry']
        return (popup and all(popup[k] == round(ui[k]) for k in ('width', 'height'))
                and 0 <= popup['y'] < popup['y'] + popup['height'] <= corner[1] and popup)

    wait(above_edge, 'the disabled menu and hint fit above the lower screen edge')
    image().save(run/'bottom.png')
    moved.rename(directory)
    wait(lambda: read('shell-state')['desktop_items_ui'].get('count'), 'the live desktop directory returns')
    send('key', 'Escape')
    closed()
    record('a missing XDG Desktop disables the action and cannot fall back to another directory')

    with stale_press('replaced'):
        directory.rename(moved)
        directory.mkdir()
        (directory/'Replacement.txt').touch()
        assert path_identity(directory) != identity
    record('a same-path replacement with a different inode invalidates the original press')

    alias = directory.with_name('Alias')
    alias.symlink_to(directory, target_is_directory=True)
    with stale_press('redirected'):
        (run.parent/'profile/config/user-dirs.dirs').write_text('XDG_DESKTOP_DIR="$HOME/Alias"\n')
        assert alias.samefile(directory)
    record('redirecting XDG Desktop to a different path cancels the press even for the same inode')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='release')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--chinese', action='store_true')
    parser.add_argument('--dark', action='store_true')
    parser.add_argument('--output-reconnect', action='store_true',
                        help='test unplugging a second display with an open menu and a held press')
    args = parser.parse_args()
    if not __debug__:
        parser.error('the verifier requires Python assertions')
    base = Path(tempfile.mkdtemp(prefix='wallpaper-menu-', dir=verification_root(ROOT)))
    print(base, flush=True)
    home, profile, run, commands = base/'home', base/'profile', base/'live', base/'commands'
    directory = home/'Lab Desktop'
    directory.mkdir(parents=True)
    (home/'Desktop').mkdir()
    (directory/'Brief.txt').write_text('Planning\n')
    commands.mkdir()
    lease = SessionProfile(profile)
    config = Path(lease.environment()['XDG_CONFIG_HOME'])
    lease.close()
    (config/'user-dirs.dirs').write_text('XDG_DESKTOP_DIR="$HOME/Lab Desktop"\n')
    (config/'show-desktop-items').write_text('1\n')
    (config/'luma').mkdir(mode=0o700)
    scheme = 'dark' if args.dark else 'light'
    write_private_json(config/'luma/appearance.json',
                       dict(version=1, scheme=scheme, reduce_motion=True, wallpaper_click='always'))
    sources = source_digests(ROOT, ROOT,
        drivers=('scripts/verify-wallpaper-menu.py', 'scripts/verify-session-profile.py',
                 'scripts/verify-session-lock.py', 'tests/clients/session-lock.c'),
        runtime=('shell/WallpaperWindow.qml', 'shell/DockMenuControls.qml', 'shell/main.py',
                 'shell/Shell.qml', 'scripts/wallpaper.py',
                 'shell/launch_owners.py', 'shell/panel_translations.py', 'shell/popup_authority.py',
                 'scripts/run-session.py', 'files/main.py'))
    result = dict(passed=False, profile=args.profile, remote_input=args.remote_input, scheme=scheme,
                  chinese=args.chinese, source_sha256=sources, checks=[],
                  command=['.local/venv/bin/python', '-Bu', 'scripts/verify-wallpaper-menu.py', *sys.argv[1:]])

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    try:
        binary, _ = LOCK['build_fixture'](base)
        locker = base/'locker'
        locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
        locker.chmod(0o700)
        flags = ['--profile', args.profile, '--session-locker', str(locker)]
        if args.output_reconnect:
            flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.25']
        env = {'LC_ALL': 'zh_CN.UTF-8'} if args.chinese else {}
        with SESSION['launch'](run, home, profile, remote=args.remote_input,
                               extra_args=flags, extra_env=env) as (process, session):
            exe = Path('/proc', str(session['compositor_pid']), 'exe')
            assert session['display'] != ':1' and exe.resolve() == ROOT/'target'/args.profile/'luma-compositor'
            result['compositor_sha256'] = hashlib.sha256(exe.read_bytes()).hexdigest()
            assert result['compositor_sha256'] == session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = SESSION['Desktop'](run, session, control, remote)
                try:
                    exercise(desk, directory, commands, record, reconnect=args.output_reconnect)
                finally:
                    if desk.remote:
                        desk.remote.close(control)
        assert process.returncode == 0
        faults = [line for line in (run/'shell.log').read_text(errors='replace').splitlines()
                  if 'Traceback (most recent call last)' in line or 'No such method WallpaperWindow' in line
                  or 'WallpaperWindow.qml:' in line or 'DockMenuControls.qml:' in line or
                  ('.qml:' in line and any(key in line for key in ('Error:', 'Unable to assign', 'Binding loop')))]
        assert not faults, 'Shell reported a QML or Python error, see live/shell.log'
        record('the Shell reports no QML errors or Python tracebacks through shutdown')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
