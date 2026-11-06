#!/usr/bin/env python3
"""Verify an ordinary-size control model remains usable with large W09 labels.

The old implementation closes subscribers when the switcher pushes a valid
baseline snapshot over 64 KiB. Fixed implementations must retain the selected
entry, publish truncated=true within their total budget, and preserve focus on
preview/cancel. The fixture owns 18 roots with 512 four-byte-character titles.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time
import traceback

from application_model import SessionApplications, install_fixture_entry, process_start
from capture import capture
from control_client import ControlClient
from qt_runtime import prepare
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def source_hashes():
    paths = [Path(__file__).resolve(), ROOT/'Cargo.toml', ROOT/'Cargo.lock',
             ROOT/'tests/clients/switcher_budget.py', ROOT/'scripts/qt_runtime.py',
             ROOT/'scripts/run-session.py', ROOT/'scripts/run-session.sh', ROOT/'scripts/env.sh',
             ROOT/'scripts/application_model.py', ROOT/'scripts/application_process.py',
             ROOT/'scripts/application_service.py', ROOT/'scripts/desktop_catalog.py',
             ROOT/'scripts/control_client.py', ROOT/'scripts/validation.py', ROOT/'scripts/capture.py',
             ROOT/'shell/main.py', ROOT/'shell/Shell.qml', ROOT/'dependencies/smithay/source.json',
             *sorted((ROOT/'dependencies/smithay').glob('*.patch')),
             *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    return {str(path.relative_to(ROOT)): digest(path) for path in paths}


def path_identity(path):
    try:
        stat = path.stat()
        return [stat.st_dev, stat.st_ino, stat.st_uid]
    except FileNotFoundError:
        return None


class Subscriber:
    """Keep exact wire lengths, including the newline; no GUI test adapter."""
    def __init__(self, runtime):
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.settimeout(3)
        self.socket.connect(str(Path(runtime)/'control.sock'))
        self.buffer = bytearray()
        self.messages = []
        self.eof = False
        token = (Path(runtime)/'control.token').read_text()
        self.send(dict(command='hello', id=1, version=1, token=token))
        hello = self.reply(1)
        assert hello['status'] == 'accepted'
        self.send(dict(command='subscribe', id=2, epoch=hello['epoch']))
        assert self.reply(2)['status'] == 'accepted'
        self.socket.settimeout(.1)

    def send(self, value):
        self.socket.sendall((json.dumps(value)+'\n').encode())

    def collect(self):
        try:
            data = self.socket.recv(65536)
        except socket.timeout:
            return
        if not data:
            self.eof = True
            return
        self.buffer.extend(data)
        assert len(self.buffer) <= 131072, 'Unexpected oversized wire buffering'
        while b'\n' in self.buffer:
            end = self.buffer.index(b'\n')
            line = bytes(self.buffer[:end+1]); del self.buffer[:end+1]
            self.messages.append(dict(bytes=len(line), value=json.loads(line)))

    def reply(self, identity):
        deadline = time.monotonic()+3
        while time.monotonic() < deadline:
            for message in self.messages:
                value = message['value']
                if value.get('event') == 'reply' and value.get('id') == identity:
                    return value
            if self.eof:
                raise RuntimeError('Subscriber closed before reply')
            self.collect()
        raise TimeoutError('Subscriber reply')

    def close(self):
        self.socket.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--expected-compositor-sha256')
    args = parser.parse_args()
    run = (args.output_dir or ROOT/'.local/verification'/
           f'switcher-budget-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}').resolve()
    if run.exists():
        raise FileExistsError(run)
    result = dict(scope='18 native roots; exact wire snapshot budget before and during W09',
                  source_sha256=source_hashes(), checks=[], gpu_validation=False)
    references = {str(pid): process_start(pid) for pid in (4011, 4870)}
    process = fixture = session = control = subscriber = None
    supervisor_fd = None
    display_paths = {}
    held = set()
    current_check = 'private session startup'

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        (run/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
        print(name, flush=True)

    try:
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--output-dir', str(run)],
                                   cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError('Session exited before readiness')
            return (run/'session.json').exists()
        wait(ready, 'budget private session', 40)
        session = read_json(run/'session.json')
        assert session['display'] != ':1'
        supervisor_fd = os.pidfd_open(session['session_pid'])
        result.update(compositor_build=session['compositor_build'], qt_build=session['qt_build'],
                      running_compositor_sha256=digest(Path('/proc', str(session['compositor_pid']), 'exe')))
        assert result['running_compositor_sha256'] == session['compositor_build']['sha256']
        if args.expected_compositor_sha256:
            assert result['running_compositor_sha256'] == args.expected_compositor_sha256
        number = session['display'].split(':', 1)[1].split('.', 1)[0]
        for path in (Path('/tmp/.X11-unix', 'X'+number), Path('/tmp', '.X'+number+'-lock')):
            if (identity := path_identity(path)) is not None:
                display_paths[path] = identity
        (run/'verification-script.py').write_bytes(Path(__file__).read_bytes())
        (run/'fixture-source.py').write_bytes((ROOT/'tests/clients/switcher_budget.py').read_bytes())
        environment, _ = prepare(os.environ, 'luma')
        environment.update(XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'],
                           DBUS_SESSION_BUS_ADDRESS=session['dbus_address'], XDG_CONFIG_HOME=str(run/'fixture-config'),
                           XDG_CACHE_HOME=str(run/'fixture-cache'), QT_QPA_PLATFORM='wayland', QT_QUICK_BACKEND='software',
                           QT_WAYLAND_DISABLE_WINDOWDECORATION='1', LUMA_SWITCHER_BUDGET_LOG=str(run/'fixture.json'))
        for key in ('DISPLAY', 'LUMA_CONTROL_TOKEN', 'QT_IM_MODULE', 'XMODIFIERS'):
            environment.pop(key, None)
        command = [str(ROOT/'.local/venv/bin/python'), str(ROOT/'tests/clients/switcher_budget.py')]
        with (run/'fixture.log').open('wb') as log:
            fixture = subprocess.Popen(command, cwd=ROOT, env=environment, stdout=log, stderr=log, start_new_session=True)
        result['fixture_pid'] = fixture.pid
        control = ControlClient(session['runtime'])

        def state():
            return control.state()['state']

        def windows():
            return [w for w in state()['windows'] if w['pid'] == fixture.pid and w['mapped'] and w['buffer']]

        def ev(*values):
            with (run/'input.jsonl').open('a') as log:
                log.write(json.dumps(dict(time_ns=time.monotonic_ns(), args=list(values)))+'\n')
            subprocess.run(['xdotool', *map(str, values)], check=True, capture_output=True, timeout=5,
                           env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))

        wait(lambda: len(windows()) == 18, '18 mapped long-title native roots', 20)
        assert all(w['title'] == '😀'*512 and w['app_id'] == 'org.luma.SwitcherBudget' for w in windows())
        install_fixture_entry(run/'data', 'org.luma.SwitcherBudget.desktop', 'Budget Probe', command)
        model = SessionApplications(data_home=run/'data')
        model.track(fixture, 'org.luma.SwitcherBudget.desktop', 'budget', 'Budget Probe', ['org.luma.SwitcherBudget'])
        model.update(control)
        wait(lambda: len({w['application'] for w in windows()}) == 1, 'registered single 18-root application')
        # The manifest precedes Shell's independent registration and first
        # buffer. Starting W09 before that point intentionally falls back to
        # ordinary input and says nothing about the preview's wire budget.
        wait(lambda: (s := state())['shell_connected']
             and any(w['role'] == 'shell' and w['mapped'] and w['buffer'] for w in s['windows']),
             'registered and mapped Shell before preview', 15)
        ev('windowfocus', '--sync', session['host_window'])
        origin = next(w['id'] for w in windows() if w['active'])
        subscriber = Subscriber(session['runtime'])
        baseline = next(m for m in subscriber.messages if m['value'].get('event') == 'snapshot')
        assert not baseline['value']['state']['switcher']['active'] and baseline['bytes'] < 65536
        result['baseline'] = baseline
        before_client = read_json(run/'fixture.json')
        record('18 valid long-title roots fit the baseline control envelope', wire_bytes=baseline['bytes'], origin=origin)

        current_check = 'long-title switcher must keep subscribers connected'
        ev('keydown', 'Super_L'); held.add('Super_L')
        ev('key', 'grave')
        deadline = time.monotonic()+2
        preview = None
        while time.monotonic() < deadline and not subscriber.eof:
            subscriber.collect()
            preview = next((m for m in reversed(subscriber.messages)
                            if m['value'].get('event') == 'snapshot'
                            and m['value']['state']['switcher']['active']), None)
            if preview is not None:
                break
        result['subscriber_eof'] = subscriber.eof
        result['wire_messages'] = subscriber.messages
        result['core_alive_after_preview'] = Path('/proc', str(session['compositor_pid'])).exists()
        assert not subscriber.eof, 'Subscriber disconnected when the long-title preview was opened'
        assert preview is not None, 'No active switcher snapshot arrived'
        value = preview['value']['state']['switcher']
        assert preview['bytes'] <= 65536-8192, preview['bytes']
        assert value['truncated'] and 1 <= len(value['entries']) < 18, value
        assert any(entry['id'] == value['selected'] for entry in value['entries'])
        assert next(w['id'] for w in windows() if w['active']) == origin
        assert read_json(run/'fixture.json') == before_client
        capture(session['display'], session['xauthority'], run/'budget-preview.png', session['host_window'])
        record('preview is explicitly truncated inside the wire budget while focus and client keys remain unchanged',
               wire_bytes=preview['bytes'], retained_entries=len(value['entries']), selected=value['selected'])
        ev('key', 'Escape'); ev('keyup', 'Super_L'); held.clear()
        wait(lambda: not state()['switcher']['active'], 'budget preview canceled')
        assert next(w['id'] for w in windows() if w['active']) == origin
        before = read_json(run/'fixture.json')
        ev('key', 'a')
        wait(lambda: sum(w['presses'] for w in read_json(run/'fixture.json')['windows'])
             == sum(w['presses'] for w in before['windows'])+1, 'ordinary client input after cancellation')
        value = control.request('metrics')
        assert value['keyboard_pressed_count'] == value['system_keys']['physical_keys'] == value['system_keys']['consumed_keys'] == 0
        record('cancel preserves origin focus and subsequent native keyboard input', final_metrics=value)
        result['passed'] = True
    except (Exception, KeyboardInterrupt) as error:
        result.update(passed=False, failed_check=current_check, error=str(error), traceback=traceback.format_exc())
        if control:
            try:
                result['failure_state'] = control.state()['state']
                result['failure_metrics'] = control.request('metrics')
            except Exception as failure:
                result['failure_snapshot_error'] = str(failure)
        if session:
            try:
                capture(session['display'], session['xauthority'], run/'failure.png', session['host_window'])
            except Exception as failure:
                result['capture_error'] = str(failure)
    finally:
        if session and held:
            try:
                ev('keyup', 'Super_L')
            except Exception:
                pass
        if subscriber:
            subscriber.close()
        if control:
            control.close()
        if fixture and fixture.poll() is None:
            fixture.terminate()
            try:
                fixture.wait(timeout=5)
            except subprocess.TimeoutExpired:
                fixture.kill(); fixture.wait(timeout=3)
        if process:
            if process.poll() is None:
                if supervisor_fd is not None:
                    try:
                        signal.pidfd_send_signal(supervisor_fd, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                else:
                    process.terminate()
            try:
                output, _ = process.communicate(timeout=20)
                result['session_exit_code'] = process.returncode
                run.mkdir(parents=True, exist_ok=True)
                (run/'launcher.log').write_bytes(output)
            except subprocess.TimeoutExpired:
                result['cleanup_error'] = 'Session supervisor did not finish within 20 seconds'
        if supervisor_fd is not None:
            os.close(supervisor_fd)
        if session:
            pids = [v for k, v in session.items() if k.endswith('_pid') and isinstance(v, int)]
            pids += [process.pid]+([fixture.pid] if fixture else [])
            def cleaned():
                return (not Path(session['runtime']).exists()
                        and all(not Path('/proc', str(pid)).exists() for pid in pids)
                        and all(path_identity(path) != identity for path, identity in display_paths.items()))
            deadline = time.monotonic()+2
            while not cleaned() and time.monotonic() < deadline:
                time.sleep(.02)
            result.update(cleanup=cleaned(), owned_pids=pids,
                          remaining_pids=[pid for pid in pids if Path('/proc', str(pid)).exists()],
                          remaining_owned_display_paths=[str(path) for path, identity in display_paths.items()
                                                         if path_identity(path) == identity])
        else:
            result['cleanup'] = process is None or process.poll() is not None
        result['sources_unchanged'] = source_hashes() == result['source_sha256']
        result['reference_processes_unchanged'] = {str(pid): process_start(pid) for pid in (4011, 4870)} == references
        result['passed'] = (result.get('passed', False) and result['cleanup'] and result['sources_unchanged']
                            and result['reference_processes_unchanged'])
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
    print(json.dumps(dict(run=str(run), passed=result['passed'], checks=len(result['checks']),
                          failed_check=result.get('failed_check'), cleanup=result['cleanup'])), flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
