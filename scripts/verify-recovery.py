#!/usr/bin/env python3
"""Measure Shell recovery against original windows in an isolated Wayland session."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import statistics
import subprocess
import time
import traceback

from capture import capture
from control_client import ControlClient
from validation import display_retired, path_identity, pin_paths, verifier_session_env, wait, x11_display_paths
from validation_dock import activate_window_menu, open_window_menu
from validation_launch import launch_fifo_fixture
from validation_recovery_viewer import RecoveryViewer, panel_colors, panel_points
from validation_remote import RemoteInput
from validation_shell_supervision import activation_target, editor_dock_button, pause_shell, presented_shell, send_owned

ROOT = Path(__file__).resolve().parents[1]


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def original_windows(state, pids):
    fields = ('id', 'pid', 'window_generation', 'client_generation', 'backend', 'workspace',
              'application', 'x', 'y', 'width', 'height', 'minimized', 'maximized', 'fullscreen')
    return {str(w['id']): {field: w[field] for field in fields} for w in state['windows']
            if w['pid'] in pids and w['role'] == 'application' and w['mapped'] and w['buffer']}


def startup_timings(log, started):
    text = log.read_text()
    wall = re.findall(r'^Shell startup (\w+) (\d+)$', text, re.MULTILINE)
    initialization = ('appearance', 'desktop') if any(name == 'appearance' for name, _ in wall) else ()
    order = ('entry', 'imports', 'gui', *initialization, 'qml_begin', 'qml_loaded', 'ready')
    assert tuple(name for name, _ in wall) == order, wall

    def deltas(stamps, start=None):
        assert stamps == sorted(stamps), stamps
        # Only the wall clock has a supervisor timestamp. It can trail
        # Python entry slightly when the child runs before spawn returns.
        names = order[1:] if start is None else order
        if start is not None:
            stamps = [start, *stamps]
        return {name: round((stamp - previous) / 1e9, 6)
                for name, stamp, previous in zip(names, stamps[1:], stamps[:-1], strict=True)}

    result = dict(startup_phases_seconds=deltas([int(stamp) for _, stamp in wall], started))
    if re.search(r'^Shell cpu ', text, re.MULTILINE):
        cpu = re.findall(r'^Shell cpu (\w+) (\d+) (\d+)$', text, re.MULTILINE)
        assert tuple(name for name, _, _ in cpu) == order, cpu
        result['startup_cpu_phases_seconds'] = deltas([int(process) for _, process, _ in cpu])
        result['startup_gui_cpu_phases_seconds'] = deltas([int(gui) for _, _, gui in cpu])
    return result


def measure_idle_scene(control, run, samples, *, require_clock_rollover=False):
    def clock():
        return json.loads((run/'shell-state.json').read_text())['top_panel']['clock']

    def set_trace(enabled):
        assert control.request('trace_frames', enabled=enabled)['status'] == 'accepted'

    already_tracing = control.request('metrics')['frame_trace']['enabled']
    if not already_tracing:
        set_trace(True)
    saw_rollover = False
    try:
        before = control.request('metrics')
        before_clock = clock()
        deadline = time.monotonic() + (67 if require_clock_rollover else 4)
        while time.monotonic() < deadline:
            time.sleep(.8)
            after_clock = clock()
            after = control.request('metrics')
            start, end = before['frame_trace'], after['frame_trace']
            frames = after['rendered_frames'] - before['rendered_frames']
            commits = [dict(index=frame['index'], surface_commits=frame.get('surface_commits'))
                       for frame in end['samples'] if frame['index'] > start['total']]
            complete_trace = (end['enabled'] and end['generation'] == start['generation']
                              and end['total'] - start['total'] == frames and len(commits) == frames)
            clock_changed = before_clock != after_clock
            menu_only = any(set(frame['surface_commits'] or {}) == {'menu_bar'} for frame in commits)
            clock_credit = int(complete_trace and clock_changed and menu_only)
            measured = dict(clock_before=before_clock, clock_after=after_clock, frames_in_800ms=frames,
                            trace_complete=complete_trace, frames=commits, clock_credit=clock_credit)
            samples.append(measured)
            assert complete_trace and frames <= 1 + clock_credit, measured
            saw_rollover |= clock_changed
            if not clock_changed and (saw_rollover or not require_clock_rollover):
                return measured
            # Share the endpoint so a rollover cannot fall between samples.
            before, before_clock = after, after_clock
        expectation = 'clock rollover and a stable idle sample' if require_clock_rollover else 'stable idle sample'
        raise AssertionError(f'Timed out waiting for {expectation}')
    finally:
        if not already_tracing:
            set_trace(False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cycles', type=int, default=3)
    parser.add_argument('--toolkits', action='store_true')
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument('--remote-input', action='store_true')
    transport.add_argument('--direct-desktop', action='store_true',
                           help='use a real 1x HD Chromium viewer on the Headless backend')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--startup-trace', action='store_true', help='measure the startup phases of each replacement Shell')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    scenario = parser.add_mutually_exclusive_group()
    scenario.add_argument('--large-snapshot', action='store_true',
                          help='preserve 22 long-title windows across replacement and cancel a held switcher')
    scenario.add_argument('--dock-startup', action='store_true',
                          help='pause the replacement before readiness and exercise the first fresh Dock shortcut')
    scenario.add_argument('--dock-held-key', action='store_true',
                          help='replace the Shell while a key is held in the keyboard-focused Dock')
    scenario.add_argument('--pointer-menu-held-key', action='store_true',
                          help='replace the Shell while a key is held in a right-click Dock menu')
    parser.add_argument('--unfocused', action='store_true',
                        help='open the right-click menu from a desktop without a focused window')
    parser.add_argument('--expect-deferred-workspace-menus', action='store_true',
                        help='check that all three workspace popups are still lazy after Shell startup')
    parser.add_argument('--expect-deferred-application-menu', action='store_true',
                        help='check that the application popup is absent after Shell startup')
    parser.add_argument('--expect-deferred-switcher', action='store_true',
                        help='check that the switcher controls are created on first use')
    parser.add_argument('--expect-deferred-dock-hint', action='store_true',
                        help='check that an idle Dock has not created its tooltip window')
    parser.add_argument('--idle-at-clock-rollover', action='store_true',
                        help='keep sampling the recovered idle desktop across the next real minute')
    args = parser.parse_args()
    if args.cycles < 1:
        parser.error('cycles must be positive')
    if args.unfocused and not args.pointer_menu_held_key:
        parser.error('--unfocused requires --pointer-menu-held-key')
    if args.expect_deferred_switcher and not args.large_snapshot:
        parser.error('--expect-deferred-switcher requires --large-snapshot')
    run = ROOT/'.local/verification'/f'recovery-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    result = dict(scope='SIGKILL to supervised Shell startup and actual rendered panels',
                  input='HD Chromium' if args.direct_desktop else 'RFB' if args.remote_input else 'Native XTEST',
                  toolkits=args.toolkits, dock_held_key=args.dock_held_key,
                  pointer_menu_held_key=args.pointer_menu_held_key, unfocused=args.unfocused,
                  gpu_validation=False, dock_startup=args.dock_startup, large_snapshot=args.large_snapshot,
                  checks=[], cycles=[])
    flags = ['--with-gtk', '--with-chromium', '--with-x11'] if args.toolkits else []
    if args.remote_input:
        flags.append('--with-remote')
    elif args.direct_desktop:
        flags.extend(['--direct-desktop', '--remote-fixed-size'])
    product, bundle = ROOT, None
    launch = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
    if args.installed_bundle:
        from releasectl import Releases
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        launch = ['/usr/bin/python3', '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                  'launch', '--bundle', name, '--']
        result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
        result['bundle_shell_sha256'] = digest(product/'shell/Shell.qml')
    runtime_sources = [*sorted((product/'shell').glob('*.py')), *sorted((product/'shell').glob('*.qml')),
                       product/'ui/tokens.json', product/'dependencies/fonts/source.json',
                       product/'scripts/run-session.py', product/'scripts/run-session.sh',
                       product/'scripts/desktop_catalog.py',
                       *[product/'remote'/name for name in ('gateway.py', 'input_owner.py', 'transport.py')],
                       *sorted((product/'crates/luma-compositor/src').rglob('*.rs'))]
    verifier_sources = [Path(__file__), ROOT/'tests/clients/switcher_budget.py', ROOT/'tests/clients/stdin_fixture.py',
                        *[ROOT/'scripts'/name for name in ('control_client.py', 'control_frames.py', 'validation_launch.py',
                                                          'validation_remote.py', 'validation_dock.py',
                                                          'validation_recovery_viewer.py', 'remote_measurement.py',
                                                          'validation_shell_supervision.py', 'capture.py',
                                                          'output_observer.py', 'validation.py',
                                                          'appearance.py', 'typography.py', 'font_profile.py')]]
    if args.direct_desktop:
        verifier_sources.append(ROOT/'scripts/browser_fixture.py')
    if bundle:
        verifier_sources.append(ROOT/'scripts/releasectl.py')
    source_files = {str(path.relative_to(product)): path for path in runtime_sources}
    source_files.update((str(path.relative_to(ROOT)), path) for path in verifier_sources)
    hashes = result['source_sha256'] = {name: digest(path) for name, path in source_files.items()}
    launch_env = os.environ | ({'LUMA_SHELL_STARTUP_TRACE': '1'} if args.startup_trace else {})
    process = subprocess.Popen([*launch, '--with-demo', *flags, '--output-dir', str(run)],
                               cwd=product, env=verifier_session_env(launch_env), stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    session = remote = fixture = None
    replaced = []
    held_switcher = False
    held_dock_key = False
    reference = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    reference_before = tuple(map(path_identity, reference))
    display_pins = ExitStack()
    viewer_stack = ExitStack()
    display_paths = {}

    def manifest():
        return json.loads((run/'session.json').read_text())

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        def started():
            if process.poll() is not None:
                raise RuntimeError('The isolated session exited during startup')
            return (run/'session.json').is_file()

        wait(started, 'private session', 40)
        session = manifest()
        for key in ('display', 'xwayland_display'):
            if display := session[key]:
                display_paths.update(display_pins.enter_context(pin_paths(x11_display_paths(display))))
        result['core'] = session['compositor_build']
        result['qt'] = session['qt_build']
        assert digest(Path('/proc', str(session['compositor_pid']), 'exe')) == result['core']['sha256']
        if args.installed_bundle:
            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                product/'target'/bundle['profile']/'luma-compositor')
        pids = {session[name+'_pid'] for name in ('demo', 'gtk', 'chromium', 'x11') if session.get(name+'_pid')}
        assert len(pids) == (4 if args.toolkits else 1)
        palette = json.loads((product/'ui/tokens.json').read_text())['colors']['light']

        def native(*keys):
            env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])
            subprocess.run(['xdotool', *map(str, keys)], check=True, capture_output=True, timeout=5, env=env)

        with ControlClient(session['runtime']) as control:
            if args.remote_input:
                remote = RemoteInput(session, run, control)
                send = remote.input
            elif not args.direct_desktop:
                native('windowfocus', '--sync', session['host_window'])
                send = native

            def state():
                return control.state()['state']

            def released_system_keys():
                metrics = control.request('metrics')
                keys = metrics['system_keys']
                return metrics['keyboard_pressed_count'] == keys['physical_keys'] == keys['consumed_keys'] == 0

            initial = wait(lambda: presented_shell(control, run), 'original ready Shell with both presented panels', 25)
            result['initial_shell'] = initial[0]['shell_pid']
            result['initial_ready_ns'] = initial[0]['shell_ready_ns']
            last_generation = initial[3]
            epoch = control.epoch

            def workspace_menu_instances(diagnostic):
                dock = diagnostic.get('switcher_ui', {})
                bar = diagnostic.get('top_panel', {})
                menus = {
                    'dock_desktops': dock.get('workspace_menu', {}).get('instantiated'),
                    'dock_menus': dock.get('top_menu', {}).get('instantiated'),
                    'menu_bar': bar.get('menu', {}).get('instantiated'),
                }
                assert all(value is False for value in menus.values()), menus
                return menus

            if args.expect_deferred_workspace_menus:
                result['initial_workspace_menus'] = workspace_menu_instances(initial[2])
                record('the original Shell presents both panels before creating the workspace menus')

            def application_menu_instance(diagnostic):
                menu = diagnostic['top_panel']['application_menu']
                assert menu['instantiated'] is False and not menu['opened'], menu
                return menu['instantiated']

            if args.expect_deferred_application_menu:
                result['initial_application_menu_instantiated'] = application_menu_instance(initial[2])
                record('the original Shell presents both panels before creating the application menu popup')

            def switcher_layout_absent(diagnostic):
                dock = diagnostic['switcher_ui']
                assert dock['instantiated'] is False and not dock['active'], dock
                assert all(not dock['buttons'][key]['visible'] for key in ('previous', 'next', 'confirm', 'cancel'))
                return dock['instantiated']

            def presented_switcher():
                dock = json.loads((run/'shell-state.json').read_text())['switcher_ui']
                confirm = dock['buttons']['confirm']
                if dock['active'] and dock['instantiated'] and confirm['visible'] and confirm['width'] > 0:
                    return dock['generation']
                return None

            if args.expect_deferred_switcher:
                result['initial_switcher_instantiated'] = switcher_layout_absent(initial[2])
                record('the original Shell presents both panels before creating the window switcher controls')

            def dock_hint_absent(diagnostic):
                dock = diagnostic['switcher_ui']
                assert dock['dock_name_hint_instantiated'] is False and not dock['dock_name_hint'], dock
                return dock['dock_name_hint_instantiated']

            if args.expect_deferred_dock_hint:
                result['initial_dock_hint_instantiated'] = dock_hint_absent(initial[2])
                record('the original idle Dock presents without creating a tooltip window')

            if args.direct_desktop:
                # Headless previews can warm the workspace menu 1.6s after
                # first paint. Check initial laziness before starting Chromium.
                remote = RecoveryViewer(viewer_stack, run, session, product, bundle, control, result)
                display_paths.update(display_pins.enter_context(pin_paths(x11_display_paths(remote.display))))
                send = remote.input

            def long_windows(snapshot):
                return {w['id']: w['title'] for w in snapshot['windows'] if w['pid'] == fixture.pid
                        and w['role'] == 'application' and w['mapped'] and w['buffer']}

            if args.large_snapshot:
                fixture = launch_fifo_fixture(control, session, run, send,
                    desktop_id='org.luma.SwitcherBudget.desktop', name='Budget Probe',
                    argv=[ROOT/'.local/venv/bin/python', ROOT/'tests/clients/switcher_budget.py'],
                    app_ids=['org.luma.SwitcherBudget'], environment={
                        'LUMA_SWITCHER_BUDGET_LOG': run/'long-title-windows.json',
                        'LUMA_SWITCHER_BUDGET_WINDOWS': 22})
                pids.add(fixture.pid)
                wait(lambda: len(long_windows(state())) == 22, '22 long-title fixture windows commit buffers')
                titles = long_windows(state())
                assert set(titles.values()) == {'😀' * 512}
                payload_bytes = len(json.dumps(control.state(), ensure_ascii=False, separators=(',', ':')).encode()) + 1
                assert payload_bytes > 65536
                result['large_snapshot_bytes'] = payload_bytes
                record('all long-title roots require a streamed control snapshot', windows=len(titles), payload_bytes=payload_bytes)

            def all_apps():
                found = original_windows(state(), pids)
                return found if {w['pid'] for w in found.values()} == pids else None

            expected = wait(all_apps, 'all original applications commit buffers', 25)
            initial_note = next(w for w in expected.values() if w['pid'] == session['demo_pid'])
            activate_window_menu(control, run, initial_note['id'], send)
            expected = original_windows(state(), pids)
            note = activation_target(initial_note, expected)
            result['editor_application'] = dict(before_activation=initial_note['application'],
                                                baseline=note['application'])
            result['original_windows'] = expected
            text_path = run/'input.txt'
            text = 'survives-shell-restart'
            send('type', '--clearmodifiers', text)
            wait(lambda: text_path.is_file() and text_path.read_text() == text, 'real baseline input')
            record('original Shell panels, app identities and Notes input ready', app_count=len(pids))

            def open_pointer_window_menu():
                def target():
                    view = presented_shell(control, run)
                    if view:
                        _, panels, diagnostic, _ = view
                        box = editor_dock_button(diagnostic, note)
                        if box:
                            return panels['dock'], box

                dock, box = wait(target, 'the presented Dock has a visible button for the original Notes window')
                scale = state()['outputs'][0]['scale']
                x = round(scale * (dock['x'] + box['x'] + box['width'] / 2))
                y = round(scale * (dock['y'] + box['y'] + box['height'] / 2))
                send('mousemove', x, y, 'click', 3)

                def pointer_menu_focused():
                    current = json.loads((run/'shell-state.json').read_text())
                    return any(item['visible'] and item['native_focused'] and item['opening']
                               and any(window['window'] == str(note['id']) for window in item['items'])
                               for item in current['switcher_ui']['window_menus'])

                wait(pointer_menu_focused, 'right-click opens the original Notes menu with native keyboard focus')
                assert not state()['dock_keyboard']['active']

            if args.pointer_menu_held_key:
                open_pointer_window_menu()
                send('keydown', 'Shift_L')
                held_dock_key = True
                wait(lambda: control.request('metrics')['keyboard_pressed_count'] == 1,
                     'the right-click menu receives Shift before normal dismissal')
                send('key', 'Escape')
                wait(lambda: any(w['active'] and w['id'] == note['id'] for w in state()['windows']),
                     'normal menu dismissal returns to the original editor')
                assert control.request('metrics')['keyboard_pressed_count'] == 1
                send('keyup', 'Shift_L')
                held_dock_key = False
                wait(released_system_keys, 'the real modifier release completes normal menu dismissal')
                record('normal dismissal keeps a physically held modifier until release')

            next_failure = 0
            for cycle in range(1, args.cycles + 1):
                # Stay outside the unchanged five exits per ten seconds budget.
                time.sleep(max(0, next_failure - time.monotonic()))
                previous = manifest()['shell_pid']
                replaced.append(previous)
                assert text_path.read_text() == text
                if args.direct_desktop:
                    old_points = remote.visible_panels(control, previous, last_generation)
                if args.large_snapshot and cycle == 1:
                    send('keydown', 'Super_L')
                    held_switcher = True
                    send('key', 'Tab')

                    def switcher():
                        preview = state()['switcher']
                        return preview if preview['active'] and preview['keyboard'] else None

                    preview = wait(switcher, 'the original Shell owns an active keyboard switcher')
                    selected = next(w['window'] for w in preview['entries'] if w['id'] == preview['selected'])
                    assert selected != note['id']
                    result['interrupted_switcher'] = dict(generation=preview['generation'], selected=selected)
                    if args.expect_deferred_switcher:
                        generation = wait(presented_switcher, 'a first real keyboard switcher presents its controls')
                        assert str(generation) == str(preview['generation'])
                if args.dock_held_key:
                    borrowed_surface = 'dock' if cycle % 2 else 'window_menu'
                    if borrowed_surface == 'dock':
                        send('key', 'Super_L+F6')
                    else:
                        open_window_menu(control, run, note['id'], send)
                    wait(lambda: (dock := state()['dock_keyboard'])['active']
                         and dock['return_window'] == note['id'], 'the Dock has borrowed the original Notes focus')
                if args.pointer_menu_held_key:
                    borrowed_surface = 'pointer_window_menu'
                    if args.unfocused:
                        output = state()['outputs'][0]
                        send('mousemove', output['physical_width'] - 20, round(100 * output['scale']), 'click', 1)
                        wait(lambda: not any(w['active'] for w in state()['windows']),
                             'clicking the empty desktop leaves no active window')
                    open_pointer_window_menu()
                if args.dock_held_key or args.pointer_menu_held_key:
                    send('keydown', 'Shift_L')
                    wait(lambda: control.request('metrics')['keyboard_pressed_count'] == 1,
                         'the actual keyboard seat holds Shift in the Dock')
                    held_dock_key = True
                fd = os.pidfd_open(previous)
                try:
                    failed_ns = time.monotonic_ns()
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                finally:
                    os.close(fd)
                next_failure = failed_ns/1e9 + 2.1
                if args.direct_desktop and not args.dock_startup:
                    removed_ns = remote.observe_removal(old_points)
                early = None
                if args.dock_startup:
                    pending = wait(lambda: view if (view := manifest())['shell_pid'] != previous
                                   and view['shell_status'] == 'restarting' else None, 'replacement PID before readiness', 4)
                    pid = pending['shell_pid']
                    pause_shell(pid)
                    try:
                        if args.direct_desktop:
                            removed_ns = remote.observe_removal(old_points)
                        stale = json.loads((run/'shell-state.json').read_text())
                        assert stale['application_service_ready'] and not stale.get('content_open', {}).get('request')
                        assert any(w['pid'] == previous and w['shell_panel'] == 'dock'
                                   for w in stale['state']['windows'])
                        assert not any(w['pid'] == pid and w['shell_panel'] == 'dock' and w['buffer']
                                       for w in state()['windows'])
                        assert presented_shell(control, run, previous=previous) is None
                        before = state()['dock_keyboard']
                        assert not before['active']
                        early = dict(pid=pid, sent_ns=time.monotonic_ns(), old_snapshot_ready=True,
                                     generation=before['generation'])
                        send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
                        suffix = '-before-ready'
                        send('type', '--clearmodifiers', '--', suffix)
                        text += suffix
                        wait(lambda: text_path.read_text() == text, 'ordered input reaches the original editor', 3)
                        assert state()['dock_keyboard'] == before
                    finally:
                        send_owned(pid, signal.SIGCONT)
                attempts = None
                if args.startup_trace:
                    attempts = result.setdefault('presentation_attempts_ns', {})[cycle] = []
                details, roots, ui, shell_generation = wait(
                    lambda: presented_shell(control, run, previous=previous, attempts=attempts),
                    f'generation {cycle} authenticated and presented', 5)
                if args.installed_bundle:
                    assert Path('/proc', str(details['shell_pid']), 'cwd').resolve(strict=True) == product
                panels_checked_ns = time.monotonic_ns()
                exit_record = details['shell_last_exit']
                assert exit_record['pid'] == previous and exit_record['exit_code'] == -signal.SIGKILL
                assert exit_record['generation'] == cycle - 1
                assert failed_ns <= exit_record['detected_ns'] <= details['shell_ready_ns']
                assert details['shell_restarts'] == cycle
                assert shell_generation > last_generation
                last_generation = shell_generation
                dock, menu = roots['dock'], roots['menu_bar']
                header, (cx, cy) = panel_points(roots, ui)

                def painted():
                    image = capture(session['display'], session['xauthority'], None, session['host_window'])
                    rows = [[image.getpixel((x, cy + offset))[:3] for x in range(cx - 13, cx + 14)]
                            for offset in (-12, 0, 12)]
                    pixel = image.getpixel(header)[:3]
                    if pixel != tuple(bytes.fromhex(palette['header'][1:])):
                        return None
                    colors = panel_colors(pixel, rows)
                    return (colors, image) if colors else None

                if args.direct_desktop:
                    pixels = remote.replacement_pixels(control, previous, shell_generation, roots, ui)
                else:
                    pixels, image = wait(painted, 'both replacement panels paint their expected colors', 3)
                painted_ns = time.monotonic_ns()
                duration = (painted_ns - exit_record['detected_ns']) / 1e9
                result['cycles'].append(dict(cycle=cycle, old_pid=previous, pid=details['shell_pid'],
                    shell_generation=shell_generation, fault_sent_ns=failed_ns, detected_ns=exit_record['detected_ns'],
                    started_ns=details['shell_started_ns'],
                    ready_ns=details['shell_ready_ns'], panels_checked_ns=panels_checked_ns,
                    pixels_ns=painted_ns, detected_to_pixels_seconds=duration,
                    dock=dock['id'], menu_bar=menu['id'], pixels=pixels))
                if args.direct_desktop:
                    assert failed_ns <= removed_ns <= panels_checked_ns <= painted_ns
                    result['cycles'][-1]['viewer_removed_ns'] = removed_ns
                    remote.check(control)
                if args.startup_trace:
                    result['cycles'][-1].update(startup_timings(
                        run/f"shell-{details['shell_restarts']}.log", details['shell_started_ns']),
                        host_loadavg=os.getloadavg())
                if args.expect_deferred_workspace_menus:
                    result['cycles'][-1]['workspace_menus'] = workspace_menu_instances(ui)
                if args.expect_deferred_application_menu:
                    result['cycles'][-1]['application_menu_instantiated'] = application_menu_instance(ui)
                if args.expect_deferred_switcher:
                    result['cycles'][-1]['switcher_instantiated'] = switcher_layout_absent(ui)
                if args.expect_deferred_dock_hint:
                    result['cycles'][-1]['dock_hint_instantiated'] = dock_hint_absent(ui)
                if early is None and duration >= 2:
                    print(f'Recovery {cycle} exceeded the 2 second budget ({duration:.4f} s)', flush=True)
                    if args.direct_desktop:
                        remote.canvas.screenshot(path=run/'over-budget.png')
                    else:
                        image.save(run/'over-budget.png')
                assert control.epoch == epoch and original_windows(state(), pids) == expected
                if args.large_snapshot:
                    assert long_windows(ui['state']) == titles
                if early is not None:
                    assert early['pid'] == details['shell_pid']
                    assert early['sent_ns'] < details['shell_ready_ns']
                    assert not state()['dock_keyboard']['active']
                    assert state()['dock_keyboard']['generation'] == early['generation']
                    entry = activate_window_menu(control, run, note['id'], send)
                    result['cycles'][-1]['early_input'] = dict(**early, ready_ns=details['shell_ready_ns'],
                                                              first_fresh_entry=entry)
                    record('a stale directory snapshot can precede the replacement Dock; only a fresh shortcut enters it')
                if held_switcher:
                    send('keyup', 'Super_L')
                    held_switcher = False

                    wait(released_system_keys, 'original Super release has drained')
                    renewed = state()
                    assert not renewed['switcher']['active']
                    assert next(w['id'] for w in renewed['windows'] if w['active']) == note['id']
                    record('releasing the old Super after replacement keeps focus on the original Notes')
                    if args.expect_deferred_switcher:
                        send('keydown', 'Super_L', 'key', 'Tab')
                        held_switcher = True
                        generation = wait(presented_switcher, 'a fresh switcher presents controls after Shell replacement')
                        assert str(generation) != str(result['interrupted_switcher']['generation'])
                        send('key', 'Escape', 'keyup', 'Super_L')
                        held_switcher = False
                        wait(released_system_keys, 'the new switcher drains its real keys')
                        assert not state()['switcher']['active']
                        assert next(w['id'] for w in state()['windows'] if w['active']) == note['id']
                        record('the replacement creates a fresh switcher on demand and cancels to the original Notes')
                if held_dock_key:
                    metrics = control.request('metrics')
                    active = next((w['id'] for w in state()['windows'] if w['active']), None)
                    expected_focus = None if args.unfocused else note['id']
                    observation = dict(pressed=metrics['keyboard_pressed_count'], system_keys=metrics['system_keys'],
                                       active_window=active, original_window=note['id'], expected_focus=expected_focus,
                                       surface=borrowed_surface)
                    result['cycles'][-1]['dock_held_key'] = observation
                    assert not state()['dock_keyboard']['active'] and active == expected_focus, observation
                    assert observation['pressed'] == 0, observation
                    assert metrics['system_keys']['physical_keys'] == metrics['system_keys']['consumed_keys'] == 1, observation
                    send('keyup', 'Shift_L')
                    held_dock_key = False
                    wait(released_system_keys, 'the old physical Shift release is consumed')
                    assert text_path.read_text() == text
                    if args.unfocused:
                        assert not any(w['active'] for w in state()['windows'])
                        activate_window_menu(control, run, note['id'], send)
                        record('Shell replacement leaves the desktop unfocused and fresh activation resumes the editor')
                    else:
                        record('Shell replacement returns to the original editor without the old Dock modifier')
                assert text_path.read_text() == text
                suffix = str(cycle % 10)
                send('type', '--clearmodifiers', suffix)
                text += suffix
                wait(lambda: text_path.read_text() == text, 'real application input after Shell replacement')
                if remote:
                    active = control.request('remote_input_status')['remote_input']
                    assert active['phase'] == 'active' and active['browser_lease'] == remote.lease
                if cycle % 10 == 0 or cycle == args.cycles:
                    print(f'Recovered {cycle}/{args.cycles}', flush=True)

            record('all original application windows and real editor input survive every Shell replacement')
            for item in expected.values():
                activate_window_menu(control, run, item['id'], send)
            activate_window_menu(control, run, note['id'], send)
            send('type', '--clearmodifiers', '--', '-still-editable')
            wait(lambda: text_path.read_text() == text + '-still-editable', 'same Notes resumes after real Dock activation')
            record('replacement Dock can activate every original application')
            if args.large_snapshot:
                teardown_error = re.compile(
                    r"Shell\.qml:\d+: TypeError: Property 'cancel(?:Activation|State)'.*is not a function")
                broken_menus = [log.name for log in sorted(run.glob('shell*.log'))
                                if teardown_error.search(log.read_text())]
                assert not broken_menus, broken_menus
                record('Dock menu teardown finishes without calling retired delegate methods')

            reply = control.request('activate', window=note['id'], epoch='previous-session')
            assert reply.get('reason') == 'stale_epoch', reply
            with socket.socket(socket.AF_UNIX) as invalid:
                invalid.settimeout(3)
                invalid.connect(str(Path(session['runtime'])/'control.sock'))
                invalid.sendall(b'{"command":"hello","version":1,"token":"invalid"}\n')
                assert invalid.recv(1) == b''
            record('stale epoch and invalid token remain rejected')
            if not args.dock_startup:
                durations = sorted(c['detected_to_pixels_seconds'] for c in result['cycles'])
                result['over_budget_cycles'] = [c['cycle'] for c in result['cycles'] if c['detected_to_pixels_seconds'] >= 2]
                result.update(maximum_seconds=max(durations), median_seconds=statistics.median(durations),
                              p95_seconds=durations[math.ceil(len(durations)*.95) - 1],
                              p99_seconds=durations[math.ceil(len(durations)*.99) - 1])
            send('mousemove', 1200, 100, 'click', 1)
            wait(lambda: (control.request('metrics')['pointer_window'] is None
                          and not any(w['active'] for w in state()['windows'])),
                 'the pointer and focus have reached the empty desktop')
            time.sleep(.3)
            result['idle_scene_samples'] = []
            idle = measure_idle_scene(control, run, result['idle_scene_samples'],
                                      require_clock_rollover=args.idle_at_clock_rollover)
            record('idle scene does not redraw continuously', **idle)
            if args.direct_desktop:
                remote.canvas.screenshot(path=run/'recovered.png')
            if remote:
                result['remote_terminal'] = remote.close(control)
            if not args.direct_desktop:
                capture(session['display'], session['xauthority'], run/'recovered.png', session['host_window'])
        result['passed'] = not result.get('over_budget_cycles')
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
    finally:
        if held_switcher:
            try:
                send('keyup', 'Super_L')
            except Exception as error:  # Even a closed viewing browser must not strand the session.
                result['input_cleanup_error'] = str(error)
        if held_dock_key:
            try:
                send('keyup', 'Shift_L')
            except Exception as error:
                result['input_cleanup_error'] = str(error)
        if args.direct_desktop:
            try:
                viewer_stack.close()
            except Exception as error:
                result.update(passed=False, viewer_cleanup_error=str(error))
        elif remote and remote.socket:
            remote.socket.close()
        if fixture:
            fixture.close()
        if process.poll() is None:
            if session:
                os.kill(session['session_pid'], signal.SIGTERM)
            else:
                os.killpg(process.pid, signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=20)
        run.mkdir(parents=True, exist_ok=True)
        (run/'launcher.log').write_bytes(stdout + stderr)
        result['cleanup'] = False
        if session:
            latest = manifest()
            owned = replaced + [latest['shell_pid']]
            if xvfb := latest.get('host_keyboard', {}).get('xvfb_pid'):
                owned.append(xvfb)
            owned += [pid for field, pid in session.items() if field.endswith('_pid') and type(pid) is int]
            owned += session.get('remote_pids', [])
            if fixture:
                owned.append(fixture.pid)
            count = sum(bool(session[key]) for key in ('display', 'xwayland_display'))
            if args.direct_desktop and remote:
                count += 1
                owned.extend(remote.pids)
            retired, result['display_paths'] = display_retired(display_paths, count=count)
            result['cleanup'] = (process.returncode == 0 and not Path(session['runtime']).exists()
                                 and all(not Path('/proc', str(pid)).exists() for pid in owned) and retired)
        display_pins.close()
        result['sources_unchanged'] = all(digest(source_files[name]) == sha for name, sha in hashes.items())
        if bundle:
            try:
                result['sealed_after_run'] = releases.validate(name) == (product, bundle)
            except (OSError, ValueError) as error:
                result.update(sealed_after_run=False, seal_error=str(error))
        result['reference_display_unchanged'] = tuple(map(path_identity, reference)) == reference_before
        result['passed'] = (result.get('passed', False) and result['cleanup'] and result['sources_unchanged']
                            and result['reference_display_unchanged'] and result.get('sealed_after_run', True))
        (run/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(run, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
