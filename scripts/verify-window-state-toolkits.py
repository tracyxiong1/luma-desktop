#!/usr/bin/env python3
"""Exercise exact Shell state actions on four real application stacks."""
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
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--tile-drag', action='store_true', help='exercise real GTK and Chromium Wayland title drags')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    scenario = 'wayland-toolkit-tiling' if args.tile_drag else 'window-state-toolkits'
    run = ROOT/'.local/verification'/f'{scenario}-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources = [Path(__file__), *sorted((ROOT/'shell').glob('*.py')), *sorted((ROOT/'shell').glob('*.qml')),
               ROOT/'tests/clients/gtk_probe.py', ROOT/'tests/clients/chromium.html',
               *[ROOT/'scripts'/name for name in ('validation_dock.py', 'validation_remote.py',
                 'verify-remote-input-integration.py', 'control_client.py', 'validation.py', 'capture.py',
                 'run-session.py', 'run-session.sh', 'releasectl.py')],
               *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
    result = dict(scope=('GTK3 and Chromium Wayland title drag, software rendering' if args.tile_drag
                         else 'Qt/GTK3/Chromium/XWayland real Shell state menu, software rendering'),
                  gpu_validation=False, input_mode='RFB' if args.remote_input else 'native XTEST',
                  checks=[], actions=[], observations=[],
                  source_sha256={str(p.relative_to(ROOT)): digest(p) for p in sources})
    process = session = remote = None
    references = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    reference_before = [path_identity(path) for path in references]
    try:
        product, bundle = ROOT, None
        launch = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
        if args.installed_bundle:
            store, name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle = releases.validate(name)
            launch = ['/usr/bin/python3', '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                      'launch', '--bundle', name, '--']
            result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
            result['installed_bundle']['payload_sha256'] = bundle['payload']['sha256']
        flags = ['--with-remote'] if args.remote_input else ['--max-output-size', '3200x2400']
        clients = ['--with-gtk', '--with-chromium']
        env = os.environ.copy()
        if args.tile_drag:
            env.update(WAYLAND_DEBUG='client', LUMA_CLIENT_WAYLAND_DEBUG='client')
        else:
            clients += ['--with-demo', '--with-x11']
        process = subprocess.Popen([*launch, *clients, *flags, '--output-dir', str(run)], cwd=product,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, env=env)

        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run/'session.json').exists()

        wait(ready, 'private session startup', 40)
        session = json.loads((run/'session.json').read_text())
        result['compositor_build'], result['qt_build'] = session['compositor_build'], session['qt_build']
        executable = Path('/proc', str(session['compositor_pid']), 'exe')
        result['running_core_sha256'] = digest(executable)
        assert result['running_core_sha256'] == session['compositor_build']['sha256']
        if bundle:
            assert executable.resolve(strict=True) == product/'target'/bundle['profile']/'luma-compositor'
            assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product

        def ev(*values):
            with (run/'input.jsonl').open('a') as log:
                log.write(json.dumps(dict(time_ns=time.monotonic_ns(), args=values))+'\n')
            if remote:
                remote.input(*values)
            else:
                subprocess.run(['xdotool', *map(str, values)], check=True, capture_output=True, timeout=5,
                    env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))

        with ControlClient(session['runtime']) as control:
            if args.remote_input:
                remote = RemoteInput(session, run, control)
                result['remote_handshake'], result['remote_active'] = remote.handshake, remote.active

            def state():
                return control.state()['state']

            def window(identity):
                return next((w for w in state()['windows'] if w['id']==identity), None)

            titles = {'gtk':'Luma GTK Probe', 'chromium':'Luma Chromium Probe'}
            if not args.tile_drag:
                titles = {'qt':'Luma Notes', **titles, 'x11':'Luma X11 Probe'}

            def originals():
                windows = state()['windows']
                targets = {kind: next((w for w in windows if w['title']==title and w['mapped']
                    and w['role']=='application' and w['buffer']), None) for kind, title in titles.items()}
                return targets if all(targets.values()) else None

            targets = wait(originals, 'original application roots')
            result['original_windows'] = targets
            wait(lambda: (run/'shell-state.json').is_file(), 'original Shell UI state')
            if not remote:
                ev('windowfocus', '--sync', session['host_window'])
                wait(lambda: control.request('metrics')['native_host_keys']['focused'], 'actual host focus')

            def action(identity, operation='activate', pointer=False):
                reply = activate_window_menu(control, run, identity, ev, operation=operation, pointer=pointer)
                result['actions'].append(reply)
                accepted = ('applied','deferred') if operation=='activate' else (
                    ('applied',) if operation=='minimize' else ('submitted',))
                assert reply['window_action']['action_state'] in accepted, reply

            def rect(w):
                return [w[k] for k in ('x','y','width','height')]

            def layout(identity, maximized, fullscreen, expected, tile=None):
                def matches():
                    w = window(identity)
                    return (w and w['mapped'] and not w['minimized'] and not w['layout_pending']
                            and w['maximized']==maximized and w['fullscreen']==fullscreen
                            and rect(w)==expected and w['tile']==tile and w)
                committed = wait(matches, f'original {identity} layout {maximized}/{fullscreen}/{expected}')
                result['observations'].append(dict(time_ns=time.monotonic_ns(), window=committed))
                return committed

            def leave_dock(identity, kind, scale):
                attempt = dict(window=identity, toolkit=kind, scale=scale, waiting_since_ns=time.monotonic_ns())
                result.setdefault('dock_returns', []).append(attempt)

                def root_ready():
                    core = state()
                    shell = json.loads((run/'shell-state.json').read_text())
                    dock = core['dock_keyboard']
                    root_focused = any(w['id'] == dock['shell_window'] and w['active'] for w in core['windows'])
                    attempt['last_focus'] = dict(dock=dock, core_root_active=root_focused,
                                                 shell_root_focused=shell.get('shell_root_focused'))
                    return (dock['active'] and dock['return_window'] == identity and root_focused
                            and shell.get('shell_root_focused'))

                # The menu can report closure before its native keyboard focus
                # returns to the Dock root. Escape on that root leaves the Dock.
                wait(root_ready, 'the native Dock root has the keyboard and remembers the original window')
                attempt['escape_ns'] = time.monotonic_ns()
                ev('key', 'Escape')
                wait(lambda: not state()['dock_keyboard']['active'] and window(identity)['active'],
                     'one Escape returns keyboard focus to the original window')
                attempt['returned_ns'] = time.monotonic_ns()

            def text(kind, identity, scale, value):
                w = wait(lambda: (w if (w:=window(identity)) and w['active'] else None), 'original editor focus')
                if kind in ('qt','chromium'):
                    x, y = w['x']+120, w['y']+(180 if kind=='qt' else 150)
                else:
                    entry = json.loads((run/f'{kind}-geometry.json').read_text())['entry']
                    x = w['x']-w['geometry_offset']['x']+entry[0]+entry[2]/2
                    y = w['y']-w['geometry_offset']['y']+entry[1]+entry[3]/2
                ev('mousemove', round(x*scale), round(y*scale), 'click', 1, 'key', 'ctrl+a')
                ev('type', '--clearmodifiers', value)
                if kind=='qt':
                    wait(lambda: (run/'input.txt').read_text()==value, 'original Qt text')
                elif kind=='chromium':
                    wait(lambda: window(identity)['title']=='Luma Chromium | '+value, 'original Chromium text')
                else:
                    wait(lambda: json.loads((run/f'{kind}-state.json').read_text())['text']==value, 'original GTK/X11 text')

            def verify_title_drag(kind, original, scale, work, output_height):
                identity = original['id']
                start = window(identity)
                assert start['backend'] == 'wayland' and start['can_tile'], start
                floating = rect(start)
                left = [work[0], work[1], work[2] // 2, work[3]]
                right = [work[0] + left[2], work[1], work[2] - left[2], work[3]]
                edge_left = work[0] + 3
                edge_right = right[0] + right[2] - 3
                half_h = work[3] // 2
                corners = {
                    'top_left': ((edge_left, 3), [*left[:3], half_h]),
                    'top_right': ((edge_right, 3), [*right[:3], half_h]),
                    'bottom_left': ((edge_left, output_height - 3),
                                    [left[0], work[1] + half_h, left[2], work[3] - half_h]),
                    'bottom_right': ((edge_right, output_height - 3),
                                     [right[0], work[1] + half_h, right[2], work[3] - half_h]),
                }

                def record(name, **data):
                    result['checks'].append(dict(name=f'{kind} {scale:g}x {name}', passed=True, **data))
                    print(f'{kind} {scale:g}x {name}', flush=True)

                def move(x, y):
                    ev('mousemove', round(x * scale), round(y * scale))

                def begin(horizontal=150):
                    log = run / f'{kind}.log'

                    def requests():
                        return [line.strip() for line in log.read_text().splitlines()
                                if 'xdg_toplevel' in line and '.move(' in line]

                    previous = len(requests())
                    w = window(identity)
                    # The GTK header is taller than Chromium's app frame.
                    x, y = w['x'] + horizontal, w['y'] + (24 if kind == 'gtk' else 11)
                    move(x - 20, y)
                    move(x, y)
                    wait(lambda: control.request('metrics')['pointer_window'] == identity,
                         'actual pointer over original title')
                    ev('mousedown', 1)
                    for delta in (12, 26, 45):
                        ev('sleep', .065)
                        move(x - delta, y + 1)
                    request = wait(lambda: (lines[-1] if len(lines := requests()) > previous else None),
                                   f'actual {kind} xdg_toplevel.move')
                    serial = request.rsplit(', ', 1)[-1].split(')', 1)[0]
                    # RFB motions can reach the client before its move request
                    # is dispatched. Wait for Core to take the pointer grab,
                    # then send the edge/anchor motion as a new event.
                    wait(lambda: any('wl_pointer' in line and f'.leave({serial},' in line
                                     for line in log.read_text().splitlines()),
                         f'compositor accepts the {kind} move and clears the client pointer')
                    return x, y, request

                def offer(tile, position, expected):
                    move(*position)
                    offered = wait(lambda: (p if (p := state()['tile_preview']) and p['window'] == identity
                                             and p['tile'] == tile else None), f'{kind} {tile} preview')
                    assert offered['refusal'] is None and rect(offered) == expected, offered
                    x, y, w, h = expected
                    point = (round((x + w / 2) * scale), round((y + h / 2) * scale))

                    def sampled():
                        rgb = capture(session['display'], session['xauthority'],
                                      run/f'{kind}-{scale:g}x-{tile}-preview.png',
                                      session['host_window']).getpixel(point)
                        return rgb if rgb[2] - rgb[0] > 40 else None
                    return wait(sampled, 'actual blue compositor preview')

                def release():
                    ev('mouseup', 1)
                    wait(lambda: not control.request('metrics')['pointer_grabbed'] and state()['tile_preview'] is None,
                         'original drag and preview cleared')

                def assert_original(w):
                    assert w['pid'] == original['pid'] and w['window_generation'] == original['window_generation']
                    assert w['buffer'] and w['buffer']['width'] >= round(w['width'] * scale), w
                    assert w['buffer']['height'] >= round(w['height'] * scale), w

                def assert_text(expected):
                    if kind == 'gtk':
                        assert json.loads((run/'gtk-state.json').read_text())['text'] == expected
                    else:
                        assert window(identity)['title'] == 'Luma Chromium | ' + expected

                action(identity)
                original_text = f'{kind}-{scale}-before-tile'
                text(kind, identity, scale, original_text)
                _, _, request = begin()
                rgb = offer('left', (edge_left, 215), left)
                release()
                tiled = layout(identity, False, False, left, tile='left')
                assert_original(tiled)
                record('title drag places the left tile with its own buffer', tile=left, buffer=tiled['buffer'],
                       wire=request, pixel=rgb)

                px, py, request = begin()
                cursor = (work[0] + work[2] * 3 // 5, work[1] + 180)
                move(*cursor)
                expected_x = round(cursor[0] - (px - left[0]) / left[2] * (floating[2] - 1))
                expected_y = cursor[1] - (py - left[1])

                def detached():
                    w = window(identity)
                    return (w and not w['layout_pending'] and w['tile'] is None and rect(w)[2:] == floating[2:]
                            and abs(w['x'] - expected_x) <= 1 and abs(w['y'] - expected_y) <= 1 and w)

                restored = wait(detached, 'original floating size follows the grabbed title point')
                assert_original(restored)
                ev('key', 'Escape')
                layout(identity, False, False, left, tile='left')
                release()
                record('detached buffer follows its title point and Escape restores the original tile',
                       wire=request, floating=rect(restored), cursor=cursor)

                # Separate the title presses around cancellation by more
                # than the toolkit's same-position double-click distance.
                _, _, request = begin(horizontal=225)
                rgb = offer('right', (edge_right, 215), right)
                release()
                assert_original(layout(identity, False, False, right, tile='right'))
                action(identity, 'untile', pointer=True)
                assert_original(layout(identity, False, False, floating))
                ev('key', 'Escape')
                assert_text(original_text)
                edited = f'{kind}-{scale}-after-restore'
                text(kind, identity, scale, edited)
                record('opposite tile and menu restore preserve the original editor and its text',
                       wire=request, tile=right, pixel=rgb, restored=floating, retained_text=original_text)

                for index, (slot, (position, expected)) in enumerate(corners.items()):
                    _, _, request = begin(horizontal=150 if index % 2 == 0 else 225)
                    rgb = offer(slot, position, expected)
                    release()
                    placed = layout(identity, False, False, expected, tile=slot)
                    assert_original(placed)
                    assert_text(edited)
                    action(identity, 'untile')
                    assert_original(layout(identity, False, False, floating))
                    ev('key', 'Escape')
                    wait(lambda: window(identity)['active'], 'original editor regains focus after corner restore')
                    assert_text(edited)
                    record(f'{slot} drag places the original window and restores its text and geometry',
                           slot=slot, tile=expected, preview_point=position, buffer=placed['buffer'],
                           wire=request, pixel=rgb, restored=floating, retained_text=edited)

                action(identity, 'tile_left')
                layout(identity, False, False, left, tile='left')
                ev('key', 'Escape')
                begin()
                move(*cursor)
                wait(detached, 'floating title follows the pointer before an ordinary release')
                release()
                final = wait(detached, 'ordinary release keeps the same anchored floating geometry')
                record('release outside the edges keeps the original floating size and current position',
                       floating=rect(final))

            for scale in (1, 1.25, 1.5, 2):
                change = (remote.configure_output(1280,800,scale) if remote else
                          control.request('configure_output', width=1280, height=800, scale=scale))
                assert change['status']=='accepted', change
                wait(lambda: state()['outputs'][0]['configuration_id']==change['configuration_id'], 'output configuration')
                wait(lambda: any(w['role']=='shell' and w['buffer'] and w['buffer']['width']==round(w['width']*scale)
                                for w in state()['windows']), 'actual Shell buffer scale')
                output = state()['outputs'][0]
                fill = [output['work_area'][k] for k in ('x','y','width','height')]
                full = [0,0,output['width'],output['height']]
                if args.tile_drag:
                    if remote and scale != 1:
                        exporter = run/'remote-exporter-1.log'
                        pixels = f'{output["physical_width"]}, {output["physical_height"]},'
                        wait(lambda: re.search(r'rfbNewFramebuffer\([^,]+, [^,]+, ' + pixels,
                                               exporter.read_text()), 'RFB exporter uses the new physical size')
                    for kind, original in targets.items():
                        verify_title_drag(kind, original, scale, fill, output['height'])
                    continue
                for kind, original in targets.items():
                    identity = original['id']
                    action(identity)
                    text(kind, identity, scale, f'{kind}-{scale}-floating')
                    floating = rect(window(identity))
                    action(identity, 'maximize', pointer=True)
                    layout(identity, True, False, fill)
                    action(identity, 'fullscreen')
                    layout(identity, True, True, full)
                    action(identity, 'unfullscreen')
                    layout(identity, True, False, fill)
                    action(identity, 'unmaximize', pointer=True)
                    layout(identity, False, False, floating)
                    leave_dock(identity, kind, scale)
                    text(kind, identity, scale, f'{kind}-{scale}-restored')
                    action(identity, 'minimize')
                    wait(lambda: window(identity)['minimized'], 'original target actually minimized')
                    action(identity)
                    restored = layout(identity, False, False, floating)
                    assert restored['pid']==original['pid'] and restored['window_generation']==original['window_generation']
                    text(kind, identity, scale, f'{kind}-{scale}-deiconified')
                    capture(session['display'], session['xauthority'], run/f'{kind}-{scale}x.png', session['host_window'])
                    result['checks'].append(dict(name=f'{kind} fill/fullscreen/restore/minimize and original input',
                                                  scale=scale, passed=True, window=identity, floating=floating))
                    print(f'{kind} {scale}x passed', flush=True)
        if bundle:
            assert releases.validate(name) == (product, bundle)
        result['passed'] = True
    except BaseException as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if session:
            try:
                result['failure_shell'] = json.loads((run/'shell-state.json').read_text())
                with ControlClient(session['runtime']) as control:
                    result['failure_state'] = control.state()['state']
                capture(session['display'], session['xauthority'], run/'failure.png', session['host_window'])
            except Exception as secondary:
                result['capture_error'] = repr(secondary)
    finally:
        if remote and remote.socket:
            try:
                with ControlClient(session['runtime']) as control:
                    result['remote_terminal'] = remote.close(control)
            except Exception as error:
                result.update(passed=False, remote_cleanup_error=repr(error))
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=20)
            run.mkdir(parents=True, exist_ok=True)
            (run/'launcher.log').write_bytes(stdout+stderr)
            result['supervisor_exit'] = process.returncode
        if session:
            result['cleanup'] = process.returncode==0 and not Path(session['runtime']).exists()
            for display in filter(None, (session['display'], session['xwayland_display'])):
                number = display[1:].split('.')[0]
                result['cleanup'] &= not Path('/tmp/.X11-unix/X'+number).exists() and not Path('/tmp/.X'+number+'-lock').exists()
            result['checks'].append(dict(name='owned runtime/display cleanup', passed=result['cleanup']))
        result['sources_unchanged'] = all(digest(p)==result['source_sha256'][str(p.relative_to(ROOT))] for p in sources)
        result['reference_unchanged'] = [path_identity(path) for path in references] == reference_before
        result['passed'] = (result.get('passed', False) and result.get('cleanup', False)
                            and result['sources_unchanged'] and result['reference_unchanged'])
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result,indent=2)+'\n')
        print(run, flush=True)
    return 0 if result['passed'] else 1


if __name__=='__main__':
    raise SystemExit(main())
