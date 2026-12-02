#!/usr/bin/env python3
"""Exercise terminal session cleanup with actual Core and display failures."""
import argparse
from contextlib import ExitStack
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
from releasectl import Releases
from validation import path_identity, pin_paths, wait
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


def reference_display():
    return {name: path_identity(Path(name)) for name in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')}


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


def verify_exit(run, fault, previous, remote_input, launcher, session_root):
    remote_flags = ['--with-remote'] if remote_input else []
    emergency = fault == 'emergency-shortcut'
    recovery = emergency and remote_input
    recovery_flags = ['--recover-core', '--session-profile', str(run.with_name(run.name + '-profile'))] if recovery else []
    process = subprocess.Popen([*launcher, '--with-demo', '--with-gtk',
                                '--with-chromium', '--with-x11', *remote_flags, *recovery_flags,
                                '--output-dir', str(run)],
                               cwd=session_root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    operator_stop = fault == 'stop-stalled-core'
    resume_after_stop = fault == 'stop-briefly-paused-core'
    failed = fault is not None and not (operator_stop or resume_after_stop or emergency)
    client = None
    descriptors = {}
    display_pins = ExitStack()
    original = None
    try:
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate()[1].decode(errors='replace'))
            path = run/'session.json'
            if not path.exists():
                return None
            state = json.loads(path.read_text())
            return state if state.get('shell_status') == 'running' else None
        original = wait(ready, 'Shell has published readiness', 35)
        assert original['session_status'] == 'running'
        core_binary = session_root/'target'/original['compositor_build']['profile']/'luma-compositor'
        running = Path('/proc', str(original['compositor_pid']), 'exe')
        assert running.resolve(strict=True) == core_binary.resolve(strict=True)
        with running.open('rb') as executable:
            core_digest = hashlib.file_digest(executable, 'sha256').hexdigest()
        assert original['compositor_build']['sha256'] == core_digest
        live = Path(original['run_directory']) if recovery else run
        input_log = live/'input.txt'
        credentials = None
        with ControlClient(original['runtime']) as control:
            if remote_input:
                assert original['remote'], original['remote_error']
                url = original['remote']['url']
                for old in previous:
                    assert control.epoch != old['core_epoch']
                    assert original['remote_input_source'] != old['remote_source']
                    assert original['runtime'] != old['runtime']
                    assert session_code(url, cookie=old['cookie']) == 401
                    assert session_code(url, token=old['cookie'].split('=', 1)[1]) == 403
                client = RemoteInput(original, live, control)
                assert all(client.lease != old['lease'] for old in previous)
                send = client.input
                credentials = dict(cookie=client.cookie, lease=client.lease, core_epoch=control.epoch,
                                   runtime=original['runtime'], remote_source=original['remote_input_source'])
            else:
                env = dict(os.environ, DISPLAY=original['display'], XAUTHORITY=original['xauthority'])
                def send(*args):
                    subprocess.run(['xdotool', *map(str, args)], env=env, check=True, timeout=5)
                send('windowfocus', '--sync', original['host_window'])
            resolved_pids = {key: original[key] for key in PROCESS_KEYS}
            display_number = original['display'][1:]
            xvfb_pid = int(Path(f'/tmp/.X{display_number}-lock').read_text().strip())
            child_stat = Path(f'/proc/{xvfb_pid}/stat').read_text().rsplit(') ', 1)[1].split()
            assert int(child_stat[1]) == original['session_pid']
            resolved_pids['xvfb_pid'] = xvfb_pid
            if remote_input:
                resolved_pids['gateway_pid'] = original['remote']['pid']
                resolved_pids['exporter_pid'] = original['remote_exporter']['pid']
            for name, pid in resolved_pids.items():
                descriptors[name] = os.pidfd_open(pid)
            displays = ('display', 'xwayland_display')
            paths = [path for key in displays for path in (
                Path('/tmp/.X11-unix/X'+original[key][1:]), Path('/tmp/.X'+original[key][1:]+'-lock'))]
            display_paths = display_pins.enter_context(pin_paths(paths))

            def windows():
                mapped = {w['pid']: w for w in control.state()['state']['windows'] if w['mapped'] and w['buffer']}
                notes = mapped.get(original['demo_pid'])
                toolkits = all(pid in mapped for pid in (original['demo_pid'], original['gtk_pid'], original['x11_pid']))
                # Chromium can submit a renderer-owned window through a child process.
                chromium_window = any('Chromium' in w['title'] or 'Luma Browser' in w['title'] for w in mapped.values())
                return notes if toolkits and chromium_window else None

            note = wait(windows, 'original Qt, GTK, Chromium and XWayland windows', 15)
            activate_window_menu(control, live, note['id'], send)
            text = 'editable-before-exit'
            send('type', '--clearmodifiers', '--', text)
            wait(lambda: input_log.is_file() and input_log.read_text() == text,
                 'live input reaches original Notes')
            core_pidfd = descriptors['compositor_pid']
            core_stat = Path('/proc', str(original['compositor_pid']), 'stat')
            core_start_ticks = int(core_stat.read_text().rsplit(') ', 1)[1].split()[19])
            def core_stopped():
                return core_stat.read_text().rsplit(') ', 1)[1].startswith('T ')
            if fault == 'core_stall':
                def keys_released():
                    metrics = control.request('metrics')
                    return (metrics['keyboard_pressed_count'] == 0
                            and metrics['keyboard_forwarded_pressed_count'] == 0)
                wait(keys_released, 'the idle Core has consumed the final key release')
                signal.pidfd_send_signal(core_pidfd, signal.SIGSTOP)
                try:
                    wait(core_stopped, 'Core is actually stopped')
                    time.sleep(.8)
                finally:
                    signal.pidfd_send_signal(core_pidfd, signal.SIGCONT)
                time.sleep(5.2)
                assert windows()['id'] == note['id']
                current = json.loads((run/'session.json').read_text())
                assert current['session_status'] == 'running' and current['compositor_pid'] == original['compositor_pid']
                if client:
                    active = control.request('remote_input_status')['remote_input']
                    assert active['phase'] == 'active' and active['browser_lease'] == client.lease
                send('type', '--clearmodifiers', '--', '-after-brief-pause')
                wait(lambda: input_log.read_text() == text+'-after-brief-pause',
                     'original Notes receives input after a short Core pause')
            if operator_stop or resume_after_stop:
                signal.pidfd_send_signal(core_pidfd, signal.SIGSTOP)
                wait(core_stopped, 'Core is paused before requesting stop')
            if emergency:
                send('key', 'ctrl+alt+End', 'alt+shift+End', 'ctrl+alt+shift+F5', 'ctrl+End')
                send('type', '--clearmodifiers', '--', '-after-other-chords')
                text += '-after-other-chords'
                wait(lambda: input_log.read_text() == text,
                     'related chords leave the session running and preserve real Notes input')
                shell_pid = original['shell_pid']
                signal.pidfd_send_signal(descriptors['shell_pid'], signal.SIGSTOP)
                shell_stat = Path('/proc', str(shell_pid), 'stat')
                wait(lambda: shell_stat.read_text().rsplit(') ', 1)[1].startswith('T '),
                     'the original Shell is stopped before the emergency shortcut')
            fired_ns = time.monotonic_ns()
            if emergency:
                send('key', 'ctrl+alt+shift+End')
            elif fault == 'core_stall':
                signal.pidfd_send_signal(core_pidfd, signal.SIGSTOP)
                wait(core_stopped, 'Core stays stopped until the watchdog acts')
            elif failed:
                target = 'compositor_pid' if fault == 'compositor' else 'xvfb_pid'
                signal.pidfd_send_signal(descriptors[target], signal.SIGKILL)
            else:
                status(run, 'stop').check_returncode()
                if resume_after_stop:
                    wait(lambda: json.loads((run/'session.json').read_text())['session_status'] == 'stopping',
                         'the supervisor starts stopping while the Core is paused')
                    time.sleep(.25)
                    signal.pidfd_send_signal(core_pidfd, signal.SIGCONT)
            websocket_elapsed_ns = None
            listener_elapsed_ns = None
            if client:
                address = urlsplit(url)
                assert address.hostname == '127.0.0.1'
                listening = f'0100007F:{address.port:04X}'

                def ingress_closed():
                    nonlocal websocket_elapsed_ns, listener_elapsed_ns
                    if websocket_elapsed_ns is None and not client.socket.thread.is_alive():
                        websocket_elapsed_ns = time.monotonic_ns() - fired_ns
                    if listener_elapsed_ns is None:
                        # Observe the socket without adding connections to the gateway's accept queue.
                        rows = (line.split() for line in Path('/proc/net/tcp').read_text().splitlines()[1:])
                        if not any(row[1] == listening and row[3] == '0A' for row in rows):
                            listener_elapsed_ns = time.monotonic_ns() - fired_ns
                    return websocket_elapsed_ns is not None and listener_elapsed_ns is not None

                wait(ingress_closed, 'original authenticated WebSocket and kernel listener close', 12)
        _, error = process.communicate(timeout=24)
        (run/'supervisor-stderr.log').write_bytes(error)
        assert process.returncode == (1 if failed else 0), error.decode(errors='replace')
        elapsed_ns = time.monotonic_ns() - fired_ns
        for name, fd in descriptors.items():
            wait(lambda: select.select([fd], [], [], 0)[0], name + ' original process exited', 5)
        assert not Path(original['runtime']).exists()
        assert all(path_identity(path) != stamp for path, stamp in display_paths.items())
        assert not (run/'remote-url').exists() and not (run/'remote.json').exists()
        if remote_input:
            address = urlsplit(url)
            try:
                with socket.create_connection((address.hostname, address.port), timeout=1):
                    raise AssertionError('Stopped session still accepts HTTP connections')
            except ConnectionRefusedError:
                pass
        command = status(run)
        command.check_returncode()
        terminal = json.loads(command.stdout)
        assert terminal['session_status'] == ('failed' if failed else 'stopped')
        assert terminal['remote_status'] == ('source_blocked' if remote_input else 'disabled')
        assert terminal['remote'] is None and terminal['remote_pids'] == []
        assert terminal['shell_status'] == 'stopped' and terminal['shell_ready_ns'] is None
        assert terminal['session_finished_ns'] >= fired_ns
        assert status(run, 'restart-shell').returncode != 0
        remote = json.loads((live/'remote-supervisor.json').read_text())['source_failures'][-1] if remote_input else {}
        failure = terminal['session_failure']
        if failed:
            assert failure['exit_code'] == -signal.SIGKILL
            assert fired_ns <= failure['detected_ns'] <= terminal['session_finished_ns']
            if fault == 'core_stall':
                assert failure['component'] == 'compositor' and failure['pid'] == original['compositor_pid']
                assert failure['reason'] == 'health_timeout'
                assert 5_000_000_000 <= failure['detected_ns'] - failure['probe_sent_ns'] < 7_000_000_000
                assert failure['probe_written'] and failure['supervisor_check_gap_ns'] > 0
                sample = failure['process_sample']
                assert sample['start_ticks'] == core_start_ticks and sample['state'] == 'T', sample
                assert failure['detected_ns'] <= sample['monotonic_ns'] <= terminal['session_finished_ns']
                if remote_input:
                    assert remote['reason'] == 'compositor_unresponsive' and not remote['acknowledged']
            else:
                assert failure['component'] == fault and failure['pid'] == resolved_pids[target]
                if fault == 'compositor':
                    assert remote['reason'] == 'compositor_exited' and not remote['acknowledged']
        else:
            assert failure is None
            if remote_input:
                assert remote['reason'] == 'session_shutdown' and remote['acknowledged'] is not operator_stop
        if emergency:
            assert terminal['session_stop_reason'] == 'emergency_shortcut' and terminal.get('core_shutdown') is None
            assert terminal['shell_pid'] == original['shell_pid']
            assert input_log.read_text() == text
            if recovery:
                assert terminal['core_recovery']['generation'] == 1 and not (run/'generation-002').exists()
        if operator_stop:
            assert input_log.read_text() == text
            observation = dict(websocket_closed_ns=websocket_elapsed_ns, listener_closed_ns=listener_elapsed_ns,
                               finished_ns=elapsed_ns, remote_fence_acknowledged=remote.get('acknowledged'),
                               terminal_status=terminal['session_status'], core_shutdown=terminal.get('core_shutdown'))
            (run/'shutdown-observation.json').write_text(json.dumps(observation, indent=2)+'\n')
            if remote_input:
                assert max(websocket_elapsed_ns, listener_elapsed_ns) < 2_000_000_000, observation
        return dict(scenario=fault or 'normal_stop', input='RFB' if remote_input else 'Native XTEST',
                    exit=process.returncode, finished_ns=elapsed_ns, fired_ns=fired_ns,
                    websocket_closed_ns=websocket_elapsed_ns, listener_closed_ns=listener_elapsed_ns, failure=failure,
                    core_shutdown=terminal.get('core_shutdown'),
                    stop_reason=terminal.get('session_stop_reason'),
                    shell_stopped_before_shortcut=emergency,
                    recovery_generation=terminal.get('core_recovery', {}).get('generation'),
                    remote_reason=remote.get('reason'), remote_fence_acknowledged=remote.get('acknowledged'),
                    tested_pids=resolved_pids, prior_credentials_rejected=len(previous),
                    source_sha256=core_digest, cleanup=True), credentials
    finally:
        display_pins.close()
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
    parser = argparse.ArgumentParser(description=__doc__)
    scenarios_option = parser.add_mutually_exclusive_group()
    scenarios_option.add_argument('--core-stall', action='store_true')
    scenarios_option.add_argument('--operator-stop', action='store_true')
    scenarios_option.add_argument('--emergency-shortcut', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    session_root = ROOT
    launcher = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
    package = {}
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        session_root, package = releases.validate(name)
        launcher = ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
    scope = ('core-stall' if args.core_stall else 'operator-stop' if args.operator_stop else
             'emergency-shortcut' if args.emergency_shortcut else 'core-session-exit')
    root = ROOT/'.local/verification'/f"{scope}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    root.mkdir(parents=True, mode=0o700)
    result = dict(passed=False, source_hashes=sources(), bundle_commit=package.get('commit'), checks=[])
    reference = reference_display()
    previous = []
    if args.core_stall:
        scenarios = (('core_stall', False), ('core_stall', True), (None, True))
    elif args.operator_stop:
        scenarios = ((None, False), ('stop-stalled-core', False), (None, True),
                     ('stop-briefly-paused-core', True), ('stop-stalled-core', True))
    elif args.emergency_shortcut:
        scenarios = (('emergency-shortcut', False), ('emergency-shortcut', True))
    else:
        scenarios = (('compositor', True), ('display_backend', True), (None, True))
    try:
        for fault, remote_input in scenarios:
            name = (fault or 'normal-stop') + ('-rfb' if remote_input else '-native')
            entry, old = verify_exit(root/name, fault, previous, remote_input, launcher, session_root)
            result['checks'].append(entry)
            if old:
                previous.append(old)
            print(name, 'verified', flush=True)
        if args.operator_stop:
            for item in result['checks']:
                if item['scenario'] != 'stop-stalled-core':
                    assert item['core_shutdown'] is None, item
                else:
                    assert item['core_shutdown'] == dict(reason='stop_unresponsive', exit_code=-signal.SIGKILL), item
                    limit_ns = 6_500_000_000 if item['input'] == 'RFB' else 3_750_000_000
                    assert item['finished_ns'] < limit_ns, item
        assert reference_display() == reference
        if args.installed_bundle:
            assert releases.validate(args.installed_bundle[1])[1] == package
        result['reference_unchanged'] = True
        assert sources() == result['source_hashes']
        result['passed'] = True
    finally:
        (root/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(root)


if __name__ == '__main__':
    main()
