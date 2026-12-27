#!/usr/bin/env python3
"""Exercise exact Shell state actions on real application stacks."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import signal
import subprocess
import tempfile
import time
import traceback
from types import SimpleNamespace

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, supervised_shell_entry, verifier_session_env, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]


def extended_toolkits(stack, run, session, control, remote, product, executable, result):
    helpers = runpy.run_path(str(ROOT/'scripts/verify-electron-ime.py'))
    gtk4 = runpy.run_path(str(ROOT/'scripts/verify-modal-gtk4.py'))
    qt = runpy.run_path(str(ROOT/'scripts/verify-qt-application-menu.py'))
    desk = helpers['Desktop'](run, session, control, remote)
    home = run/'toolkit-home'
    home.mkdir(mode=0o700)

    qt_window, qt_directory = stack.enter_context(qt['qt_probe'](desk, False, local=True, home=home))
    maps = Path('/proc', str(qt_window['pid']), 'maps').read_text().splitlines()
    widgets = Path(next(line.split(maxsplit=5)[-1] for line in maps if '/libQt6Widgets.so.' in line))
    assert qt_window['backend'] == 'wayland'
    qt_input = qt_directory/'input'

    gtk_args = SimpleNamespace(backend='wayland', early_parent=False)
    gtk_state, _, gtk_runtime = stack.enter_context(gtk4['fixture'](desk, product, home, gtk_args))
    gtk_window = wait(lambda: desk.window('GTK 4 Modal Parent'), 'native GTK 4 parent window maps')
    assert gtk_window['backend'] == 'wayland'

    title = 'org.luma.ElectronProbe.wayland'
    electron_window, electron_state = helpers['open_probe'](desk, executable, 'wayland', title)
    with executable.open('rb') as stream:
        electron_digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    with widgets.open('rb') as stream:
        widgets_digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    result['additional_toolkits'] = dict(
        qt_widgets={'library': str(widgets), 'sha256': widgets_digest}, gtk4=gtk_runtime,
        electron={'sha256': electron_digest, 'versions': electron_state()['versions']})

    def read_qt():
        return qt_input.read_text() if qt_input.is_file() else None

    def prepare_electron():
        helpers['focus_editor'](desk, title, electron_state)
        helpers['clear_editor'](desk, electron_state)

    windows = {'qt_widgets': qt_window, 'gtk4': gtk_window, 'electron': electron_window}
    editors = {'qt_widgets': (read_qt, None), 'gtk4': (lambda: gtk_state()['text'].get('Parent'), None),
               'electron': (lambda: electron_state().get('text'), prepare_electron)}
    return windows, editors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--tile-drag', action='store_true', help='exercise real GTK and Chromium Wayland title drags')
    parser.add_argument('--early-x11-return-cycles', type=int, default=0,
                        help='repeat the 1.5x XWayland case without waiting for Dock root focus before Escape')
    parser.add_argument('--escape-on-layout', action='store_true',
                        help='send Escape immediately after the restored layout is observed')
    parser.add_argument('--hold-x11-action-reply', action='store_true',
                        help='stop the private Shell after it receives the XWayland layout reply')
    parser.add_argument('--extended-toolkits', type=Path, metavar='ELECTRON',
                        help='add native Qt Widgets, GTK 4 and the selected Electron binary')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if not 0 <= args.early_x11_return_cycles <= 30 or (args.early_x11_return_cycles and args.tile_drag):
        parser.error('--early-x11-return-cycles must be in 0..30 and applies to window state actions')
    if args.hold_x11_action_reply and not args.early_x11_return_cycles:
        parser.error('--hold-x11-action-reply needs --early-x11-return-cycles')
    if args.extended_toolkits and (args.tile_drag or args.early_x11_return_cycles):
        parser.error('--extended-toolkits applies to the full window state matrix')
    electron = args.extended_toolkits.resolve(strict=True) if args.extended_toolkits else None
    immediate_escape = args.escape_on_layout or args.early_x11_return_cycles > 0
    scenario = 'wayland-toolkit-tiling' if args.tile_drag else 'window-state-toolkits'
    run = ROOT/'.local/verification'/f'{scenario}-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources = [Path(__file__), *sorted((ROOT/'shell').glob('*.py')), *sorted((ROOT/'shell').glob('*.qml')),
               ROOT/'tests/clients/gtk_probe.py', ROOT/'tests/clients/chromium.html',
               *[ROOT/'scripts'/name for name in ('validation_dock.py', 'validation_remote.py',
                 'verify-remote-input-integration.py', 'control_client.py', 'validation.py', 'capture.py',
                 'run-session.py', 'run-session.sh', 'releasectl.py')],
               *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    if electron:
        sources.extend(ROOT/path for path in ('scripts/verify-electron-ime.py', 'scripts/verify-modal-gtk4.py',
                       'scripts/verify-qt-application-menu.py', 'tests/clients/qt_menu_probe.py',
                       'tests/clients/gtk4_modal_probe.py', 'tests/clients/electron_probe.cjs'))
    digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
    result = dict(scope=('GTK3 and Chromium Wayland title drag, software rendering' if args.tile_drag
                         else 'Qt/GTK3/Chromium/XWayland real Shell state menu, software rendering'),
                  gpu_validation=False, input_mode='RFB' if args.remote_input else 'native XTEST',
                  checks=[], actions=[], observations=[], early_x11_return_cycles=args.early_x11_return_cycles,
                  escape_on_layout=immediate_escape, hold_x11_action_reply=args.hold_x11_action_reply,
                  source_sha256={str(p.relative_to(ROOT)): digest(p) for p in sources})
    process = session = remote = hook_directory = None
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
        if args.hold_x11_action_reply:
            hook_directory = tempfile.TemporaryDirectory(prefix='luma-hold-shell-reply-')
            hook = Path(hook_directory.name)
            marker = hook/'stopped.pid'
            (hook/'sitecustomize.py').write_text(f"""
