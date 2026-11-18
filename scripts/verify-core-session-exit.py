#!/usr/bin/env python3
"""Exercise terminal session cleanup with actual Core and display failures."""
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
APP_KEYS = ('demo_pid', 'gtk_pid', 'chromium_pid', 'x11_pid')
PROCESS_KEYS = ('session_pid', 'compositor_pid', 'shell_pid', 'xwayland_pid', *APP_KEYS)
SOURCES = (
    'scripts/verify-core-session-exit.py', 'scripts/run-session.py', 'scripts/run-session.sh',
    'scripts/sessionctl.py', 'scripts/display_lease.py', 'scripts/application_process.py',
    'scripts/application_service.py', 'scripts/control_client.py', 'scripts/remote_exporter.py',
    'scripts/validation.py', 'scripts/validation_dock.py', 'scripts/validation_remote.py',
    'scripts/verify-remote-input-integration.py', 'remote/gateway.py', 'remote/transport.py',
    'shell/main.py', 'shell/Shell.qml', 'dependencies/remote-exporter/source.json', 'Cargo.lock',
)


def sources():
    paths = [ROOT / name for name in SOURCES]
    paths += sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs'))
    return {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


def identity(path):
    try:
        value = path.stat()
        return value.st_dev, value.st_ino, value.st_uid
    except FileNotFoundError:
        return None


def reference_display():
    return {name: identity(Path(name)) for name in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')}


def status(run, command='status'):
    return subprocess.run(['/usr/bin/python3', 'scripts/sessionctl.py', str(run), command],
                          cwd=ROOT, capture_output=True, text=True, timeout=5)


def session_code(url, *, cookie=None, token=None):
    headers = {'Origin': url.rstrip('/')}
    data = None
    if cookie is not None:
        headers['Cookie'] = cookie
    if token is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps({'token': token}).encode()
    request = Request(url + 'session', headers=headers, data=data)
    try:
        with urlopen(request, timeout=2) as response:
            return response.status
    except HTTPError as error:
        with error:
            return error.code


def verify_exit(run, fault, previous):
    process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--with-demo', '--with-gtk',
                                '--with-chromium', '--with-x11', '--with-remote', '--output-dir', str(run)],
                               cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    client = None
    descriptors = {}
    original = None
    try:
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate()[1].decode(errors='replace'))
            path = run/'session.json'
            if not path.exists():
                return None
            state = json.loads(path.read_text())
            return state if state['shell_status'] == 'running' else None
        original = wait(ready, 'Shell has published readiness', 35)
        assert original['session_status'] == 'running'
        url = original['remote']['url']
        with ControlClient(original['runtime']) as control:
            for old in previous:
                assert control.epoch != old['core_epoch']
                assert original['remote_input_source'] != old['remote_source']
                assert original['runtime'] != old['runtime']
                assert session_code(url, cookie=old['cookie']) == 401
                assert session_code(url, token=old['cookie'].split('=', 1)[1]) == 403
            client = RemoteInput(original, run, control)
            if previous:
                assert all(client.lease != old['lease'] for old in previous)
            resolved_pids = {key: original[key] for key in PROCESS_KEYS}
            display_number = original['display'][1:]
            xvfb_pid = int(Path(f'/tmp/.X{display_number}-lock').read_text().strip())
            child_stat = Path(f'/proc/{xvfb_pid}/stat').read_text().rsplit(') ', 1)[1].split()
            assert int(child_stat[1]) == original['session_pid']
            resolved_pids['xvfb_pid'] = xvfb_pid
            resolved_pids['gateway_pid'] = original['remote']['pid']
            resolved_pids['exporter_pid'] = original['remote_exporter']['pid']
            for name, pid in resolved_pids.items():
                descriptors[name] = os.pidfd_open(pid)
            displays = ('display', 'xwayland_display')
            display_paths = [p for key in displays for p in (
                Path('/tmp/.X11-unix/X'+original[key][1:]), Path('/tmp/.X'+original[key][1:]+'-lock'))]
            assert all(p.exists() for p in display_paths)

            def windows():
                mapped = {w['pid']: w for w in control.state()['state']['windows'] if w['mapped'] and w['buffer']}
                notes = mapped.get(original['demo_pid'])
                toolkits = all(pid in mapped for pid in (original['demo_pid'], original['gtk_pid'], original['x11_pid']))
                # Chromium can submit a renderer-owned window through a child process.
                chromium_window = any('Chromium' in w['title'] or 'Luma Browser' in w['title'] for w in mapped.values())
                return notes if toolkits and chromium_window else None

            note = wait(windows, 'original Qt, GTK, Chromium and XWayland windows', 15)
            activate_window_menu(control, run, note['id'], client.input)
            text = 'editable-before-exit'
            client.input('type', '--clearmodifiers', '--', text)
            wait(lambda: (run/'input.txt').is_file() and (run/'input.txt').read_text() == text,
                 'live authenticated RFB input reaches original Notes')
            credentials = dict(cookie=client.cookie, lease=client.lease, core_epoch=control.epoch,
                               runtime=original['runtime'], remote_source=original['remote_input_source'])
            fired_ns = time.monotonic_ns()
            if fault:
                target = 'compositor_pid' if fault == 'compositor' else 'xvfb_pid'
                signal.pidfd_send_signal(descriptors[target], signal.SIGKILL)
            else:
                status(run, 'stop').check_returncode()
            wait(lambda: not client.socket.thread.is_alive(), 'original authenticated WebSocket closes', 6)
            websocket_closed_ns = time.monotonic_ns()
        _, error = process.communicate(timeout=18)
        (run/'supervisor-stderr.log').write_bytes(error)
        assert process.returncode == (1 if fault else 0), error.decode(errors='replace')
        elapsed_ns = time.monotonic_ns() - fired_ns
        for name, fd in descriptors.items():
            wait(lambda: select.select([fd], [], [], 0)[0], name + ' original process exited', 5)
        assert not Path(original['runtime']).exists()
        assert not any(p.exists() for p in display_paths)
        assert not (run/'remote-url').exists() and not (run/'remote.json').exists()
        address = urlsplit(url)
        try:
            with socket.create_connection((address.hostname, address.port), timeout=1):
                raise AssertionError('Stopped session still accepts HTTP connections')
        except ConnectionRefusedError:
            pass
        command = status(run)
        command.check_returncode()
        terminal = json.loads(command.stdout)
        assert terminal['session_status'] == ('failed' if fault else 'stopped')
        assert terminal['remote_status'] == 'source_blocked'
        assert terminal['remote'] is None and terminal['remote_pids'] == []
        assert terminal['shell_status'] == 'stopped' and terminal['shell_ready_ns'] is None
        assert terminal['session_finished_ns'] >= fired_ns
        assert status(run, 'restart-shell').returncode != 0
        remote = json.loads((run/'remote-supervisor.json').read_text())['source_failures'][-1]
        if fault:
            failure = terminal['session_failure']
            assert failure['component'] == fault and failure['pid'] == resolved_pids[target]
            assert failure['exit_code'] == -signal.SIGKILL
            assert fired_ns <= failure['detected_ns'] <= terminal['session_finished_ns']
            if fault == 'compositor':
                assert remote['reason'] == 'compositor_exited' and not remote['acknowledged']
        else:
            assert terminal['session_failure'] is None
            assert remote['reason'] == 'session_shutdown' and remote['acknowledged']
        return dict(scenario=fault or 'normal_stop', exit=process.returncode, finished_ns=elapsed_ns,
                    websocket_closed_ns=websocket_closed_ns-fired_ns, failure=terminal['session_failure'],
                    remote_reason=remote['reason'], remote_fence_acknowledged=remote['acknowledged'],
                    tested_pids=resolved_pids, prior_credentials_rejected=len(previous),
                    source_sha256=original['compositor_build']['sha256'], cleanup=True), credentials
    finally:
        if client and client.socket:
            client.socket.close()
        if process.poll() is None:
            if original and status(run, 'stop').returncode == 0:
                process.communicate(timeout=18)
            else:
                os.killpg(process.pid, signal.SIGTERM)
                process.communicate(timeout=18)
        for fd in descriptors.values():
            os.close(fd)


def main():
    root = ROOT/'.local/verification'/f"core-session-exit-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    root.mkdir(parents=True, mode=0o700)
    result = dict(passed=False, source_hashes=sources(), checks=[])
    reference = reference_display()
    previous = []
    try:
        for fault in ('compositor', 'display_backend', None):
            entry, old = verify_exit(root/(fault or 'normal-stop'), fault, previous)
            result['checks'].append(entry)
            previous.append(old)
            print(entry['scenario'], 'verified', flush=True)
        assert reference_display() == reference
        result['reference_unchanged'] = True
        assert sources() == result['source_hashes']
        result['passed'] = True
    finally:
        (root/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(root)


if __name__ == '__main__':
    main()
