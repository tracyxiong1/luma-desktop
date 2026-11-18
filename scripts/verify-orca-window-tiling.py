#!/usr/bin/env python3
"""Verify actual Orca speech and keyboard window tiling in a private session."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import traceback

from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_orca import OrcaSpeech

ROOT = Path(__file__).resolve().parents[1]
RESTRICTION = 'Tiling is unavailable. Window is too large for this tile.'


def rect(window):
    return [window[key] for key in ('x', 'y', 'width', 'height')]


def exercise(session, run, bundle, result, processes):
    def send(*keys):
        with (run / 'input.jsonl').open('a') as log:
            log.write(json.dumps(dict(time_ns=time.monotonic_ns(), input=keys)) + '\n')
        subprocess.run(['xdotool', *map(str, keys)], check=True, timeout=6,
                       env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))

    def read_shell():
        path = run / 'shell-state.json'
        return json.loads(path.read_text()) if path.exists() else {}

    def view():
        return read_shell().get('top_panel', {})

    def menu():
        return view().get('menu', {})

    with ControlClient(session['runtime']) as control:
        def state():
            return control.state()['state']

        def notes():
            return next((w for w in state()['windows'] if w['pid'] == session['demo_pid']
                         and w['mapped'] and w['buffer']), None)

        def settled(tile, rectangle):
            window = notes()
            return (window['id'] == original['id'] and window['tile'] == tile
                    and not window['layout_pending'] and rect(window) == rectangle)

        def open_bar():
            send('key', 'Super_L+F2')
            wait(lambda: view().get('native_focused') and view().get('desktop_focused'), 'actual bar entry')
            send('key', 'Right')
            wait(lambda: view().get('window_focused'), 'Window header focus')
            send('key', 'space')
            opened = wait(lambda: menu() if menu().get('native_focused') and menu().get('page') == 'window'
                          and menu().get('focused_action') == 'Activate Window' else None, 'Window popup')
            assert opened['window'] == str(original['id']), opened
            return opened['opening']

        def return_to_notes():
            if not notes()['active']:
                send('key', 'Escape')
                wait(lambda: notes()['active'], 'focus returns to original Notes')

        def record(name, **info):
            result['checks'].append(dict(name=name, passed=True, **info))
            print(name, flush=True)

        send('windowfocus', '--sync', session['host_window'])
        original = wait(notes, 'original Notes maps')
        floating = rect(original)
        send('mousemove', original['x'] + 25, original['y'] + 65, 'click', 1)
        wait(lambda: notes()['active'], 'original Notes focused')
        send('type', 'orca-tiling')
        edited = run / 'input.txt'
        wait(lambda: edited.exists() and edited.read_text() == 'orca-tiling', 'original Notes editing')
        wait(lambda: read_shell().get('application_service_ready'), 'Shell catalog ready')
        orca = OrcaSpeech(bundle, session, run)
        processes.append(orca)
        record('Orca starts actual eSpeak NG speech', speech=orca.start())

        x, y, width, height = rect(state()['outputs'][0]['work_area'])
        left, top = width // 2, height // 2
        corners = [('top_left', 'Tile Top Left', [x, y, left, top], 'bar'),
                   ('top_right', 'Tile Top Right', [x + left, y, width - left, top], 'dock'),
                   ('bottom_left', 'Tile Bottom Left', [x, y + top, left, height - top], 'dock'),
                   ('bottom_right', 'Tile Bottom Right', [x + left, y + top, width - left, height - top], 'bar'),
                   (None, 'Restore from Tile', floating, 'dock')]
        for slot, label, geometry, root in corners:
            operation = 'tile_' + slot if slot else 'untile'
            checkpoint = orca.checkpoint()
            phrase = label + ' push button'
            speech = None
            if root == 'bar':
                opening = open_bar()
                for _ in range(16):
                    current = menu()['focused_action']
                    if current == label:
                        break
                    send('key', 'Tab')
                    wait(lambda: menu()['opening'] == opening and menu()['focused_action'] != current,
                         'actual Window focus advances before the next Tab')
                else:
                    raise AssertionError(f'{label} is not keyboard reachable')
                speech = orca.hear(checkpoint, phrase)
                send('key', 'space')
                wait(lambda: not menu()['visible'], 'Window popup closes after submission')
                reply = read_shell()['window_actions']['last']
            else:
                def on_focus(_):
                    nonlocal speech
                    speech = orca.hear(checkpoint, phrase)

                action = activate_window_menu(control, run, original['id'], send, operation=operation,
                                              inspect_action=on_focus)
                opening, reply = action['opening'], action['window_action']
            wait(lambda: settled(slot, geometry), 'original window commits exact ' + label)
            popup, _, opened = opening.partition(':')
            opened = opened.rsplit(':', 1)[-1]
            assert reply['actor'] == 'input' and reply['operation'] == operation and reply['status'] == 'accepted', reply
            assert reply['popup'] == popup and reply['opening'] == opened and reply['window'] == str(original['id']), reply
            assert reply['consumed'] and not reply['replayed'], reply
            assert edited.read_text() == 'orca-tiling'
            return_to_notes()
            record(f'{root} speaks {label} before keyboard submission', speech=speech, geometry=geometry, reply=reply)

        send('windowsize', '--sync', session['host_window'], 640, 480)
        output = wait(lambda: next((output for output in state()['outputs']
                      if [output['width'], output['height'], output['scale']] == [640, 480, 1.0]), None),
                      'private nested compositor commits 640 by 480')
        narrowed = wait(lambda: notes() if notes() and not notes()['layout_pending']
                        and all(reason == 'minimum_size' for reason in notes()['tile_refusals'].values()) else None,
                        'six actual minimum-size refusals for narrow Notes')
        result['narrow'] = dict(output=output, refusals=narrowed['tile_refusals'], menus=[])

        def dock_view():
            return read_shell().get('switcher_ui', {})

        def dock_menu():
            application = notes()['application']
            return next((w for w in dock_view().get('window_menus', []) if w['application'] == application
                         and w['visible'] and w['native_focused']), None)

        for root in ('bar', 'dock'):
            checkpoint = orca.checkpoint()
            before = read_shell()['window_actions']['last']
            if root == 'bar':
                open_bar()
            else:
                send('key', 'Super_L+F6')
                wait(lambda: dock_view().get('root_focused') and dock_view().get('dock_focus') == 'launcher',
                     'actual Dock entry')
                def note_dock_key():
                    application = notes()['application']
                    return next((button['key'] for button in dock_view().get('dock_buttons', [])
                                 if button['application'] == application), None)

                target = wait(note_dock_key, 'Notes in Dock')
                for _ in range(32):
                    current = dock_view()['dock_focus']
                    if current == target:
                        break
                    send('key', 'Right')
                    wait(lambda: dock_view()['dock_focus'] != current, 'actual Dock focus advances')
                else:
                    raise AssertionError('Notes Dock entry is not keyboard reachable')
                send('key', 'Down')
                actual = wait(dock_menu, 'original Notes Dock popup')
                assert any(row['focused'] and row['window'] == str(original['id']) for row in actual['items']), actual
            try:
                spoken = orca.hear(checkpoint, RESTRICTION, timeout=4)
                result['narrow']['menus'].append(dict(root=root, speech=spoken))
            except AssertionError as error:
                result['narrow']['menus'].append(dict(root=root, error=str(error)))
            send('key', 'Escape')
            wait(lambda: not menu()['visible'] if root == 'bar' else dock_menu() is None, 'original popup closes')
            return_to_notes()
            assert read_shell()['window_actions']['last'] == before and settled(None, rect(narrowed))
            assert edited.read_text() == 'orca-tiling'
        assert all('speech' in item for item in result['narrow']['menus']), result['narrow']['menus']
        record('both keyboard menus speak the actual size restriction without submitting an action', **result['narrow'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--orca-runtime', type=Path, required=True)
    args = parser.parse_args()
    run = ROOT / '.local/verification' / f'orca-window-tiling-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True)
    print(run, flush=True)
    sources = [Path(__file__), ROOT / 'scripts/validation_orca.py', ROOT / 'scripts/validation_dock.py',
               *sorted((ROOT / 'shell').glob('*.py')), *sorted((ROOT / 'shell').glob('*.qml'))]
    hashes = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources}
    result = dict(checks=[], source_sha256=hashes, passed=False)
    environment = dict(os.environ, QT_LINUX_ACCESSIBILITY_ALWAYS_ON='1', GSETTINGS_BACKEND='memory')
    for name in ('DBUS_SESSION_BUS_ADDRESS', 'AT_SPI_BUS_ADDRESS', 'DBUS_STARTER_ADDRESS',
                 'DBUS_STARTER_BUS_TYPE', 'SESSION_MANAGER', 'NO_AT_BRIDGE'):
        environment.pop(name, None)
    session = None
    processes = []
    desktop = run / 'desktop'
    with (run / 'launcher.log').open('wb') as log:
        supervisor = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', '--output-dir', str(desktop)],
                                      env=environment, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        manifest = desktop / 'session.json'
        wait(lambda: manifest.exists() or supervisor.poll() is not None, 'private desktop starts', 35)
        if supervisor.poll() is not None:
            raise RuntimeError('Private desktop exited, see launcher.log')
        session = json.loads(manifest.read_text())
        result.update(compositor_build=session['compositor_build'], qt_build=session['qt_build'])
        exercise(session, desktop, args.orca_runtime, result, processes)
        result['passed'] = True
    except BaseException as error:
        result.update(error=str(error), traceback=traceback.format_exc())
    finally:
        orca_clean = all(orca.close() for orca in reversed(processes))
        if supervisor.poll() is None:
            if session:
                os.kill(session['session_pid'], signal.SIGTERM)
            else:
                os.killpg(supervisor.pid, signal.SIGTERM)
        try:
            supervisor.wait(timeout=18)
        except subprocess.TimeoutExpired:
            os.killpg(supervisor.pid, signal.SIGKILL)
            supervisor.wait(timeout=5)
        cleanup = False
        if session:
            display = session['display'].lstrip(':')
            pids = [pid for key, pid in session.items() if key.endswith('_pid') and type(pid) is int]
            cleanup = (supervisor.returncode == 0 and orca_clean and not Path(session['runtime']).exists()
                       and not Path(f'/tmp/.X11-unix/X{display}').exists()
                       and not Path(f'/tmp/.X{display}-lock').exists()
                       and all(not Path(f'/proc/{pid}').exists() for pid in pids))
        unchanged = all(hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == digest
                        for name, digest in hashes.items())
        result.update(cleanup=cleanup, sources_unchanged=unchanged, orca_cleanup=orca_clean,
                      passed=result['passed'] and cleanup and unchanged)
        (run / 'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
