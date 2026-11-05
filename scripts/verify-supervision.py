#!/usr/bin/env python3
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import urllib.error
import urllib.request

from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--component', choices=['shell', 'ime', 'remote'], default='shell')
args = parser.parse_args()
component = args.component
run = ROOT / ".local/verification" / f"supervision-{component}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
flags = ['--with-' + component] if component in ('ime', 'remote') else []
process = subprocess.Popen([str(ROOT / "scripts/run-session.sh"), "--with-demo", *flags, "--output-dir", str(run)],
                           cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
result = {"component": component, "checks": []}
try:
    wait(lambda: (run / "session.json").exists(), "session", 30)
    manifest = lambda: json.loads((run / "session.json").read_text())
    original = manifest()
    def component_pid(state=None):
        state = state or manifest()
        return state['remote']['pid'] if component == 'remote' else state[component + '_pid']
    with ControlClient(original["runtime"]) as control:
        def component_ready():
            if component == 'remote':
                if manifest()['remote_status'] != 'running':
                    return False
                try:
                    urllib.request.urlopen(manifest()['remote']['url'] + 'session', timeout=1)
                except urllib.error.HTTPError as error:
                    return error.code == 401
                except OSError:
                    return False
                return False
            if component == 'ime':
                state = control.state()['state']
                return state['input_method_pid'] == manifest()['ime_pid'] and state['input_method_connected']
            return any(w["role"] == "shell" and w["height"] == 88 and w["pid"] == manifest()["shell_pid"]
                       for w in control.state()["state"]["windows"])

        wait(component_ready, component + ' ready')
        for cycle in range(6):
            previous = component_pid()
            os.kill(previous, signal.SIGKILL)
            if cycle < 5:
                wait(lambda: component_pid() != previous, "limited automatic restart", 3)
                wait(component_ready, 'new ' + component + ' ready', 3)
            else:
                wait(lambda: manifest()[component + '_status'] == "restart_limited", "circuit breaker", 3)
        stopped = manifest()
        # The circuit must remain open after the rolling rate window expires.
        time.sleep(10.2)
        assert component_pid() == component_pid(stopped)
        assert manifest()[component + '_restarts'] == 5
        windows = control.state()["state"]["windows"]
        assert any(w["pid"] == original["demo_pid"] for w in windows)
        result["checks"].append({"name": "burst_limit_preserves_application_and_stops_retry", "passed": True})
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
        subprocess.run(["/usr/bin/python3", "scripts/sessionctl.py", str(run), 'restart-' + component], cwd=ROOT, check=True)
        wait(component_ready, 'explicit ' + component + ' recovery', 5)
        assert manifest()[component + '_restarts'] == 6
        assert manifest()["compositor_pid"] == original["compositor_pid"]
        result["checks"].append({"name": "explicit_restart_preserves_core", "passed": True})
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
    result.update(passed=False, error=str(error))
    raise
finally:
    if run.exists():
        (run / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.communicate(timeout=12)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
    print(run)
