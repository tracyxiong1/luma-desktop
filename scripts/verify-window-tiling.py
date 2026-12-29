#!/usr/bin/env python3
"""Verify the actual title drag, compositor preview and Shell tile actions."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
import traceback

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import record_bundle_seal, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE','NAME'))
    args = parser.parse_args()
    run = ROOT / '.local/verification' / f'window-tiling-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    result = {'mode': 'RFB' if args.remote_input else 'native XTEST', 'checks': [], 'actions': []}
    sources = [
        Path(__file__), *sorted((ROOT / 'shell').glob('*.py')), *sorted((ROOT / 'shell').glob('*.qml')),
        *sorted((ROOT / 'ui/Luma').glob('*.qml')),
        *sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs')),
        *(ROOT / 'scripts' / f for f in ('run-session.py', 'run-session.sh', 'validation.py',
          'validation_dock.py', 'validation_remote.py', 'verify-remote-input-integration.py',
          'control_client.py', 'capture.py')),
    ]

    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    result['sources'] = {str(path.relative_to(ROOT)): digest(path) for path in sources}
    session = remote = process = manifest = None
    try:
        product = ROOT
        launcher = [str(ROOT/'scripts/run-session.sh'),'--profile',args.profile]
        if args.installed_bundle:
            store, name = args.installed_bundle
            releases = Releases(Path(store))
            product, manifest = releases.validate(name)
            result['bundle'] = {key: manifest[key] for key in ('name', 'commit', 'profile', 'payload')}
            launcher = ['/usr/bin/python3',str(ROOT/'scripts/releasectl.py'),'--store',str(releases.store),
                        'launch','--bundle',name,'--']
        flags = ['--with-remote'] if args.remote_input else ['--max-output-size', '3200x2400']
        process = subprocess.Popen([*launcher, '--with-demo',
                                    *flags, '--output-dir', str(run)], start_new_session=True,
                                   cwd=product,env=dict(os.environ, WAYLAND_DEBUG='client'))

        def ready():
            if process.poll() is not None:
                raise RuntimeError(f'Supervisor exited with {process.returncode}')
            manifest = run / 'session.json'
            shell_state = run / 'shell-state.json'
            if manifest.is_file() and shell_state.is_file():
                state = json.loads(manifest.read_text())
                if state.get('shell_status') == 'running' and state.get('shell_ready_ns'):
                    return state
            return None

        session = wait(ready, 'independent session and interactive Shell', 40)
        result['compositor_build'], result['qt_build'] = session['compositor_build'], session['qt_build']
        core = Path(f'/proc/{session["compositor_pid"]}/exe').resolve(strict=True)
        assert core.is_relative_to(product)
        result['running_core_sha256'] = digest(core)
        assert result['running_core_sha256'] == session['compositor_build']['sha256']

        def host_input(*values):
            subprocess.run(['xdotool', *map(str, values)], check=True, timeout=5,
                           env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))

        def send(*values):
            with (run / 'input.jsonl').open('a') as log:
                log.write(json.dumps(dict(time_ns=time.monotonic_ns(), input=values)) + '\n')
            if remote:
                remote.input(*values)
            else:
                host_input(*values)

        def record(name, **details):
            result['checks'].append(dict(name=name, passed=True, **details))
            print(name, flush=True)

        with ControlClient(session['runtime']) as control:
            if args.remote_input:
                remote = RemoteInput(session, run, control)
                result['remote_handshake'], result['remote_active'] = remote.handshake, remote.active

            def state():
                return control.state()['state']

            def output():
                return state()['outputs'][0]

            def note():
                return next((window for window in state()['windows']
                             if window['pid'] == session['demo_pid'] and window['visible']), None)

            def rect(info):
                return [info[k] for k in ('x', 'y', 'width', 'height')]

            def layout(tile, expected=None, fullscreen=False):
                def committed():
                    window = note()
                    return (window and not window['layout_pending'] and window['tile'] == tile
                            and window['fullscreen'] == fullscreen and not window['maximized']
                            and (expected is None or rect(window) == expected) and window)
                return wait(committed, f'committed geometry {tile} {expected} {fullscreen}')

            def preview():
                return state()['tile_preview']

            def move(x, y):
                scale = output()['scale']
                send('mousemove', round(x * scale), round(y * scale))

            if not remote:
                send('windowfocus', '--sync', session['host_window'])
            original = layout(None)
            floating = rect(original)

            def title():
                path = run / 'qt-ime.json'
                drag = wait(lambda: json.loads(path.read_text()).get('chrome', {}).get('chrome', {}).get('drag')
                            if path.exists() else None, 'actual Notes title drag region')
                window = note()
                x = window['x'] + drag['x'] + drag['width'] // 2
                y = window['y'] + drag['y'] + drag['height'] // 2
                # Deliver a move on both sides of the starting point so a
                # stationary Winit pointer cannot satisfy the hit test.
                move(x - 20, y)
                move(x, y)
                wait(lambda: control.request('metrics')['pointer_window'] == window['id'],
                     'pointer reaches the actual Notes title')
                return x, y, window

            def begin_drag():
                x, y, window = title()
                send('mousedown', 1)
                for step in (12, 23, 35):
                    send('sleep', .04)
                    move(x + step, y + 5)
                wait(lambda: note()['x'] != window['x'], 'actual system move from title')

            def begin_tiled_drag():
                log = run / 'demo.log'

                def requests():
                    return [line for line in log.read_text().splitlines()
                            if 'xdg_toplevel' in line and '.move(' in line]

                count = len(requests())
                tx, ty, window = title()
                send('mousedown', 1)
                # Qt requests the grab on press. Detachment must still wait
                # for actual motion, including with a paused application.
                new = wait(lambda: (lines if len(lines := requests()) > count else None),
                           'original Notes sends xdg_toplevel.move')
                assert note()['tile'] == window['tile'] and not note()['layout_pending']
                return tx, ty, window, new[-1]

            def paused_note(operation):
                pid = session['demo_pid']
                pidfd = os.pidfd_open(pid)
                try:
                    signal.pidfd_send_signal(pidfd, signal.SIGSTOP)
                    wait(lambda: '\nState:\tT' in Path(f'/proc/{pid}/status').read_text(),
                         'original Notes really stopped')
                    return operation()
                finally:
                    signal.pidfd_send_signal(pidfd, signal.SIGCONT)
                    os.close(pidfd)

            def offer(name, point, expected, refusal=None):
                move(*point)
                offered = wait(lambda: (p if (p := preview()) and p['tile'] == name else None), 'live tile preview')
                assert offered['window'] == original['id'] and rect(offered) == expected, offered
                assert offered['refusal'] == refusal, offered
                return offered

            def pixel(name, tile, refused=False):
                x, y, width, height = rect(tile)
                scale = output()['scale']
                point = (round((x + width / 2) * scale), round((y + height / 2) * scale))

                def sample():
                    image = capture(session['display'], session['xauthority'], run / f'{name}.png',
                                    session['host_window'])
                    rgb = image.convert('RGB').getpixel(point)
                    return rgb if ((rgb[0] - rgb[2]) if refused else (rgb[2] - rgb[0])) > 40 else None
                return wait(sample, f'visible {"refused" if refused else "available"} overlay')

            def action(operation, pointer=False):
                reply = activate_window_menu(control, run, original['id'], send, operation=operation, pointer=pointer)
                assert reply['window_action']['action_state'] == 'submitted', reply
                result['actions'].append(reply)

            def panel_action(label, operation):
                def ui():
                    return json.loads((run / 'shell-state.json').read_text())

                def menu():
                    return ui()['top_panel']['menu']

                send('keydown', 'Super_L', 'key', 'F2', 'keyup', 'Super_L')
                wait(lambda: ui()['top_panel']['desktop_focused'], 'real top panel keyboard entry')
                send('key', 'Right')
                wait(lambda: ui()['top_panel']['window_focused'], 'Window menu header keyboard focus')
                send('key', 'space')
                opened = wait(lambda: (m if (m := menu())['visible'] and m['native_focused'] and
                                        m['page'] == 'window' and m['focused_action'] == 'Activate Window' else None),
                              'actual top Window menu opened')
                assert opened['window'] == str(original['id'])
                for _ in range(len(opened['actions'])):
                    current = menu()
                    assert current['opening'] == opened['opening'], current
                    if current['focused_action'] == label:
                        wait(lambda: any(a['name'] == label and a['visible'] and a['enabled'] for a in menu()['actions']),
                             'focused tile action is visible')
                        send('key', 'space')
                        break
                    send('key', 'Tab')
                    wait(lambda: menu()['focused_action'] != current['focused_action'], 'actual Window menu Tab advances')
                else:
                    raise AssertionError(f'Window menu did not reach {label}')

                def consumed():
                    reply = ui()['window_actions'].get('last') or {}
                    return (reply if not menu()['visible'] and reply.get('opening') == opened['opening'].split(':')[-1]
                            and reply.get('operation') == operation and reply.get('consumed') else None)
                reply = wait(consumed, 'original top Window menu tile action consumed')
                assert (reply['window'] == str(original['id']) and reply['popup'] == opened['opening'].split(':')[0]
                        and reply['status'] == 'accepted' and reply['action_state'] == 'submitted'), reply
                result['actions'].append(reply)
                if not note()['active']:
                    wait(lambda: ui()['top_panel']['native_focused'], 'top panel reacquires keyboard after popup')
                    send('key', 'Escape')
                wait(lambda: note()['active'], 'top panel exits to the same Notes window')

            def clear():
                wait(lambda: preview() is None and not control.request('metrics')['pointer_grabbed'],
                     'preview and move grab clear')

            def wait_exporter_resize(applied):
                if remote:
                    # The exporter detects subwindow changes on its own
                    # X11 polling cycle, after Core's output publication.
                    log = run / 'remote-exporter-1.log'
                    physical = f'{applied["physical_width"]}, {applied["physical_height"]},'
                    found = wait(lambda: next((line for line in reversed(log.read_text().splitlines())
                                              if re.search(r'rfbNewFramebuffer\([^,]+, [^,]+, ' + physical, line)),
                                             None), 'actual RFB framebuffer resize')
                    result['exporter_resize'] = found

            def configure(width, height, scale):
                reply = (remote.configure_output(width, height, scale) if remote
                         else control.request('configure_output', width=width, height=height, scale=scale))
                applied = wait(lambda: (o if (o := output())['configuration_id'] == reply['configuration_id']
                                     and (o['width'], o['height'], o['scale']) == (width, height, scale) else None),
                            'actual isolated output reconfigure')
                wait_exporter_resize(applied)
                return applied

            desktop = output()
            x, y, w, h = rect(desktop['work_area'])
            mid_x, mid_y = w // 2, h // 2
            right, bottom = desktop['width'] - 3, desktop['height'] - 3
            destinations = [
                ('left', (3, 300), [x, y, mid_x, h]),
                ('right', (right, 300), [x + mid_x, y, w - mid_x, h]),
                ('top_left', (3, 3), [x, y, mid_x, mid_y]),
                ('top_right', (right, 3), [x + mid_x, y, w - mid_x, mid_y]),
                ('bottom_left', (3, bottom), [x, y + mid_y, mid_x, h - mid_y]),
                ('bottom_right', (right, bottom), [x + mid_x, y + mid_y, w - mid_x, h - mid_y]),
            ]
            for name, point, expected in destinations:
                begin_drag()
                offered = offer(name, point, expected)
                sample = pixel(name, offered)
                assert note()['tile'] is None and not note()['layout_pending']
                if name == 'left':
                    with os.fdopen(os.pidfd_open(session['demo_pid']), 'rb') as pidfd:
                        signal.pidfd_send_signal(pidfd.fileno(), signal.SIGSTOP)
                        try:
                            wait(lambda: '\nState:\tT' in Path(f'/proc/{session["demo_pid"]}/status').read_text(),
                                 'original Notes really stopped')
                            send('mouseup', 1)
                            pending = wait(lambda: (window if (window := note())['layout_pending'] else None),
                                           'tile configure awaits original client')
                            assert pending['tile'] is None and rect(pending) != expected, pending
                            record('original stopped client has no applied tile before its buffer commit',
                                   observation=pending)
                        finally:
                            signal.pidfd_send_signal(pidfd.fileno(), signal.SIGCONT)
                else:
                    send('mouseup', 1)
                tiled = layout(name, expected)
                clear()
                assert tiled['id'] == original['id'] and tiled['pid'] == original['pid']
                assert tiled['buffer']['width'] == expected[2] and tiled['buffer']['height'] == expected[3]
                record(f'{name} preview is visible and release places the same client at the exact rectangle',
                       preview=offered, pixel=sample, committed=rect(tiled))
                action('untile', pointer=name == 'right')
                layout(None, floating)
            record('keyboard and pointer menu restoration preserve the original rectangle after all six tiles',
                   floating=floating)

            begin_drag()
            offer(*destinations[0])
            send('key', 'Escape')
            layout(None, floating)
            wait(lambda: preview() is None, 'Escape discards active preview')
            send('mouseup', 1)
            clear()
            begin_drag()
            offer(*destinations[1])
            move(desktop['width'] // 2, 180)
            wait(lambda: preview() is None, 'leaving the edge clears the preview')
            send('mouseup', 1)
            clear()
            moved = layout(None)
            assert rect(moved) != floating and rect(moved)[2:] == floating[2:]
            record('Escape restores the drag origin, leaving the zone continues an ordinary move')

            panel_action('Tile Left', 'tile_left')
            layout('left', destinations[0][2])
            panel_action('Restore from Tile', 'untile')
            layout(None, rect(moved))
            record('the top Window menu selects and restores the tile through real keyboard input')

            action('tile_right', pointer=True)
            layout('right', destinations[1][2])
            action('fullscreen')
            layout(None, [0, 0, desktop['width'], desktop['height']], fullscreen=True)
            action('unfullscreen')
            layout('right', destinations[1][2])
            record('pointer menu selects a half tile and fullscreen restores the prior tile on exit')

            tx, ty, tiled = title()
            send('click', 1)
            clear()
            assert layout('right', rect(tiled))['buffer'] == tiled['buffer']
            record('a title click leaves the tiled window at its current rectangle')

            tx, ty, tiled, move_request = begin_tiled_drag()
            destination = (720, 235)

            def detach_and_release():
                move(800, 260)
                pending = wait(lambda: (window if (window := note())['layout_pending'] else None),
                               'tile detach pending while original Notes is stopped')
                assert pending['tile'] == 'right' and rect(pending) == rect(tiled), pending
                move(*destination)
                send('mouseup', 1)
                clear()
                move(820, 290)
                released = note()
                assert released['layout_pending'] and rect(released) == rect(tiled), released
                return pending

            pending = paused_note(detach_and_release)
            detached = layout(None)
            detached_rect = rect(detached)
            expected_x = destination[0] - (tx - tiled['x']) / tiled['width'] * (floating[2] - 1)
            expected_y = destination[1] - (ty - tiled['y'])
            assert abs(detached['x'] - expected_x) <= 1 and abs(detached['y'] - expected_y) <= 1, detached
            assert detached_rect[2:] == floating[2:] and detached['id'] == original['id']
            assert [detached['buffer']['width'], detached['buffer']['height']] == floating[2:]
            capture(session['display'], session['xauthority'], run / 'detached.png', session['host_window'])
            record('detached window uses the latest held point after the original client commits',
                   pending=rect(pending), restored=detached_rect, released_at=destination, xdg_move=move_request)

            action('tile_right')
            layout('right', destinations[1][2])
            begin_tiled_drag()
            move(730, 260)
            layout(None)
            assert preview() is None
            send('key', 'Escape')
            layout('right', destinations[1][2])
            send('mouseup', 1)
            clear()
            record('Escape restores the original tile after the floating buffer already committed')

            begin_tiled_drag()

            def retile_before_restore_commit():
                move(730, 260)
                wait(lambda: note()['layout_pending'], 'pending detachment before choosing a different tile')
                offered = offer(*destinations[0])
                send('mouseup', 1)
                clear()
                assert note()['layout_pending'] and note()['tile'] == 'right', note()
                return offered

            offered = paused_note(retile_before_restore_commit)
            layout('left', destinations[0][2])
            action('untile')
            layout(None, detached_rect)
            record('release onto a second tile supersedes a paused detach and retains the saved floating rectangle',
                   preview=offered, restored=detached_rect)
            action('tile_right')
            layout('right', destinations[1][2])

            narrow = rect(configure(800, 480, 1)['work_area'])
            nx, ny, nw, nh = narrow
            tiled = layout('right', [nx + nw//2, ny, nw - nw//2, nh])
            tx, ty, _, _ = begin_tiled_drag()
            size = [min(floating[2], nw), min(floating[3], nh)]
            anchor = round((tx - tiled['x']) / tiled['width'] * (size[0] - 1))
            destination = (nx + (nw - size[0])//2 + anchor, ty)

            def release_fitted_detach():
                move(*destination)
                wait(lambda: note()['layout_pending'], 'fitted detach waits for the paused client')
                send('mouseup', 1)
                clear()

            paused_note(release_fitted_detach)
            fitted = layout(None)
            result['narrow_detach'] = rect(fitted)
            assert rect(fitted) == [destination[0] - anchor, ny, *size], fitted
            assert [fitted['buffer']['width'], fitted['buffer']['height']] == size
            assert fitted['id'] == original['id'] and fitted['pid'] == original['pid']
            configure(desktop['width'], desktop['height'], desktop['scale'])
            expanded = layout(None, [fitted['x'], fitted['y'], *floating[2:]])
            record('release before the fitted detach commits preserves the grabbed point and original size',
                   fitted=rect(fitted), expanded=rect(expanded))

            action('tile_right')
            layout('right', destinations[1][2])

            compact = configure(640, 480, 1.5)
            cx, cy, cw, ch = rect(compact['work_area'])
            compact_tile = layout('right', [cx+cw//2,cy,cw-cw//2,ch])
            assert compact_tile['id'] == original['id'] and compact_tile['tile_refusals']['right'] is None
            record('compact Notes stays tiled on a 640-pixel logical output', tiled=rect(compact_tile))

            # The output request API starts at 640 logical pixels. Resize the
            # isolated host to exercise a narrower half and its refusal UI.
            host_input('windowsize','--sync',session['host_window'],516,720)
            small = wait(lambda: o if ((o := output())['width'],o['height'],o['scale']) == (344,480,1.5)
                         else None, 'the narrower host output is applied')
            wait_exporter_resize(small)
            sx, sy, sw, sh = rect(small['work_area'])
            restored = layout(None)
            assert rect(restored)[2:] == [min(floating[2], sw), min(floating[3], sh)]
            assert restored['id'] == original['id'] and restored['tile_refusals']['left'] == 'minimum_size', restored
            record('output shrink restores a tile that no longer fits application limits', restored=rect(restored))

            begin_drag()
            denied = offer('left', (3, 200), [sx, sy, sw // 2, sh], 'minimum_size')
            sample = pixel('minimum-refused', denied, refused=True)
            panel = wait(lambda: (top if (top := json.loads((run / 'shell-state.json').read_text()).get('top_panel', {}))
                                  .get('name') == 'Window is too large for this tile' else None),
                         'visible Shell minimum size explanation')
            capture(session['display'], session['xauthority'], run / 'minimum-refused-with-message.png',
                    session['host_window'])
            send('mouseup', 1)
            clear()
            layout(None, rect(restored))
            record('too-small tile shows a rendered refusal and an explanation, preserving floating geometry',
                   refusal=denied, pixel=sample, explanation=panel['name'])

            if remote:
                configure(desktop['width'], desktop['height'], desktop['scale'])
                original_position = rect(layout(None))
                begin_drag()
                offer(*destinations[0])
                result['remote_terminal'] = remote.close(control)
                clear()
                layout(None, original_position)
                record('disconnect with the RFB button held cancels the available tile and restores the drag origin')
                remote = RemoteInput(session, run, control)
                action('tile_right')
                layout('right', destinations[1][2])
                begin_tiled_drag()
                move(730, 260)
                layout(None)
                assert preview() is None
                result['detach_remote_terminal'] = remote.close(control)
                clear()
                layout('right', destinations[1][2])
                record('retiring a fresh RFB lease cancels a detached drag and restores the original tile')
            result['final'] = note()
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as control:
                    result['failure_state'] = control.state()['state']
            except Exception as failure:
                result['failure_state_error'] = str(failure)
    finally:
        if remote and remote.socket:
            try:
                with ControlClient(session['runtime']) as control:
                    result['remote_terminal'] = remote.close(control)
            except Exception as failure:
                result.update(passed=False, remote_cleanup_error=str(failure))
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            result['supervisor_exit'] = process.wait(timeout=20)
        if session:
            pids = [v for k, v in session.items() if k.endswith('_pid') and isinstance(v, int)]
            pids.extend(session.get('remote_pids', []))
            result['cleanup'] = result['supervisor_exit'] == 0 and not Path(session['runtime']).exists() and all(
                not Path(f'/proc/{pid}').exists() for pid in pids)
        result['sources_unchanged'] = all(digest(ROOT / p) == sha for p, sha in result['sources'].items())
        result['passed'] = result.get('passed', False) and result.get('cleanup', False) and result['sources_unchanged']
        if manifest:
            record_bundle_seal(result, *args.installed_bundle, product, manifest)
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(run, flush=True)
    if not result['passed']:
        raise SystemExit(result.get('error', 'Session or source verification failed'))


if __name__ == '__main__':
    main()
