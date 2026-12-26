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
import signal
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


def pending_read_result(trace, offer, popup, current, selected, require_events):
    """Only classify the edit after a native command actually read the selected offer."""
    request = f'{offer}.receive("{paste["MIME"]}",'
    assert request in trace, 'the menu did not read the held plain-text offer'
    assert f'{popup}.destroy()' in trace, 'the menu never closed'
    events = [dict(type=event['type'], inputType=event.get('inputType'),
                   entryFocused=event.get('entryFocused'), documentFocused=event.get('documentFocused'))
              for event in chromium_input_events(trace.splitlines())
              if event.get('target') == 'entry' and
              (event['type'] == 'paste' or event.get('inputType') == 'insertFromPaste')]
    actions = [(event['type'], event['inputType']) for event in events]
    skipped = ('input', 'insertFromPaste') not in actions
    expected = (actions == [('paste', None), ('beforeinput', 'insertFromPaste')]
                if require_events else ('paste', None) in actions)
    preserved = current == ORIGINAL and selected
    return dict(outcome='selection_preserved' if preserved else 'selection_changed',
                editor_text_length=len(current), selection_preserved=preserved,
                browser_requests=trace.count(request), paste_events=events,
                menu_closed_before_request=trace.index(f'{popup}.destroy()') < trace.index(request),
                selection_updates=paste['OFFER'].findall(trace), default_edit_skipped=skipped,
                passed=preserved and skipped and expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runtime', type=Path, help='extracted Debian compositor and library packages')
    parser.add_argument('--compositor', choices=('weston', 'sway'), default='sway')
    parser.add_argument('--menu-trigger', choices=('keyboard', 'pointer'), default='pointer')
    parser.add_argument('--editor', choices=('input', 'rich'), default='input')
    parser.add_argument('--require-paste-events', action='store_true',
                        help='require Paste and beforeinput without an edit after a real clipboard withdrawal')
    parser.add_argument('--pending-reads', action='store_true',
                        help='also check empty EOF, focus loss and source exit after Paste starts reading on Sway')
    parser.add_argument('browser', type=Path)
    parser.add_argument('output', type=Path, help='new directory for the result and private traces')
    args = parser.parse_args()
    if args.pending_reads and args.compositor != 'sway':
        parser.error('--pending-reads requires the isolated Sway workspace bindings')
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
            proof['browser'] = subprocess.check_output([browser, '--version'], env=env, text=True, timeout=10).strip()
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
                if args.pending_reads:
                    with config.open('a') as bindings:
                        bindings.write('bindsym F6 workspace number 1\nbindsym F7 workspace number 2\n')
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
            source = stack.enter_context(SelectionFixture(client, session, base, debug=args.pending_reads))
            focused = source.wait(lambda state: state.get('keyboard_focus') and state, 'source has Wayland focus')
            send('key', 'F8')
            source.wait(lambda state: state['input_serial'] != focused['input_serial'], 'source has real key serial')
            source.command('offer', 'text/plain;charset=utf-8', copied, 'text/plain', copied)
            source.command('sync')
            if args.pending_reads:
                # Keep each full-screen window on its own workspace. Only Sway's
                # real keyboard bindings change focus, including during a read.
                send('key', 'F7')
                source.wait(lambda s: not s['keyboard_focus'], 'switch to the browser workspace')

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

            if args.pending_reads:
                proof['withdrawn_offer_passed'] = proof['passed']
                proof['passed'] = False
                cases = proof['pending_reads'] = {}
                empty = base/'empty.txt'
                empty.touch()

                def pending_case(name):
                    case = cases[name] = dict(outcome='incomplete', passed=False)
                    send('key', 'F6')
                    old = source.wait(lambda s: s if s['keyboard_focus'] else None, 'focus the source')
                    send('key', 'F8')
                    serial = source.wait(lambda s: s['input_serial'] if s['keyboard_focus']
                                         and s['input_serial'] != old['input_serial'] else None,
                                         'a new key press authorizes the source')
                    contents = copied if name == 'source_exit' else empty
                    source.command('hold-send', paste['MIME'])
                    generation = source.command('offer', paste['MIME'], contents,
                                                'application/x-luma-sensitive', contents)['source']['generation']
                    assert source.command('sync')['source']['offered']
                    case.update(input_serial=serial, generation=generation)

                    def transfers(state):
                        return [job for job in state['send']['transfers'] if job['source_generation'] == generation]

                    offset = trace.stat().st_size
                    send('key', 'F7')
                    selected_offer = wait(lambda: (value := offered(offset)) and value != 'nil' and value,
                                          'the browser receives the held source')
                    source.wait(lambda s: not s['keyboard_focus'], 'the browser workspace is active')
                    seed()
                    item = menu()
                    assert not transfers(source.state()) and not paste['REQUEST'].search(text_since(offset)), \
                        'the source was read before the menu choice'
                    start = trace.stat().st_size
                    click_paste(item)
                    source.wait(lambda s: any(job['active'] for job in transfers(s)), 'the source holds a real read')
                    assert f'{selected_offer}.receive(' in text_since(start)
                    held = time.monotonic()
                    if name == 'focus_changed_before_eof':
                        focus_offset = trace.stat().st_size
                        send('key', 'F6')
                        source.wait(lambda s: s['keyboard_focus'], 'the source regains keyboard focus')
                        wait(lambda: paste['KEYBOARD_LEAVE'].search(text_since(focus_offset)), 'browser loses focus')
                    time.sleep(.30)
                    state = source.state()
                    pending = transfers(state)
                    assert state['source']['offered'] and state['source']['generation'] == generation
                    assert state['keyboard_focus'] == (name == 'focus_changed_before_eof')
                    assert pending and all(job['active'] and job['bytes'] == 0
                                           and job['mime'] == paste['MIME'] for job in pending)
                    case.update(pending_sends=pending, source_focused_before_eof=state['keyboard_focus'],
                                hold_ms=round((time.monotonic() - held) * 1000))
                    if name == 'source_exit':
                        source.process.terminate()
                        case['returncode'] = source.process.wait(timeout=3)
                        assert case['returncode'] == -signal.SIGTERM
                        wait(lambda: offered(start) == 'nil' and f'{selected_offer}.destroy()' in text_since(start),
                             'the departed source is withdrawn')
                    else:
                        source.command('resume-send')
                        finished = source.wait(lambda s: s if all(not row['active'] for row in transfers(s))
                                               else None, 'the held source closes its pipes')
                        assert finished['source']['offered'] and finished['source']['generation'] == generation
                        case['finished_sends'] = transfers(finished)
                        assert case['finished_sends'] and all(row['done'] and row['bytes'] == row['size'] == 0
                                                              for row in case['finished_sends'])
                        if name == 'focus_changed_before_eof':
                            time.sleep(.35)
                            assert source.state()['keyboard_focus']
                            case['events_before_refocus'] = [ev['type'] for ev in chromium_input_events(
                                text_since(start).splitlines()) if ev['type'] == 'paste'
                                or ev.get('inputType') == 'insertFromPaste']
                            offset = trace.stat().st_size
                            send('key', 'F7')
                            wait(lambda: re.search(r'wl_keyboard[@#]\d+\.enter\(', text_since(offset)),
                                 'browser regains keyboard focus')
                    time.sleep(.35)
                    observed = text_since(start)
                    current = last_input()['value']
                    selected = False
                    if current == ORIGINAL:
                        offset = trace.stat().st_size
                        send('key', 'v')
                        wait(lambda: any(ev['type'] == 'input' and ev['target'] == 'entry'
                                         and ev.get('inputType') == 'insertText'
                                         for ev in chromium_input_events(text_since(offset).splitlines())),
                             'the editor receives the key that checks the selection')
                        selected = last_input()['value'] == 'v'
                    case.update(pending_read_result(observed, selected_offer, item[1], current, selected,
                                                    args.require_paste_events))

                for name in ('live_empty', 'focus_changed_before_eof', 'source_exit'):
                    pending_case(name)
                proof['pending_read_failures'] = [name for name, case in cases.items() if not case['passed']]
                proof['passed'] = proof['withdrawn_offer_passed'] and not proof['pending_read_failures']
    except Exception as error:
        proof['passed'] = False
        proof['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(proof, indent=2)+'\n')
        print(json.dumps(proof))
    return 1 if proof['passed'] is False else 0


if __name__ == '__main__':
    raise SystemExit(main())
