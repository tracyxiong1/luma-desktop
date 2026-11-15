#!/usr/bin/env python3
"""Exercise XWayland failure isolation and compositor-crash cleanup."""
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import time

from control_client import ControlClient
from validation import wait
from validation_dock import activate_window

ROOT = Path(__file__).resolve().parents[1]
base = ROOT / '.local/verification' / f"xwayland-lifecycle-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
base.mkdir(parents=True)
result = {'checks': []}
try:
    for target in ['xwayland', 'compositor']:
        run = base / target
        process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', '--with-x11', '--output-dir', str(run)],
                                   cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        pidfd = None
        try:
            wait(lambda: (run / 'session.json').exists(), 'session', 30)
            session = json.loads((run / 'session.json').read_text())
            pidfd = os.pidfd_open(session['xwayland_pid'])
            with ControlClient(session['runtime']) as control:
                def ready():
                    windows = control.state()['state']['windows']
                    qt = next((w for w in windows if w['app_id'] == 'org.luma.Probe' and w['width'] > 0), None)
                    x11 = next((w for w in windows if w['backend'] == 'x11' and w['width'] > 0), None)
                    return qt if qt and x11 else None
                qt = wait(ready, 'native and X11 windows')
                if target == 'xwayland':
                    signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                    wait(lambda: control.state()['state']['xwayland_display'] is None, 'XWayland disconnect observed')
                    assert not any(w['backend'] == 'x11' for w in control.state()['state']['windows'])
                    env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])
                    def ev(*values):
                        subprocess.run(['xdotool', *map(str, values)], env=env, check=True, capture_output=True)
                    ev('windowfocus', '--sync', session['host_window'])
                    result.setdefault('dock_input', []).append(activate_window(control, run, qt['id'], ev))
                    subprocess.run(['xdotool', 'search', '--name', '^Luma Desktop$', 'windowfocus', '--sync',
                                    'mousemove', str(qt['x'] + 90), str(qt['y'] + 180), 'click', '1',
                                    'type', '--clearmodifiers', 'native-survives-X11-crash'], env=env, check=True, capture_output=True)
                    wait(lambda: (run / 'input.txt').exists() and (run / 'input.txt').read_text() == 'native-survives-X11-crash', 'native application still receives input')
                    assert process.poll() is None
                    assert next(w for w in control.state()['state']['windows'] if w['id'] == qt['id'])['pid'] == qt['pid']
                    subprocess.run(['python3', 'scripts/sessionctl.py', str(run), 'stop'], cwd=ROOT, check=True)
                else:
                    os.kill(session['compositor_pid'], signal.SIGKILL)
            process.communicate(timeout=12)
            assert process.returncode == 0 if target == 'xwayland' else process.returncode != 0
            wait(lambda: bool(select.select([pidfd], [], [], 0)[0]), 'XWayland process exited')
            assert not Path(session['runtime']).exists()
            display = session['xwayland_display'][1:]
            assert not Path('/tmp/.X11-unix/X' + display).exists()
            assert not Path('/tmp/.X' + display + '-lock').exists()
            result['checks'].append({'name': target + '_crash', 'passed': True,
                                     'native_input_survived': target == 'xwayland', 'owned_runtime_cleaned': True})
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                process.communicate(timeout=12)
            if pidfd is not None:
                os.close(pidfd)
    result['passed'] = True
except Exception as error:
    result.update(passed=False, error=str(error))
    raise
finally:
    (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(base)
