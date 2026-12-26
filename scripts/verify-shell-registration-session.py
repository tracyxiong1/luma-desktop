#!/usr/bin/env python3
"""Real private Qt Shell recovery after a busy control registration.

Six inner socket checks, two worker lifecycle checks, and three native GUI
checks exercise registration ownership. This is not the delayed remote lease
command fix, an IME check, or GPU/performance acceptance.
"""
import argparse
import difflib
import importlib.util
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import time
import traceback

from capture import capture
from control_client import ControlClient

ROOT = Path(__file__).resolve().parents[1]


def module(name, path):
    specification = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(value)
    return value


HELPER = module('registration_session_helpers', ROOT / 'scripts/verify-remote-input-integration.py')
INPUT = module('registration_session_input', ROOT / 'scripts/verify-remote-input.py')


def sources():
    values = HELPER.source_hashes()
    for name in ('scripts/verify-shell-registration-session.py', 'scripts/verify-shell-registration.py',
                 'scripts/verify-remote-input.py', 'tests/clients/shell_registration_worker.py'):
        values[name] = HELPER.digest(ROOT / name)
    return values


def read(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--expected-compositor-sha256', required=True)
    parser.add_argument('--output-dir', type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r'[0-9a-f]{64}', args.expected_compositor_sha256):
        parser.error('Expected compositor SHA-256 must be 64 lowercase hexadecimal characters')
    case = (args.output_dir or ROOT / '.local/verification' /
            f'shell-registration-session-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}').resolve()
    case.mkdir(parents=True, mode=0o700, exist_ok=False)
    run = case / 'session'
    result = dict(scope=__doc__, command=[sys.executable, *sys.argv], checks=[], stages=[], passed=False,
                  source_sha256=sources(), reference_before={str(pid): HELPER.identity(pid) for pid in (4011, 4870)},
                  remote_validation=False, ime_validation=False, gpu_validation=False)
    original = (ROOT / 'scripts/run-session.py').read_text()
    fixture = original.replace('ROOT = Path(__file__).resolve().parents[1]', f'ROOT = Path({str(ROOT)!r})')
    original_command = '[str(ROOT / ".local/venv/bin/python"), "shell/launch.py"],'
    worker_command = ('[str(ROOT / ".local/venv/bin/python"), '
                      'str(ROOT / "tests/clients/shell_registration_worker.py"), '
                      '"--expected-compositor-sha256", ' + repr(args.expected_compositor_sha256) + '],')
    # Initial start and replacement both use launch_shell.
    assert original.count(original_command) == 1
    assert original.count('ROOT = Path(__file__).resolve().parents[1]') == 1
    fixture = fixture.replace(original_command, worker_command)
    launcher = case / 'run-session-fixture.py'
    launcher.write_text(fixture)
    (case / 'launcher-original.py').write_text(original)
    (case / 'launcher-routing.diff').write_text(''.join(difflib.unified_diff(
        original.splitlines(True), fixture.splitlines(True), fromfile='scripts/run-session.py',
        tofile='run-session-fixture.py')))
    for source, destination in ((Path(__file__), 'verification-script.py'),
                                (ROOT / 'tests/clients/shell_registration_worker.py', 'worker-source.py'),
                                (ROOT / 'scripts/verify-shell-registration.py', 'inner-source.py')):
        (case / destination).write_bytes(source.read_bytes())
    result['fixture_sha256'] = {name: HELPER.digest(case / name) for name in (
        'run-session-fixture.py', 'launcher-original.py', 'launcher-routing.diff',
        'verification-script.py', 'worker-source.py', 'inner-source.py')}
    process = session = control = input_device = host = None
    owned, pidfds = {}, {}
    display_paths = []
    immutable = {str(ROOT / 'target/debug/luma-compositor'): args.expected_compositor_sha256}
    current_stage = 'session startup'

    def save():
        (case / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')

    def event(name, **details):
        with (case / 'operations.jsonl').open('a') as log:
            log.write(json.dumps(dict(event=name, monotonic_ns=time.monotonic_ns(), **details), ensure_ascii=False) + '\n')

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        save()
        print(name, flush=True)

    def remember(pid, reason):
        if pid in pidfds:
            return
        assert pid not in (4011, 4870)
        before = HELPER.identity(pid)
        if before is None:
            return
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            return
        after = HELPER.identity(pid)
        if after is None or before['start_ticks'] != after['start_ticks']:
            os.close(fd)
            return
        try:
            command = Path(f'/proc/{pid}/cmdline').read_bytes().decode(errors='replace').rstrip('\0').split('\0')
        except FileNotFoundError:
            os.close(fd)
            return
        pidfds[pid] = fd
        owned[pid] = dict(after, command=command, ownership=reason)

    def gather(pid):
        remember(pid, 'descendant of this private session')
        try:
            children = Path(f'/proc/{pid}/task/{pid}/children').read_text().split()
        except FileNotFoundError:
            return
        for child in children:
            gather(int(child))

    def gather_private():
        if process:
            gather(process.pid)
        if session is None:
            return
        expected = ('XDG_RUNTIME_DIR=' + session['runtime']).encode()
        for proc in Path('/proc').iterdir():
            if not proc.name.isdigit():
                continue
            try:
                matches = expected in (proc / 'environ').read_bytes().split(b'\0')
            except (FileNotFoundError, PermissionError, ProcessLookupError):
                continue
            if matches:
                remember(int(proc.name), 'exact private XDG_RUNTIME_DIR')

    def signal_owned(pid, value):
        assert pid in pidfds and pid not in (4011, 4870)
        event('owned_signal', pid=pid, signal=int(value), identity=HELPER.identity(pid))
        try:
            signal.pidfd_send_signal(pidfds[pid], value)
        except ProcessLookupError:
            pass

    try:
        assert HELPER.digest(ROOT / 'target/debug/luma-compositor') == args.expected_compositor_sha256
        assert all(value for value in result['reference_before'].values())
        environment = dict(os.environ)
        for name in list(environment):
            if name.startswith(('DBUS_', 'AT_SPI_', 'LUMA_')) or name in ('DISPLAY', 'XAUTHORITY', 'WAYLAND_DISPLAY', 'SESSION_MANAGER'):
                environment.pop(name, None)
        environment.update(WAYLAND_DEBUG='server', PYTHONPATH=str(ROOT / 'scripts'))
        command = ['bash', '-c', 'source scripts/env.sh\nexec dbus-run-session -- /usr/bin/python3 "$1" --with-demo --with-gtk --output-dir "$2"',
                   'luma-shell-registration-session', str(launcher), str(run)]
        result['session_command'] = command
        with (case / 'supervisor.log').open('wb') as log:
            process = subprocess.Popen(command, cwd=ROOT, env=environment, stdout=log, stderr=log, start_new_session=True)

        def ready():
            if process.poll() is not None:
                raise RuntimeError('Private session exited before its manifest; see supervisor.log')
            return (run / 'session.json').exists()

        HELPER.wait(ready, 'private session manifest', 45)
        session = read(run / 'session.json')
        result['session'] = session
        assert session['display'] != ':1' and session['remote'] is None and session['remote_input_source'] is None
        gather_private()
        for path in ('/tmp/.X11-unix/X' + session['display'][1:], '/tmp/.X' + session['display'][1:] + '-lock'):
            display_paths.append(Path(path))
        result['actual_core'] = dict(pid=session['compositor_pid'], identity=HELPER.identity(session['compositor_pid']),
                                    executable=os.readlink(f'/proc/{session["compositor_pid"]}/exe'),
                                    sha256=HELPER.digest(f'/proc/{session["compositor_pid"]}/exe'))
        assert result['actual_core']['sha256'] == args.expected_compositor_sha256 == session['compositor_build']['sha256']
        control = ControlClient(session['runtime'])

        def worker_ready():
            value = read(run / 'shell-registration-worker.json')
            if value.get('phase') == 'failed':
                raise RuntimeError('Worker failed; see shell-registration-worker.json: ' + value.get('error', 'unknown failure'))
            return value if value.get('ready') else None

        current_stage = 'real Shell rejection and automatic reconnect'
        worker = HELPER.wait(worker_ready, 'real Shell automatic registration recovery', 45)
        result['worker_running'] = worker
        assert worker['worker_pid'] == session['shell_pid'] and worker['child_pid'] != session['shell_pid']
        shell_pid = worker['child_pid']
        gather_private()
        inner_path = run / 'shell-registration-inner.json'
        inner = read(inner_path)
        result['inner_result'] = dict(path=str(inner_path), sha256=HELPER.digest(inner_path), passed=inner['passed'], checks=len(inner['checks']))
        assert inner['passed'] and len(inner['checks']) == 6 and len(worker['checks']) == 2
        assert inner['core']['actual_sha256'] == args.expected_compositor_sha256
        for group, checks in (('inner protocol', inner['checks']), ('real Shell worker', worker['checks'])):
            for check in checks:
                assert check['passed']
                record(check['name'], evidence_group=group, evidence={key: value for key, value in check.items() if key not in ('name', 'passed')})
        result['actual_qt'] = {str(pid): HELPER.mapped_libraries(pid, r'/libQt6WaylandClient\.so')
                               for pid in (shell_pid, session['demo_pid'])}
        for paths in result['actual_qt'].values():
            assert paths and all(value == session['qt_build']['library_sha256'] for value in paths.values())
            immutable.update(paths)
        result['artifact_sha256'] = dict(immutable)
        input_device = INPUT.Input(session['display'], session['xauthority'], event)
        host = HELPER.HostState(session['display'], session['xauthority'])
        input_device.focus(session['host_window'])
        state = lambda: control.state()['state']
        clients = lambda: {'qt': read(run / 'qt-ime.json'), 'gtk': read(run / 'gtk-state.json')}

        def window(kind):
            pid = session['demo_pid' if kind == 'qt' else 'gtk_pid']
            return next((value for value in state()['windows'] if value['pid'] == pid and value['mapped'] and value['buffer']), None)

        def shell_window():
            return next((value for value in state()['windows'] if value['pid'] == shell_pid and value['role'] == 'shell'
                         and value['mapped'] and value['buffer'] and value['visible']), None)

        def neutral():
            metrics = control.request('metrics')
            keys = ('keyboard_pressed_count', 'keyboard_forwarded_pressed_count', 'pointer_buttons_pressed', 'pointer_internal_pressed_count')
            return metrics if not any(metrics[key] for key in keys) and not metrics['pointer_grabbed'] else None

        def snapshot(name):
            value = dict(name=name, monotonic_ns=time.monotonic_ns(), state=state(), metrics=control.request('metrics'),
                         clients=clients(), host=host.read())
            assert value['metrics']['shell_registration'] == worker['new_registration']
            result['stages'].append(value)
            save()
            return value

        def click_editor(kind):
            target = window(kind)
            reply = control.request('activate', window=target['id'])
            event('setup_activate', kind=kind, reply=reply)
            assert reply['status'] == 'accepted'
            HELPER.wait(lambda: window(kind)['active'], kind + ' active')
            if kind == 'gtk':
                box = read(run / 'gtk-geometry.json')['entry']
                x = target['x'] - target['geometry_offset']['x'] + box[0] + box[2] / 2
                y = target['y'] - target['geometry_offset']['y'] + box[1] + box[3] / 2
            else:
                x, y = target['x'] + 100, target['y'] + 180
            scale = state()['outputs'][0]['scale']
            input_device.motion(round(x * scale), round(y * scale))
            input_device.button()
            if kind == 'qt':
                HELPER.wait(lambda: clients()['qt'].get('focused'), 'actual Notes editor focus')

        def text(kind, addition):
            before = clients()[kind]['text']
            input_device.key('Control_L', True)
            input_device.key('End')
            input_device.key('Control_L', False)
            for char in addition:
                input_device.key(char)
            HELPER.wait(lambda: clients()[kind]['text'] == before + addition, kind + ' actual text ' + addition)
            HELPER.wait(neutral, 'seat returns to released keys and buttons')

        def dock_button(kind):
            target = window(kind)
            model = state()
            application = next((app for app in model['applications'] if target['id'] in app['mapped_window_ids']), None)
            if application is None:
                return None
            diagnostic = read(run / 'shell-state.json')
            ui = diagnostic.get('switcher_ui', {})
            entry = next((row for row in ui.get('dock_buttons', []) if row['application'] == application['id']), None)
            if not entry or ui.get('active') or entry['window_count'] != 1:
                return None
            rect, area = entry['geometry'], ui.get('dock_area', {})
            if not all(value.get('visible') and value.get('enabled') for value in (rect, area)):
                return None
            left, right = max(rect['x'], area['x']), min(rect['x'] + rect['width'], area['x'] + area['width'])
            if right <= left:
                return None
            return dict(application=application, rectangle=rect, visible_x=[left, right],
                        diagnostic_revision=diagnostic['revision'], shell=shell_window())

        def click_dock(kind):
            geometry = HELPER.wait(lambda: dock_button(kind), 'actual presented ' + kind + ' Dock geometry')
            shell, rect = geometry['shell'], geometry['rectangle']
            scale = state()['outputs'][0]['scale']
            x = (shell['x'] + sum(geometry['visible_x']) / 2) * scale
            y = (shell['y'] + rect['y'] + rect['height'] / 2) * scale
            event('real_dock_click', kind=kind, point=[x, y], geometry=geometry)
            input_device.motion(round(x), round(y))
            input_device.button()
            HELPER.wait(lambda: window(kind)['active'], 'real Dock activates ' + kind)
            if kind == 'qt':
                HELPER.wait(lambda: clients()['qt'].get('focused'), 'Dock restores Notes editor focus')

        current_stage = 'native client editing and real Dock use'
        HELPER.wait(lambda: window('qt') and window('gtk') and shell_window() and (run / 'gtk-geometry.json').exists(), 'native clients and recovered Shell')
        HELPER.wait(lambda: dock_button('qt') and dock_button('gtk'), 'presented Dock has both registered applications')
        click_editor('qt')
        text('qt', 'n')
        click_editor('gtk')
        text('gtk', 'g')
        record('recovered Shell coexists with real Notes and GTK editing', evidence_group='native GUI', snapshot=snapshot('initial-text'))
        click_dock('qt')
        text('qt', 'x')
        assert clients()['qt']['text'] == 'nx' and clients()['gtk']['text'] == 'g'
        record('actual Notes Dock click restores its editor and preserves GTK content', evidence_group='native GUI', snapshot=snapshot('notes-after-dock'))
        click_dock('gtk')
        text('gtk', 'y')
        assert clients()['gtk']['text'] == 'gy' and clients()['qt']['text'] == 'nx'
        record('actual GTK Dock click restores its editor and preserves Notes content', evidence_group='native GUI', snapshot=snapshot('gtk-after-dock'))
        frames = control.request('metrics')['rendered_frames']
        input_device.motion(0, 0)
        HELPER.wait(lambda: control.request('metrics')['rendered_frames'] > frames, 'compositor presents before evidence capture')
        capture(session['display'], session['xauthority'], case / 'recovered-shell.png', session['host_window'])
        result['screenshot'] = dict(path='recovered-shell.png', sha256=HELPER.digest(case / 'recovered-shell.png'))
        latest = read(run / 'session.json')
        assert latest['shell_pid'] == session['shell_pid'] and latest['shell_restarts'] == 0
        assert HELPER.identity(shell_pid)['start_ticks'] == worker['child_identity']['start_ticks']
        assert control.request('metrics')['shell_registration'] == worker['new_registration']
        result['passed'] = True
    except BaseException:
        result.update(passed=False, failed_stage=current_stage, error=traceback.format_exc())
        print(result['error'], flush=True)
    finally:
        if input_device:
            input_device.close()
        if host:
            host.close()
        if control:
            control.close()
        gather_private()
        if process and process.poll() is None:
            supervisor_pid = session['session_pid'] if session else next((pid for pid, value in owned.items()
                if str(launcher) in value['command']), None)
            if supervisor_pid is not None:
                result['shutdown_signal_pid'] = supervisor_pid
                signal_owned(supervisor_pid, signal.SIGTERM)
            else:
                result['missing_supervisor_identity'] = True
                signal_owned(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                result['supervisor_forced'] = True
                signal_owned(process.pid, signal.SIGKILL)
                process.wait(timeout=3)
        forced = []
        for pid, fd in pidfds.items():
            if not select.select([fd], [], [], 0)[0]:
                forced.append(pid)
                signal_owned(pid, signal.SIGTERM)
        deadline = time.monotonic() + 3
        while any(not select.select([fd], [], [], 0)[0] for fd in pidfds.values()) and time.monotonic() < deadline:
            time.sleep(.02)
        for pid, fd in pidfds.items():
            if not select.select([fd], [], [], 0)[0]:
                signal_owned(pid, signal.SIGKILL)
                select.select([fd], [], [], 2)
        remaining = [pid for pid, fd in pidfds.items() if not select.select([fd], [], [], 0)[0]]
        for fd in pidfds.values():
            os.close(fd)
        result['owned_processes'] = list(owned.values())
        result['worker_final'] = read(run / 'shell-registration-worker.json')
        result['cleanup'] = dict(supervisor_exit=process.returncode if process else None,
                                 forced_processes=forced, remaining_processes=remaining,
                                 runtime_removed=bool(session and not Path(session['runtime']).exists()),
                                 display_paths_removed=bool(display_paths and all(not path.exists() for path in display_paths)))
        result['source_sha256_end'] = sources()
        result['sources_unchanged'] = result['source_sha256'] == result['source_sha256_end']
        result['fixture_unchanged'] = all(HELPER.digest(case / name) == value for name, value in result['fixture_sha256'].items())
        result['artifact_sha256_end'] = {path: HELPER.digest(path) if Path(path).is_file() else None for path in immutable}
        result['artifacts_unchanged'] = immutable == result['artifact_sha256_end']
        result['reference_after'] = {str(pid): HELPER.identity(pid) for pid in (4011, 4870)}
        result['reference_unchanged'] = all(value and result['reference_after'][pid] and
            value['start_ticks'] == result['reference_after'][pid]['start_ticks'] for pid, value in result['reference_before'].items())
        result['passed'] = bool(result['passed'] and len(result['checks']) == 11 and result['worker_final'].get('passed') and
            result['sources_unchanged'] and result['fixture_unchanged'] and result['artifacts_unchanged'] and result['reference_unchanged'] and
            not forced and not remaining and not result.get('supervisor_forced') and not result.get('missing_supervisor_identity') and
            result['cleanup']['supervisor_exit'] == 0 and result['cleanup']['runtime_removed'] and result['cleanup']['display_paths_removed'])
        save()
        print(json.dumps(dict(result=str(case / 'result.json'), passed=result['passed'], checks=len(result['checks']),
                              worker_passed=result['worker_final'].get('passed'), cleanup=result['cleanup']), indent=2))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