import os
from pathlib import Path
import signal
import sys

if sys.argv[0].endswith({supervised_shell_entry(product)!r}):
    sys.path.insert(0, str(Path(sys.argv[0]).resolve().parent))
    from window_actions import WindowActions
    original_reply = WindowActions.reply

    def hold_reply(self, request_id, message):
        action = original_reply(self, request_id, message)
        if action and action.operation == 'unmaximize' and message.get('action_state') == 'submitted':
            Path({str(marker)!r}).write_text(str(os.getpid()))
            os.kill(os.getpid(), signal.SIGSTOP)
        return action

    WindowActions.reply = hold_reply
""")
            env['PYTHONPATH'] = os.pathsep.join(filter(None, (str(hook), env.get('PYTHONPATH'))))
        if args.tile_drag:
            env.update(WAYLAND_DEBUG='client', LUMA_CLIENT_WAYLAND_DEBUG='client')
        else:
            clients += ['--with-demo', '--with-x11']
        process = subprocess.Popen([*launch, *clients, *flags, '--output-dir', str(run)], cwd=product,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, env=verifier_session_env(env))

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

        with ControlClient(session['runtime']) as control, ExitStack() as fixtures:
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
            wait(lambda: (run/'shell-state.json').is_file(), 'original Shell UI state')
            if not remote:
                ev('windowfocus', '--sync', session['host_window'])
                wait(lambda: control.request('metrics')['native_host_keys']['focused'], 'actual host focus')

            editors = {}
            if electron:
                extra_windows, editors = extended_toolkits(fixtures, run, session, control, remote,
                                                          product, electron, result)
                targets = {**extra_windows, **targets}
                result['scope'] += ' with native Qt Widgets, GTK 4 and Electron'
            result['original_windows'] = targets

            def action(identity, operation='activate', pointer=False, after_submit=None):
                reply = activate_window_menu(control, run, identity, ev, operation=operation, pointer=pointer,
                                             after_submit=after_submit)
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

            def leave_dock(identity, kind, scale, *, held_reply=False):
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

                if held_reply:
                    root_ready()
                    attempt['popup_while_shell_stopped'] = control.request('metrics').get('shell_popup_geometry')
                elif not immediate_escape:
                    # The menu can report closure before native focus returns.
                    wait(root_ready, 'the native Dock root has the keyboard and remembers the original window')
                attempt['escape_ns'] = time.monotonic_ns()
                ev('key', 'Escape')
                try:
                    wait(lambda: not state()['dock_keyboard']['active'] and window(identity)['active'],
                         'one Escape returns keyboard focus to the original window', 2 if held_reply else 15)
                except AssertionError:
                    root_ready()
                    metrics = control.request('metrics')
                    attempt['popup_after_escape'] = metrics.get('shell_popup_geometry')
                    attempt['receipt_after_escape'] = metrics['shell_input'].get('last')
                    raise
                attempt['returned_ns'] = time.monotonic_ns()

            def editor_text(kind, identity):
                if kind in editors:
                    return editors[kind][0]()
                if kind == 'qt':
                    return (run/'input.txt').read_text()
                if kind == 'chromium':
                    return window(identity)['title'].removeprefix('Luma Chromium | ')
                return json.loads((run/f'{kind}-state.json').read_text())['text']

            def text(kind, identity, scale, value):
                w = wait(lambda: (w if (w:=window(identity)) and w['active'] else None), 'original editor focus')
                if kind in editors:
                    read, prepare = editors[kind]
                    if prepare:
                        prepare()
                    elif read():
                        ev('key', 'ctrl+a', 'BackSpace')
                        wait(lambda: read() == '', f'original {kind} editor clears the previous text')
                    ev('type', '--clearmodifiers', value)
                    wait(lambda: read() == value, f'original {kind} editor text')
                    return
                if kind in ('qt','chromium'):
                    x, y = w['x']+120, w['y']+(180 if kind=='qt' else 150)
                else:
                    entry = json.loads((run/f'{kind}-geometry.json').read_text())['entry']
                    x = w['x']-w['geometry_offset']['x']+entry[0]+entry[2]/2
                    y = w['y']-w['geometry_offset']['y']+entry[1]+entry[3]/2
                ev('mousemove', round(x*scale), round(y*scale), 'click', 1, 'key', 'ctrl+a')
                ev('type', '--clearmodifiers', value)
                wait(lambda: editor_text(kind, identity) == value, f'original {kind} editor text')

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

            scales = (1.5,)*args.early_x11_return_cycles if args.early_x11_return_cycles else (1, 1.25, 1.5, 2)
            for scale in scales:
                change = (remote.configure_output(1280,800,scale) if remote else
                          control.request('configure_output', width=1280, height=800, scale=scale))
                assert change['status']=='accepted', change
                wait(lambda: state()['outputs'][0]['configuration_id']==change['configuration_id'], 'output configuration')
                # Qt rounds positive half pixels up (890 * 1.25 -> 1113).
                def dock_scaled():
                    return any(w['shell_panel'] == 'dock' and w['mapped'] and w['buffer']
                               and all(w['buffer'][axis] == int(w[axis] * scale + 0.5)
                                       for axis in ('width', 'height'))
                               for w in state()['windows'])
                wait(dock_scaled, 'actual Dock buffer scale')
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
                    if args.early_x11_return_cycles and kind != 'x11':
                        continue
                    identity = original['id']
                    action(identity)
                    floating_text = f'{kind}-{scale}-floating'
                    text(kind, identity, scale, floating_text)
                    floating = rect(window(identity))
                    action(identity, 'maximize', pointer=True)
                    layout(identity, True, False, fill)
                    action(identity, 'fullscreen')
                    layout(identity, True, True, full)
                    action(identity, 'unfullscreen')
                    layout(identity, True, False, fill)
                    if args.hold_x11_action_reply:
                        shell_pid = session['shell_pid']
                        shell_stat = Path(f'/proc/{shell_pid}/stat')
                        descriptor = os.pidfd_open(shell_pid)
                        try:
                            def shell_stopped():
                                return shell_stat.read_text().rsplit(') ', 1)[1][0] == 'T'

                            def restore_while_shell_stopped():
                                wait(lambda: marker.is_file() and marker.read_text() == str(shell_pid) and shell_stopped(),
                                     'the owned Shell stops on the accepted window state reply', 5)
                                layout(identity, False, False, floating)
                                leave_dock(identity, kind, scale, held_reply=True)
                                assert shell_stopped()
                                result['dock_returns'][-1]['shell_still_stopped_after_escape'] = True
                                signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                            action(identity, 'unmaximize', pointer=True, after_submit=restore_while_shell_stopped)
                        finally:
                            try:
                                signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                            except ProcessLookupError:
                                pass
                            os.close(descriptor)
                            marker.unlink(missing_ok=True)
                    else:
                        action(identity, 'unmaximize', pointer=True)
                        layout(identity, False, False, floating)
                        leave_dock(identity, kind, scale)
                    assert editor_text(kind, identity) == floating_text, f'{kind} text survives fill and fullscreen restore'
                    restored_text = f'{kind}-{scale}-restored'
                    text(kind, identity, scale, restored_text)
                    action(identity, 'minimize')
                    wait(lambda: window(identity)['minimized'], 'original target actually minimized')
                    action(identity)
                    restored = layout(identity, False, False, floating)
                    assert restored['pid']==original['pid'] and restored['window_generation']==original['window_generation']
                    assert editor_text(kind, identity) == restored_text, f'{kind} text survives minimize and restore'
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
        if hook_directory:
            hook_directory.cleanup()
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
