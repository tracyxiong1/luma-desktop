#!/usr/bin/env python3
"""Observe an unmodified VS Code on a fresh private Luma desktop without editor options."""
import argparse
import hashlib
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

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def exercise(desk, code, home, output, result):
    live = desk.session
    env = {key: os.environ[key] for key in ('PATH', 'USER', 'LOGNAME') if key in os.environ}
    env.update(HOME=str(home), LANG='C.UTF-8', XDG_RUNTIME_DIR=live['xdg_runtime_dir'],
               WAYLAND_DISPLAY=live['wayland_display'], DBUS_SESSION_BUS_ADDRESS=live['dbus_address'],
               XDG_SESSION_TYPE='wayland', XDG_CURRENT_DESKTOP='Luma', WAYLAND_DEBUG='client',
               DISPLAY=live['xwayland_display'], XAUTHORITY=live['xwayland_authority'],
               LIBGL_ALWAYS_SOFTWARE='1')
    source = home / 'luma-test.txt'
    source.write_text('test')
    path = home / 'client.log'
    with path.open('wb') as log:
        app = subprocess.Popen([code, source], cwd=home, env=env, stdout=log, stderr=log, start_new_session=True)

    def current():
        if app.poll() is not None:
            raise RuntimeError(f'VS Code exited {app.returncode}')
        return next((w for w in desk.state()['windows'] if w['pid'] == app.pid and w['mapped']
                     and w['visible'] and w['buffer'] and not w['layout_pending'] and w['active']), None)

    def screenshot(name):
        capture(live['display'], live['xauthority'], None, live['host_window']).save(output / f'{name}.png')

    try:
        w = wait(lambda: w if (w := current()) and source.name in w['title'] else None, 'editor file', 30)
        result['window'] = w
        assert w['backend'] == 'wayland' and w['app_id'] == 'code'
        assert w.get('ssd_height') == {'A': None, 'B': 0, 'D': 38}[result['group']]
        print(w['title'], w['backend'], w.get('ssd_height'), flush=True)
        time.sleep(1)
        screenshot('editor')
        desk.send('key', 'Escape', 'ctrl+End', 'type', 'luma')
        time.sleep(.3)
        desk.send('key', 'ctrl+s')
        wait(lambda: source.read_text().strip() == 'testluma', 'typing and saving a file', 6)
        result['saved'] = source.read_text()
        wait(lambda: (now := current()) and now['title'] == w['title'], 'clean editor title')
        time.sleep(.2)
        screenshot('saved')
        desk.send('key', 'F11')
        wait(lambda: (w := current()) and w['fullscreen'], 'full screen', 6)
        desk.send('key', 'F11')
        restored = wait(lambda: w if (w := current()) and not w['fullscreen'] else None, 'restore', 6)
        result['restored'] = restored
        assert all(restored.get(k) == w.get(k) for k in ('id', 'x', 'y', 'width', 'height', 'ssd_height'))
        desk.send('key', 'ctrl+shift+p')
        time.sleep(.4)
        screenshot('commands')
        desk.send('key', 'Escape')
        time.sleep(.35)
        # These are XTEST actions on a fixed 1x VS Code fixture, never compositor hit tests.
        if result['close'] == 'editor':
            x, y = w['x'] + w['width'] - 16, w['y'] + 17
        else:
            x, y = w['x'] + 22, w['y'] - 19
        result['close_point'] = [x, y]
        desk.send('mousemove', x, y)
        time.sleep(.3)
        screenshot('close')
        desk.send('click', 1)
        app.wait(timeout=12)
        result['duplicate_close'] = result['group'] == 'D' and result['close'] == 'editor'
        result['exit'] = app.returncode
        assert app.returncode == 0
    except Exception:
        screenshot('failure')
        raise
    finally:
        if app.poll() is None:
            app.terminate()
            try:
                app.wait(timeout=8)
            except subprocess.TimeoutExpired:
                app.kill()
                app.wait(timeout=5)
        trace = [line for line in path.read_text(errors='replace').splitlines()
                 if 'zxdg_' in line and 'decoration' in line]
        result['trace'] = trace
        for action in ('set_mode', 'configure'):
            result[action] = [int(m) for m in re.findall(
                rf'zxdg_toplevel_decoration_v1[@#]\d+\.{action}\((\d+)\)', '\n'.join(trace))]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--code', required=True, type=Path, help='Official VS Code GUI executable')
    parser.add_argument('--group', choices=['A', 'B', 'D'], required=True)
    parser.add_argument('--session-root', type=Path, default=ROOT)
    parser.add_argument('--close', choices=['editor', 'luma'], default='editor')
    args = parser.parse_args()
    if args.close == 'luma' and args.group != 'D':
        parser.error('The system close button is only expected in group D')
    code = args.code.resolve(strict=True)
    metadata = code.parent / 'resources/app'
    result = {'completed': False, 'group': args.group, 'close': args.close,
              'version': json.loads((metadata/'package.json').read_text())['version'],
              'commit': json.loads((metadata/'product.json').read_text())['commit'],
              'sha256': hashlib.sha256(code.read_bytes()).hexdigest()}
    directory = ROOT / '.local/verification'
    directory.mkdir(exist_ok=True, parents=True)
    output = Path(tempfile.mkdtemp(prefix='ssd-editor-', dir=directory))
    print(output, flush=True)
    env = {'LUMA_EXPERIMENTAL_WAYLAND_SSD': '0' if args.group == 'A' else '1',
           'LUMA_TEST_CSD_OVERRIDE': '1' if args.group == 'D' else '0'}
    run = output / 'live'
    try:
        with tempfile.TemporaryDirectory(prefix='luma-code-') as temporary:
            home = Path(temporary)
            with SESSION['launch'](run, home, None, demo=False, session_root=args.session_root.resolve(),
                                   extra_env=env, extra_args=['--profile', 'debug', '--with-xwayland']) as (_, live), \
                    ControlClient(live['runtime']) as control:
                result['core_sha256'] = live['compositor_build']['sha256']
                exercise(SESSION['Desktop'](run, live, control), code, home, output, result)
                print(result['set_mode'], result['configure'], flush=True)
        if args.group == 'A':
            assert not result['trace']
        else:
            assert result['set_mode'] == [1]
            assert result['configure'] == ([1] if args.group == 'B' else [2])
        result['completed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        raise
    finally:
        (output/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
