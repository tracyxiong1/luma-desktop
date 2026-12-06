#!/usr/bin/env python3
"""Compare the browser's native Paste on an independent, nested Wayland display."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import subprocess
import tempfile
import time

from capture import capture
from display_lease import DisplayLease, cleanup_xserver_paths, snapshot_xserver_paths, wait_xserver
from selection_fixture import SelectionFixture, build_client
from validation import wait
from validation_ime import chromium_input_events

ROOT = Path(__file__).resolve().parents[1]
paste = runpy.run_path(str(ROOT/'scripts/verify-chromium-paste-menu.py'))
host = runpy.run_path(str(ROOT/'scripts/verify-pointer-gestures.py'))
ORIGINAL = 'Selected text before paste'
COPIED = 'Text from reference Wayland'
WIDTH, HEIGHT = 800, 600


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runtime', type=Path, help='extracted Debian compositor and library packages')
    parser.add_argument('--compositor', choices=('weston', 'sway'), default='sway')
    parser.add_argument('--menu-trigger', choices=('keyboard', 'pointer'), default='pointer')
    parser.add_argument('--editor', choices=('input', 'rich'), default='input')
    parser.add_argument('--require-paste-events', action='store_true',
                        help='require Paste and beforeinput without an edit after a real clipboard withdrawal')
    parser.add_argument('browser', type=Path)
    parser.add_argument('output', type=Path, help='new directory for the result and private traces')
    args = parser.parse_args()
    prefix = args.runtime.resolve()/'usr'
    libraries = prefix/'lib/x86_64-linux-gnu'
    compositor = prefix/'bin'/args.compositor
    browser = args.browser.resolve(strict=True)
    base = args.output.resolve()
    base.mkdir(mode=0o700)
    trace = base/'chromium.log'
    copied = base/'copy.txt'
    copied.write_text(COPIED)
    proof = {'compositor': args.compositor, 'menu_trigger': args.menu_trigger,
             'editor': args.editor, 'required_paste_events': args.require_paste_events, 'passed': False}
    try:
        proof['browser'] = subprocess.check_output([browser, '--version'], text=True, timeout=10).strip()
        with browser.open('rb') as binary:
            proof['browser_sha256'] = hashlib.file_digest(binary, 'sha256').hexdigest()
        with tempfile.TemporaryDirectory(prefix='luma-paste-reference-') as temporary, ExitStack() as stack:
            runtime = Path(temporary)
            home = runtime/'home'
            home.mkdir(mode=0o700)
            lease = stack.enter_context(DisplayLease(100, 200))
            display = f':{lease.number}'
            auth = runtime/'xauthority'
            subprocess.run(['xauth', '-f', auth, 'add', display, '.', secrets.token_hex(16)],
                           check=True, capture_output=True)
            env = dict(host['environment'](runtime), DISPLAY=display, XAUTHORITY=str(auth),
                       HOME=str(home), LANG='C.UTF-8', LC_ALL='C.UTF-8', WAYLAND_DISPLAY='wayland-reference')
            xvfb = host['launch'](stack, base/'xvfb.log',
                                  ['Xvfb', display, '-screen', '0', f'{WIDTH}x{HEIGHT}x24',
                                   '-nolisten', 'tcp', '-auth', auth, '-noreset'],
                                  env, pass_fds=(lease.fd,))
            wait_xserver(xvfb, lease.number)
            lease_paths = snapshot_xserver_paths(xvfb, lease.number)

            def close_display():
                host['stop'](xvfb)
                proof['cleanup'] = cleanup_xserver_paths(xvfb, lease_paths)

            stack.callback(close_display)
            if args.compositor == 'weston':
                backend = libraries/'libweston-10/x11-backend.so'
                shell = libraries/'weston/kiosk-shell.so'
                server_env = dict(env, LD_LIBRARY_PATH=f'{libraries}:{libraries}/weston',
                                  WESTON_MODULE_MAP=f'x11-backend.so={backend};kiosk-shell.so={shell}')
                command = [compositor, '--no-config', '--backend=x11-backend.so', '--shell=kiosk-shell.so',
                           '--socket=wayland-reference', f'--width={WIDTH}', f'--height={HEIGHT}',
                           '--use-pixman', '--idle-time=0']
                window_pattern = r'x11 output 800x600, window id (\d+)'
            else:
                server_env = dict(env, LD_LIBRARY_PATH=str(libraries), WLR_BACKENDS='x11',
                                  WLR_RENDERER='pixman', WLR_X11_OUTPUTS='1')
                server_env.pop('WAYLAND_DISPLAY', None)
                config = runtime/'sway.conf'
                config.write_text('xwayland disable\noutput * mode 800x600\ndefault_border none\n'
                                  'focus_follows_mouse no\nfor_window [app_id=".*"] fullscreen enable\n')
                command = [compositor, '--config', config]
            log = base/f'{args.compositor}.log'
            proof['version'] = subprocess.check_output([compositor, '--version'], env=server_env,
                                                      text=True, timeout=10).strip()
            process = host['launch'](stack, log, command, server_env)

            def listening():
                if process.poll() is not None:
                    raise RuntimeError(f'{args.compositor} exited {process.returncode}')
                return next((socket for socket in runtime.glob('wayland-*') if socket.is_socket()), None)

            socket = wait(listening, 'the reference compositor listens', 8)
            env['WAYLAND_DISPLAY'] = socket.name

            def send(*commands):
                return subprocess.check_output(['xdotool', *map(str, commands)], env=env, text=True, timeout=5).strip()

            if args.compositor == 'weston':
                window = wait(lambda: re.search(window_pattern, log.read_text()), 'Weston X11 host window', 5)[1]
            else:
                def x11_window():
                    tree = subprocess.check_output(['xwininfo', '-root', '-tree'], env=env, text=True, timeout=5)
                    (base/'x11-tree.txt').write_text(tree)
                    return re.search(r'^\s+(0x[0-9a-f]+)\s+.*\b800x600\+\d+\+\d+', tree, re.MULTILINE)
                window = int(wait(x11_window, 'Sway X11 host window', 5)[1], 16)
            send('windowmove', window, 0, 0, 'windowfocus', window)
            client = build_client(runtime/'build')
            session = dict(runtime=str(runtime), wayland_display=socket.name)
            source = stack.enter_context(SelectionFixture(client, session, base))
            focused = source.wait(lambda state: state.get('keyboard_focus') and state, 'source has Wayland focus')
            send('key', 'F8')
            source.wait(lambda state: state['input_serial'] != focused['input_serial'], 'source has real key serial')
            source.command('offer', 'text/plain;charset=utf-8', copied, 'text/plain', copied)
            source.command('sync')

            browser_env = dict(env, WAYLAND_DEBUG='client')
            child = host['launch'](stack, trace, [
                browser, '--ozone-platform=wayland', '--disable-gpu', '--enable-logging=stderr',
                '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
                '--disable-component-update', '--password-store=basic',
                f'--user-data-dir={runtime}/profile',
                '--app=' + (ROOT/'tests/clients/chromium.html').as_uri() +
                f'?luma-input-trace=1&luma-pointer-geometry=1&editor={args.editor}',
            ], browser_env)

            def text_since(offset=0):
                with trace.open('rb') as log:
                    log.seek(offset)
                    return log.read().decode(errors='replace')

            def offered(offset=0):
                matches = paste['OFFER'].findall(text_since(offset))
                return matches[-1] if matches else None

            offer = wait(lambda: (value := offered()) and value != 'nil' and value,
                         'the active reference clipboard reaches the browser', 16)
            wait(lambda: 'Luma Chromium Probe' in text_since() and child.poll() is None,
                 'the probe page appears', 10)
            focus = wait(lambda: next((event for event in chromium_input_events(text_since().splitlines())
                                      if event['type'] == 'focus' and event['target'] == 'entry'
                                      and event['documentFocused'] and event.get('entryBounds')), None),
                         'the focused probe reports its editor bounds')
            x, y, width, height = focus['entryBounds']
            proof['editor_bounds'] = focus['entryBounds']
            editor_point = (round(x + min(48, width/2)), round(y + height/2))
            if args.menu_trigger == 'pointer':
                probe_point = (WIDTH//2+60, HEIGHT//2+40)
                offset = trace.stat().st_size
                send('mousemove', *probe_point)
                motion = wait(lambda: next((event['pointerPoint']
                                            for event in chromium_input_events(text_since(offset).splitlines())
                                            if event.get('pointerPoint')), None),
                              'the browser receives the reference pointer motion')
                proof['pointer_origin'] = [origin - reported for origin, reported in zip(probe_point, motion, strict=True)]
                editor_point = tuple(round(coordinate + origin)
                                     for coordinate, origin in zip(editor_point, proof['pointer_origin'], strict=True))

            def last_input():
                return next((event for event in chromium_input_events(reversed(text_since().splitlines()))
                             if event['type'] == 'input' and event['target'] == 'entry'), None)

            def seed():
                send('key', 'ctrl+a', 'type', '--clearmodifiers', ORIGINAL)
                wait(lambda: (event := last_input()) and event['value'] == ORIGINAL, 'editor contains test selection')

            def menu():
                offset = trace.stat().st_size
                send('key', 'ctrl+a')
                if args.menu_trigger == 'pointer':
                    send('mousemove', *editor_point, 'click', 3)
                    wait(lambda: any(event['type'] == 'pointerdown' and event['target'] == 'entry'
                                     for event in chromium_input_events(text_since(offset).splitlines())),
                         'the mouse opens the native menu inside the test input')
                else:
                    send('key', 'shift+F10')
                def popup():
                    matches = paste['POPUP'].findall(text_since(offset))
                    return matches[-1] if matches else None
                handle, x, y, width, height = wait(popup, 'native Paste popup is configured')
                assert int(width) > 120 and int(height) > 125
                return offset, handle, int(x), int(y)

            def click_paste(item):
                _, _, x, y = item
                send('mousemove', x+38, y+90, 'click', 1)

            seed()
            positive = menu()
            capture(display, auth, base/'paste-menu.png', window)
            click_paste(positive)
            wait(lambda: (event := last_input()) and event['value'] == COPIED
                 and event['inputType'] == 'insertFromPaste', 'the actual menu row inserts the nonempty clipboard')
            proof['live_offer_control'] = dict(text_length=len(COPIED),
                                              receive_count=len(paste['REQUEST'].findall(text_since(positive[0]))))
            assert proof['live_offer_control']['receive_count'] > 0

            seed()
            revoked = menu()
            offer = offered()
            source.command('retire-source')
            source.command('sync')
            wait(lambda: 'nil' in paste['OFFER'].findall(text_since(revoked[0])) and f'{offer}.destroy()' in text_since(revoked[0]),
                 'the reference compositor withdraws the advertised source before the menu choice')
            time.sleep(.25)
            selection_updates = paste['OFFER'].findall(text_since(revoked[0]))
            dismissed = f'{revoked[1]}.destroy()' in text_since(revoked[0])
            before_click = trace.stat().st_size
            if not dismissed:
                click_paste(revoked)
                time.sleep(.35)
                if f'{revoked[1]}.destroy()' not in text_since(before_click):
                    # Paste may be disabled while the menu is still open.
                    send('key', 'Escape')
                    wait(lambda: f'{revoked[1]}.destroy()' in text_since(before_click), 'the test menu is dismissed')
            command_trace = text_since(before_click)
            edits = [{key: event.get(key) for key in ('type', 'inputType', 'value')}
                     for event in chromium_input_events(command_trace.splitlines())
                     if event['type'] == 'paste' or event['inputType'] == 'insertFromPaste']
            current = last_input()['value']
            proof['withdrawn_offer'] = dict(editor_text_length=len(current), preserved=current == ORIGINAL,
                                            replacement_offer=selection_updates[-1] != 'nil',
                                            selection_updates=selection_updates,
                                            menu_auto_closed=dismissed, clipboard_requests=len(paste['REQUEST'].findall(command_trace)),
                                            paste_events=edits)
            if current == ORIGINAL:
                send('key', 'v')
                wait(lambda: (event := last_input()) and event['value'] == 'v', 'the original text is still selected')
            withdrawal = proof['withdrawn_offer']
            if withdrawal['replacement_offer']:
                assert current == COPIED and withdrawal['clipboard_requests'] > 0, withdrawal
                withdrawal['outcome'] = 'cached_text_pasted'
                proof['passed'] = None
            else:
                withdrawal['outcome'] = 'selection_preserved' if current == ORIGINAL else 'selection_changed'
                proof['passed'] = current == ORIGINAL
            if args.require_paste_events:
                withdrawal['default_edit_skipped'] = (
                    selection_updates == ['nil'] and withdrawal['clipboard_requests'] == 0
                    and [(event['type'], event['inputType']) for event in edits] ==
                    [('paste', None), ('beforeinput', 'insertFromPaste')])
                proof['passed'] = bool(proof['passed'] and withdrawal['default_edit_skipped'])
    except Exception as error:
        proof['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(proof, indent=2)+'\n')
        print(json.dumps(proof))
    return 1 if proof['passed'] is False else 0


if __name__ == '__main__':
    raise SystemExit(main())
