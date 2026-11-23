#!/usr/bin/env python3
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request

sys.dont_write_bytecode = True

from control_client import ControlClient
from validation import path_identity, pin_paths, wait

ROOT = Path(__file__).resolve().parents[1]


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def identity(pid):
    try:
        process = Path('/proc') / str(pid)
        ticks = process.joinpath('stat').read_text().rsplit(') ', 1)[1].split()[19]
    except OSError:
        return None
    try:
        executable = str(process.joinpath('exe').readlink())
    except OSError:
        executable = None
    return dict(start_ticks=ticks, executable=executable)


def still_owned(pid, before):
    current = identity(pid)
    return current is not None and current['start_ticks'] == before['start_ticks']


def references():
    result = {'processes': {str(pid): identity(pid) for pid in (4011, 4870)}, 'paths': {}}
    for name in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock'):
        result['paths'][name] = path_identity(Path(name))
    return result


def source_hashes():
    names = ('scripts/verify-supervision.py', 'scripts/validation.py', 'scripts/run-session.sh', 'scripts/run-session.py',
             'scripts/remote_exporter.py', 'scripts/control_client.py', 'scripts/sessionctl.py',
             'scripts/display_lease.py', 'scripts/validation_shell_supervision.py',
             'scripts/validation_remote.py', 'scripts/validation_dock.py', 'scripts/application_model.py', 'scripts/application_service.py',
             'scripts/application_process.py', 'scripts/desktop_catalog.py', 'scripts/qt_runtime.py',
             'shell/main.py', 'shell/Shell.qml', 'shell/Probe.qml', 'remote/gateway.py', 'remote/input_owner.py',
             'remote/input_state.py', 'remote/transport.py', 'dependencies/remote-exporter/source.json',
             'dependencies/remote-exporter/build.py', 'scripts/bootstrap-remote-exporter.sh',
             'dependencies/smithay/source.json', 'Cargo.lock')
    paths = [ROOT / name for name in names if (ROOT / name).is_file()]
    paths += sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs'))
    paths += sorted((ROOT / 'dependencies/remote-exporter/patches').glob('*.patch'))
    return {str(path.relative_to(ROOT)): digest(path) for path in paths}

parser = argparse.ArgumentParser()
parser.add_argument('--component', choices=['shell', 'ime', 'remote'], default='shell')
parser.add_argument('--profile', choices=['debug', 'release'], default='debug')
faults = parser.add_mutually_exclusive_group()
faults.add_argument('--shell-startup-timeout', action='store_true')
faults.add_argument('--shell-health-timeout', action='store_true')
parser.add_argument('--remote-input', action='store_true', help='keep one RFB lease during Shell timeout testing')
args = parser.parse_args()
shell_fault = args.shell_startup_timeout or args.shell_health_timeout
if (shell_fault and args.component != 'shell') or (args.remote_input and not shell_fault):
    parser.error('Shell timeout and RFB lease tests apply to the Shell component')
component = args.component
scope = 'shell-startup-timeout' if args.shell_startup_timeout else 'shell-health-timeout' if args.shell_health_timeout else component
run = ROOT / ".local/verification" / f"supervision-{scope}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
flags = ['--with-' + component] if component in ('ime', 'remote') else []
if args.remote_input:
    flags.append('--with-remote')
result = {"component": component, "checks": [], "passed": False,
          "command": [sys.executable, *sys.argv], "source_sha256": source_hashes(),
          "reference_before": references(), "observations": []}
owned = {}
original = None
remote_client = None
display_before = {}
display_pins = ExitStack()

def remember_tree(pid):
    value = identity(pid)
    if value is None:
        return
    owned[pid] = value
    try:
        children = Path(f'/proc/{pid}/task/{pid}/children').read_text().split()
    except OSError:
        return
    for child in children:
        remember_tree(int(child))

