#!/usr/bin/env python3
"""Operate stock client-decorated windows through Luma's real menus on a private display."""
import argparse
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import tempfile
import time
import traceback

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_top_window_menu, activate_window, activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
LABELS = dict(minimize='Minimize', maximize='Fill', unmaximize='Restore from Fill',
              fullscreen='Full Screen', unfullscreen='Exit Full Screen', close='Close Window')


def exercise(desk, args, directory, home, result):
    live = desk.session
    env = {key: os.environ[key] for key in ('PATH', 'USER', 'LOGNAME') if key in os.environ}
    env.update(HOME=str(home), LANG='C.UTF-8', XDG_RUNTIME_DIR=live['xdg_runtime_dir'],
               WAYLAND_DISPLAY=live['wayland_display'], DBUS_SESSION_BUS_ADDRESS=live['dbus_address'],
               XDG_SESSION_TYPE='wayland', XDG_CURRENT_DESKTOP='Luma', WAYLAND_DEBUG='client',
               DISPLAY=live['xwayland_display'], XAUTHORITY=live['xwayland_authority'],
               LIBGL_ALWAYS_SOFTWARE='1')
    if args.code:
        code = args.code.resolve(strict=True)
        result['version'] = json.loads((code.parent/'resources/app/product.json').read_text())['version']
        source = home/'luma-test.txt'
        source.write_text('test')
        command = [code, source]
        name, title = 'code', source.name
    else:
        chrome = '/usr/bin/google-chrome-stable'
        result['version'] = subprocess.check_output([chrome, '--version'], text=True, env=env, timeout=5).strip()
        command = [chrome, '--no-first-run', 'about:blank']
        name, title = 'google-chrome', 'about:blank'
    path = home/'client.log'
    with path.open('wb') as log:
        app = subprocess.Popen(command, cwd=home, env=env, stdout=log, stderr=log, start_new_session=True)

    def find():
        return next((w for w in desk.state()['windows'] if w['pid'] == app.pid and w['mapped']
                     and w['app_id'] == name and title in w['title']
                     and not w['layout_pending'] and w['buffer']), None)

    def current():
        return next((w for w in desk.state()['windows'] if w['id'] == identity and w['mapped']), None)

    def screenshot(name):
        capture(live['display'], live['xauthority'], None, live['host_window']).save(directory/f'{name}.png')

    def rect(w):
        return [w[k] for k in ('x', 'y', 'width', 'height')]

    def confirm_input(event):
        if args.code:
            previous = source.read_text().strip()
            text = event['operation']
            desk.send('key', 'ctrl+End', 'type', text)
            time.sleep(.3)
            desk.send('key', 'ctrl+s')
            wait(lambda: source.read_text().strip() == previous+text, text+' editor input and save', 6)
            event['saved'] = source.read_text().strip()
        else:
            desk.send('key', 'ctrl+t')
            event['second_tab'] = wait(lambda: w['title'] if (w := current()) and title not in w['title']
                                       else None, 'create new tab')
            desk.send('key', 'ctrl+w')
            wait(lambda: title in current()['title'], 'return to blank tab')

    def perform(op):
        print(op, flush=True)
        event = {'operation': op}
        result['events'].append(event)
        if op == 'activate':
            event['via'] = 'dock icon'
            activate_window(desk.control, desk.run, identity, desk.send, settle=True)
        elif args.menu == 'top':
            event['via'] = 'window menu'
            event['reply'] = activate_top_window_menu(desk, identity, op, LABELS[op],
                                                      expected='applied' if op == 'minimize' else 'submitted')
        else:
            event['via'] = 'dock menu'
            event['reply'] = activate_window_menu(desk.control, desk.run, identity, desk.send,
                                                  operation=op)['window_action']
        if op == 'close':
            wait(lambda: not current(), 'the original client closed', 10)
            app.wait(timeout=15)
            result['exit'] = app.returncode
            assert app.returncode == 0
            return

        def ready():
            w = current()
            if not w or w['layout_pending']:
                return None
            if op == 'minimize':
                return w if w['minimized'] and not w['visible'] else None
            if w['visible'] and not w['minimized'] and w['maximized'] == (op == 'maximize') and (
                    w['fullscreen'] == (op == 'fullscreen')):
                return w

        w = wait(ready, op+' target state', 8)
        event['first_rect'] = rect(w)
        if op != 'minimize':
            expected = output if op == 'fullscreen' else output['work_area'] if op == 'maximize' else original
            w = wait(lambda: now if (now := ready()) and rect(now) == rect(expected) else None,
                     op+' committed geometry', 4)
        event['rect'] = rect(w)
        event['active'] = w['active']
        event['focus'] = desk.state()['dock_keyboard']
        if op == 'minimize':
            return
        if not w['active'] and args.legacy_focus:
            assert event['focus']['active'] and event['focus']['return_window'] == identity, event
            desk.send('key', 'Escape')
            event['escape'] = True
        wait(lambda: current()['active'] and not desk.state()['dock_keyboard']['active'],
             'focus restored to original client after '+op, 3)
        confirm_input(event)
        if op in ('maximize', 'fullscreen', 'unfullscreen'):
            time.sleep(.25)
            screenshot(op)

    try:
        output = result['output'] = desk.state()['outputs'][0]
        original = result['window'] = wait(find, name+' normal window', 30)
        identity = original['id']
        assert original['backend'] == 'wayland' and original.get('ssd_height') == (0 if args.ssd else None)
        time.sleep(1)
        if not current()['active']:
            result['activation_needed'] = True
            activate_window(desk.control, desk.run, identity, desk.send, settle=True)
            wait(lambda: current()['active'], 'Dock initially focuses the client')
        if args.code:
            # Let the stock first-run welcome layer appear before dismissing it.
            # The strict path never sends Escape during or after the menu actions.
            time.sleep(5)
            desk.send('key', 'Escape')
            time.sleep(.7)
            result['initial_edit'] = {'operation': 'before'}
            confirm_input(result['initial_edit'])
        screenshot('original')
        for action in ('minimize', 'activate', 'maximize', 'unmaximize', 'fullscreen', 'unfullscreen'):
            perform(action)
        perform('close')
    except Exception:
        screenshot('failure')
        result['failure_state'] = desk.state()['dock_keyboard']
        result['failure_window'] = current() if 'identity' in locals() else None
        shell = SESSION['read'](desk.run/'shell-state.json')
        result['last_action'] = shell.get('window_actions', {}).get('last')
        result['failure_menu'] = shell.get('top_panel', {}).get('menu')
        raise
    finally:
        if app.poll() is None:
            app.terminate()
            try:
                app.wait(timeout=8)
            except subprocess.TimeoutExpired:
                app.kill()
                app.wait(timeout=5)
        lines = path.read_text(errors='replace').splitlines()
        result['trace'] = [line for line in lines if 'zxdg_' in line and 'decoration' in line]
        result['geometry_trace'] = [line for line in lines if re.search(
            r'xdg_(surface|toplevel)[#@]\d+\.(configure|ack_configure|set_window_geometry)\(', line)]
    trace = '\n'.join(result['trace'])
    if args.ssd:
        for action in ('configure', 'set_mode'):
            modes = re.findall(rf'zxdg_toplevel_decoration_v1[@#]\d+\.{action}\((\d+)\)', trace)
            assert modes and set(modes) == {'1'}, trace
    else:
        assert not trace


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--code', type=Path, help='VS Code GUI executable. Defaults to system Chrome.')
    parser.add_argument('--menu', choices=['top', 'dock'], default='top')
    parser.add_argument('--ssd', action='store_true')
    parser.add_argument('--legacy-focus', action='store_true', help='Allow Escape to return from older menus')
    parser.add_argument('--remote', action='store_true', help='Use RFB input at 2x')
    args = parser.parse_args()
    parent = ROOT/'.local/verification'
    parent.mkdir(exist_ok=True, parents=True)
    directory = Path(tempfile.mkdtemp(prefix='csd-actions-', dir=parent))
    print(directory, flush=True)
    result = {'passed': False, 'application': 'code' if args.code else 'chrome', 'menu': args.menu,
              'legacy_focus': args.legacy_focus, 'ssd': args.ssd, 'input': 'RFB' if args.remote else 'XTEST', 'events': []}
    env = {'LUMA_EXPERIMENTAL_WAYLAND_SSD': '1' if args.ssd else '0', 'LUMA_TEST_CSD_OVERRIDE': '0'}
    run = directory/'live'
    try:
        with tempfile.TemporaryDirectory(prefix='luma-csd-actions-') as temporary:
            home = Path(temporary)
            with SESSION['launch'](run, home, None, demo=False, remote=args.remote, extra_env=env,
                                   extra_args=['--profile', 'debug', '--with-xwayland']) as (_, live), \
                    ControlClient(live['runtime']) as control:
                result['core_sha256'] = live['compositor_build']['sha256']
                remote = RemoteInput(live, run, control) if args.remote else None
                try:
                    desk = SESSION['Desktop'](run, live, control, remote)
                    if remote:
                        runpy.run_path(str(ROOT/'scripts/verify-electron-window-frame.py'))['configure_scale'](desk, 2)
                    exercise(desk, args, directory, home, result)
                finally:
                    if remote:
                        assert remote.close(control)['phase'] == 'fenced'
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        raise
    finally:
        (directory/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