process = subprocess.Popen([str(ROOT / "scripts/run-session.sh"), "--profile", args.profile, "--with-demo",
                            *flags, "--output-dir", str(run)],
                           cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
try:
    wait(lambda: (run / "session.json").exists(), "session", 30)
    manifest = lambda: json.loads((run / "session.json").read_text())
    original = manifest()
    display_number = original['display'].removeprefix(':')
    display_paths = {'socket': Path(f'/tmp/.X11-unix/X{display_number}'),
                     'lock': Path(f'/tmp/.X{display_number}-lock')}
    pinned = display_pins.enter_context(pin_paths(display_paths.values()))
    display_before = {kind: pinned[path] for kind, path in display_paths.items()}
    remember_tree(process.pid)
    actual_core = digest(f'/proc/{original["compositor_pid"]}/exe')
    assert actual_core == original['compositor_build']['sha256']
    result['core'] = dict(pid=original['compositor_pid'], actual_exe_sha256=actual_core,
                          build=original['compositor_build'])
    result['session'] = dict(runtime=original['runtime'], display=original['display'],
                            session_pid=original['session_pid'])
    remote_identity = original.get('remote_exporter') if component == 'remote' else None

    def observe_remote(label):
        if component != 'remote':
            return
        state = manifest()
        assert state['remote_input_source'] == original['remote_input_source']
        assert state['remote_exporter'] == remote_identity
        assert identity(remote_identity['pid'])['start_ticks'] == remote_identity['start_ticks']
        assert digest(f'/proc/{remote_identity["pid"]}/exe') == remote_identity['binary_sha256']
        endpoint = Path(remote_identity['rfb_socket'])
        stat = endpoint.stat()
        assert (stat.st_dev, stat.st_ino) == (remote_identity['rfb_socket_dev'], remote_identity['rfb_socket_inode'])
        result['observations'].append(dict(label=label, monotonic=time.monotonic(),
            gateway_pid=(state.get('remote') or {}).get('pid'), status=state['remote_status'],
            restarts=state['remote_restarts'], exporter_pid=remote_identity['pid'],
            source_epoch=state['remote_input_source'], rfb_socket_inode=stat.st_ino))
        remember_tree(process.pid)

    if remote_identity is not None:
        result['exporter'] = remote_identity
        result['exporter_build_manifest_sha256'] = digest(remote_identity['build_manifest'])
        assert result['exporter_build_manifest_sha256'] == remote_identity['build_manifest_sha256']
        mapped = Path(f'/proc/{remote_identity["pid"]}/maps').read_text()
        libraries = {str(Path(line.split()[-1]).resolve()): digest(line.split()[-1])
                     for line in mapped.splitlines() if '/' in line and 'libvnc' in line}
        assert libraries == remote_identity['loaded_libraries']
        result['actual_exporter_libraries'] = libraries
        assert original['remote_restart_requests'] == 0
        assert original['remote_restart_request_outcome'] is None
        observe_remote('initial')
    def component_pid(state=None):
        state = state or manifest()
        return (state.get('remote') or {}).get('pid') if component == 'remote' else state[component + '_pid']
    with ControlClient(original["runtime"]) as control:
        def component_ready():
            if component == 'remote':
                current = manifest()
                if current['remote_status'] != 'running' or current.get('remote') is None:
                    return False
                try:
                    with urllib.request.urlopen(current['remote']['url'] + 'session', timeout=1):
                        return False
                except urllib.error.HTTPError as error:
                    accepted = error.code == 401
                    error.close()
                    return accepted
                except OSError:
                    return False
                return False
            if component == 'ime':
                state = control.state()['state']
                return state['input_method_pid'] == manifest()['ime_pid'] and state['input_method_connected']
            current = manifest()
            if current['shell_status'] != 'running' or not current['shell_ready_ns']:
                return False
            panels = {window['shell_panel'] for window in control.state()['state']['windows']
                      if window['pid'] == current['shell_pid'] and window['mapped'] and window['buffer']}
            return {'dock', 'menu_bar'} <= panels

        wait(component_ready, component + ' ready')
        if shell_fault:
            from validation_dock import activate_window_menu
            from validation_shell_supervision import exercise_health, exercise_startup
            if args.remote_input:
                from validation_remote import RemoteInput
                remote_client = RemoteInput(original, run, control)
                send = remote_client.input
            else:
                environment = dict(os.environ, DISPLAY=original['display'], XAUTHORITY=original['xauthority'])
                def send(*keys):
                    subprocess.run(['xdotool', *map(str, keys)], env=environment, check=True, timeout=5)

                send('windowfocus', '--sync', original['host_window'])
            exercise = exercise_startup if args.shell_startup_timeout else exercise_health
            note_id = exercise(run, original, manifest, control, send, component_ready, remember_tree, result)
        else:
            killed_at = []
            for cycle in range(6):
                previous = component_pid()
                assert previous is not None
                remember_tree(process.pid)
                observe_remote(f'before_kill_{cycle + 1}')
                killed_at.append(time.monotonic())
                os.kill(previous, signal.SIGKILL)
                if cycle < 5:
                    wait(lambda: component_pid() is not None and component_pid() != previous, "limited automatic restart", 3)
                    if component == 'shell' and cycle == 0:
                        replacement = manifest()
                        assert replacement['shell_status'] == 'restarting'
                        descriptor = os.pidfd_open(replacement['shell_pid'])
                        try:
                            signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
                            time.sleep(.3)  # More than two supervisor polling turns.
                            stopped = manifest()
                            assert stopped['shell_pid'] == replacement['shell_pid']
                            assert stopped['shell_status'] == 'restarting' and stopped['shell_ready_ns'] is None
                        finally:
                            signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                            os.close(descriptor)
                        result['checks'].append(dict(name='live paused replacement stays restarting', passed=True))
                    wait(component_ready, 'new ' + component + ' ready', 3)
                    assert manifest()[component + '_restarts'] == cycle + 1
                    remember_tree(process.pid)
                    observe_remote(f'automatic_restart_{cycle + 1}')
                else:
                    wait(lambda: manifest()[component + '_status'] == "restart_limited", "circuit breaker", 3)
        stopped = manifest()
        limited_restarts = stopped[component + '_restarts']
        if not shell_fault:
            assert limited_restarts == 5
            result['kill_monotonic'] = killed_at
        # The same unchanged 5-in-10-second budget must actually be exercised.
        if component == 'remote':
            assert killed_at[-1] - killed_at[0] < 10
            assert stopped['remote'] is None
            assert stopped['remote_pids'] == [remote_identity['pid']]
            observe_remote('restart_limited')
        # The circuit must remain open after the rolling rate window expires.
        if component == 'remote':
            end = time.monotonic() + 10.2
            while time.monotonic() < end:
                state = manifest()
                assert state['remote_status'] == 'restart_limited' and component_pid(state) is None
                assert state['remote_restarts'] == 5
                observe_remote('circuit_open')
                time.sleep(.1)
        else:
            time.sleep(10.2)
        assert component_pid() == component_pid(stopped)
        assert manifest()[component + '_restarts'] == limited_restarts
        windows = control.state()["state"]["windows"]
        assert any(w["pid"] == original["demo_pid"] for w in windows)
        result["checks"].append({"name": "restart limit preserves applications and persists after ten seconds", "passed": True})
        if component == 'ime':
            probe = ROOT / '.local/registry-probe-revocation'
            subprocess.run(['cc', '-Wall', '-Wextra', '-Werror', '-I' + str(ROOT / '.local/sysroot/usr/include'),
                            str(ROOT / 'tests/clients/registry_probe.c'), '-l:libwayland-client.so.0', '-o', str(probe)], check=True)
            grant = '''import os, sys
sys.path.insert(0, 'scripts')
from control_client import ControlClient
client = ControlClient(os.environ['XDG_RUNTIME_DIR'])
assert client.request('register_input_method')['status'] == 'accepted'
fd = client.socket.fileno()
os.set_inheritable(fd, True)
os.execv(sys.argv[1], [sys.argv[1], 'revoke', str(fd)])
'''
            env = dict(os.environ, XDG_RUNTIME_DIR=original['runtime'], WAYLAND_DISPLAY=original['wayland_display'])
            revoked = subprocess.run(['/usr/bin/python3', '-c', grant, str(probe)], env=env, cwd=ROOT,
                                     capture_output=True, text=True, timeout=5, check=True)
            assert 'zwp_input_method_manager_v2' in revoked.stdout and 'zwp_virtual_keyboard_manager_v1' in revoked.stdout
            wait(lambda: control.state()['state']['input_method_pid'] == 0, 'input method grant revoked')
            result['checks'].append({'name': 'closing_authenticated_grant_disconnects_existing_Wayland_client', 'passed': True})
        requests_before = manifest().get('remote_restart_requests')
        subprocess.run(["/usr/bin/python3", "scripts/sessionctl.py", str(run), 'restart-' + component], cwd=ROOT, check=True)
        if component == 'remote':
            wait(lambda: manifest()['remote_restart_requests'] == requests_before + 1,
                 'explicit remote restart request acknowledged', 3)
            assert manifest()['remote_restart_request_outcome'] == 'gateway_restart_requested'
            result['explicit_request'] = dict(before=requests_before,
                acknowledged=manifest()['remote_restart_requests'],
                outcome=manifest()['remote_restart_request_outcome'])
        wait(component_ready, 'explicit ' + component + ' recovery', 5)
        assert manifest()[component + '_restarts'] == limited_restarts + 1
        if component == 'shell':
            assert manifest()['shell_last_exit'] == stopped['shell_last_exit']
        assert manifest()["compositor_pid"] == original["compositor_pid"]
        assert digest(f'/proc/{original["compositor_pid"]}/exe') == actual_core
        remember_tree(process.pid)
        observe_remote('explicit_restart_complete')
        result["checks"].append({"name": "explicit_restart_preserves_core", "passed": True})
        if shell_fault:
            activate_window_menu(control, run, note_id, send)
            send('type', '--clearmodifiers', '--', '-after-explicit')
            wait(lambda: (run/'input.txt').read_text() == result['retained_note_input'] + '-after-explicit',
                 'original Notes input survives manual recovery of the limited Shell')
            result['checks'].append(dict(name='original Dock activation and Notes input survive manual recovery', passed=True))
            if remote_client:
                active = control.request('remote_input_status')['remote_input']
                assert active['phase'] == 'active' and active['browser_lease'] == remote_client.lease
                result['remote_terminal'] = remote_client.close(control)
                result['checks'].append(dict(name='the original RFB lease survives all stalled startups', passed=True))
    subprocess.run(["/usr/bin/python3", "scripts/sessionctl.py", str(run), "stop"], cwd=ROOT, check=True)
    assert process.wait(timeout=12) == 0
    assert not Path(original["runtime"]).exists()
    if component == 'remote':
        assert not (run / 'remote-url').exists()
    result["checks"].append({"name": "owned_process_and_socket_cleanup", "passed": True})
    stale = subprocess.run(["/usr/bin/python3", "scripts/sessionctl.py", str(run), 'restart-' + component], cwd=ROOT, capture_output=True)
    assert stale.returncode != 0
    result["checks"].append({"name": "stale_session_cannot_signal_reused_pid", "passed": True})
    result["passed"] = True
except Exception as error:
    result.update(passed=False, error=str(error), traceback=traceback.format_exc())
    raise
finally:
    if remote_client and remote_client.socket:
        remote_client.socket.close()
    forced = []
    cleanup_errors = []
    try:
        if process.poll() is None:
            if (run / 'session.json').exists():
                subprocess.run(['/usr/bin/python3', 'scripts/sessionctl.py', str(run), 'stop'],
                               cwd=ROOT, capture_output=True, timeout=3)
            else:
                os.killpg(process.pid, signal.SIGTERM)
    except (OSError, subprocess.TimeoutExpired) as error:
        cleanup_errors.append(str(error))
    try:
        stdout, stderr = process.communicate(timeout=12)
    except subprocess.TimeoutExpired:
        forced.append(process.pid)
        os.killpg(process.pid, signal.SIGKILL)
        stdout, stderr = process.communicate()
    # A failed supervisor must not leave its separately grouped children behind.
    for pid, before in owned.items():
        if still_owned(pid, before):
            forced.append(pid)
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + 3
    remaining = []
    while True:
        remaining = [pid for pid, before in owned.items() if still_owned(pid, before)]
        if not remaining or time.monotonic() >= deadline:
            break
        time.sleep(.05)
    for pid in remaining:
        if still_owned(pid, owned[pid]):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    remaining = [pid for pid, before in owned.items() if still_owned(pid, before)]
    run.mkdir(parents=True, exist_ok=True)
    (run / 'launcher-stdout.log').write_bytes(stdout)
    (run / 'launcher-stderr.log').write_bytes(stderr)
    result['source_sha256_end'] = source_hashes()
    result['sources_unchanged'] = result['source_sha256_end'] == result['source_sha256']
    result['reference_after'] = references()
    result['reference_unchanged'] = result['reference_after'] == result['reference_before']
    display_after = {kind: path_identity(path) for kind, path in display_paths.items()} if display_before else {}
    display_pins.close()
    result['cleanup'] = dict(supervisor_exit=process.returncode, owned_processes=owned,
        remaining_pids=remaining, forced_pids=forced, errors=cleanup_errors,
        runtime_removed=original is not None and not Path(original['runtime']).exists(),
        display_before=display_before, display_after=display_after,
        display_socket_removed='socket' in display_before and display_after['socket'] != display_before['socket'],
        display_lock_removed='lock' in display_before and display_after['lock'] != display_before['lock'],
        remote_url_removed=not (run / 'remote-url').exists())
    cleanup = result['cleanup']
    result['passed'] = (result.get('passed', False) and result['sources_unchanged'] and result['reference_unchanged'] and
                        process.returncode == 0 and not remaining and not forced and not cleanup_errors and cleanup['runtime_removed'] and
                        cleanup['display_socket_removed'] and cleanup['display_lock_removed'])
    (run / 'result.json').write_text(json.dumps(result, indent=2) + "\n")
    print(run)
    if not result['passed'] and sys.exc_info()[0] is None:
        raise SystemExit(1)
