#!/usr/bin/env python3
"""Replay semantic host events through an isolated Wayland nested Luma and a real client."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile

from application_model import process_start
from control_client import ControlClient
from display_lease import DisplayLease, cleanup_xserver_paths, snapshot_xserver_paths, wait_xserver
from session_profile import SessionProfile
from validation import path_identity, wait

ROOT = Path(__file__).resolve().parents[1]
SYSROOT = ROOT/'.local/sysroot/usr'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_probe(run):
    upstream = next((ROOT/'.local/cargo/registry/src').glob('*/wayland-protocols-0.32.13/protocols'))
    protocols = {
        'xdg-shell': upstream/'stable/xdg-shell/xdg-shell.xml',
        'pointer-gestures': upstream/'unstable/pointer-gestures/pointer-gestures-unstable-v1.xml',
    }
    sources = []
    for name, specification in protocols.items():
        for mode, ending in [('client-header', '-client.h'), ('private-code', '.c')]:
            output = run/(name+ending)
            subprocess.run([SYSROOT/'bin/wayland-scanner', mode, specification, output], check=True)
            if ending == '.c':
                sources.append(output)
    probe = run/'gesture-probe'
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I'+str(run),
                    '-I'+str(SYSROOT/'include'), ROOT/'tests/clients/pointer_gestures.c',
                    *sources, '-l:libwayland-client.so.0', '-o', probe], check=True)
    return probe


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    if process.stdin:
        process.stdin.close()


def launch(stack, log, executable, env, *, stdin=False, pass_fds=()):
    with log.open('xb') as stream:
        process = subprocess.Popen(executable, env=env, stdout=stream, stderr=subprocess.STDOUT,
                                   stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                                   pass_fds=pass_fds)
    stack.callback(stop, process)
    return process


def environment(runtime):
    token = secrets.token_urlsafe(32)
    (runtime/'control.token').touch(mode=0o600)
    (runtime/'control.token').write_text(token)
    clean = {key: value for key, value in os.environ.items() if not key.startswith('LUMA_')
             and key not in ('DISPLAY', 'WAYLAND_DISPLAY', 'WAYLAND_SOCKET', 'WINIT_UNIX_BACKEND',
                             'DBUS_SESSION_BUS_ADDRESS', 'SESSION_MANAGER')}
    return dict(clean, XDG_RUNTIME_DIR=str(runtime), XDG_CONFIG_HOME=str(runtime/'config'),
                XDG_DATA_HOME=str(runtime/'data'), XDG_CACHE_HOME=str(runtime/'cache'),
                XDG_STATE_HOME=str(runtime/'state'), LUMA_CONTROL_TOKEN=token,
                LUMA_APPLICATION_WORKER_PID=str(os.getpid()),
                LUMA_APPLICATION_WORKER_CAPABILITY=secrets.token_hex(32), LIBGL_ALWAYS_SOFTWARE='1', RUST_LOG='info',
                LD_LIBRARY_PATH=str(SYSROOT/'lib/x86_64-linux-gnu'))


def ready(process, log):
    def socket_name():
        if process.poll() is not None:
            raise AssertionError(f'{log.name} exited with {process.returncode}')
        return next((line.split()[1] for line in log.read_text().splitlines()
                     if line.startswith('LUMA_READY ')), None)
    return wait(socket_name, 'LUMA_READY in '+log.name)


class WindowAdmission:
    """The isolated harness uses the ordinary native window owner protocol."""
    def __init__(self, control, environment):
        self.control = control
        reply = control.request('worker_register', core_epoch=control.epoch,
                                bootstrap_capability=environment['LUMA_APPLICATION_WORKER_CAPABILITY'],
                                service_incarnation=secrets.token_urlsafe(32))
        assert reply['status'] == 'accepted', reply
        self.generation = reply['worker_generation']
        self.handles = 0

    def window(self, pid, title):
        def matched(visible=False):
            if not Path('/proc', str(pid)).exists():
                raise AssertionError(f'{title} process exited')
            return next((w for w in self.control.state()['state']['windows']
                         if w['pid'] == pid and w['title'] == title
                         and w['mapped'] and w['buffer'] and (not visible or w['visible'])), None)

        window = wait(matched, 'mapped '+title)
        self.handles += 1
        reply = self.control.request('worker_bind_native_window_owner',
                                     worker_generation=self.generation, window=str(window['id']),
                                     client_generation=window['client_generation'], pid=pid,
                                     start_ticks=str(process_start(pid)),
                                     process_handle_generation=str(self.handles))
        assert reply['status'] == 'accepted', reply
        return wait(lambda: matched(visible=True), 'admitted '+title)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', type=Path, required=True, help='compositor built with gesture-test-host')
    core = ROOT/'target/debug/luma-compositor'
    args = parser.parse_args()
    run = Path(tempfile.mkdtemp(prefix='pointer-gestures-', dir=ROOT/'.local/verification'))
    print(run, flush=True)
    probe = build_probe(run)
    sources = [Path(__file__).resolve(), ROOT/'tests/clients/pointer_gestures.c',
               ROOT/'scripts/run-session.py', ROOT/'crates/luma-compositor/Cargo.toml']
    sources.extend(sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs')))
    for name in ('winit', 'smithay'):
        directory = ROOT/'dependencies'/name
        sources.extend((directory/'source.json', *sorted(directory.glob('*.patch'))))
    result = dict(passed=False, gpu_validation=False, checks=[],
                  source_sha256={str(path.relative_to(ROOT)): digest(path) for path in sources},
                  binaries={name: digest(path) for name, path in
                            [('outer_fixture', args.host), ('product_core', core), ('probe', probe)]})
    reference = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = [path_identity(path) for path in reference]

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with tempfile.TemporaryDirectory(prefix='luma-gesture-') as runtime, ExitStack() as stack:
            outer_dir, inner_dir = (Path(runtime)/name for name in ('outer', 'inner'))
            for directory in (outer_dir, inner_dir):
                directory.mkdir(mode=0o700)
            lease = stack.enter_context(DisplayLease(100, 200))
            display, authority = f':{lease.number}', str(run/'Xauthority')
            subprocess.run(['xauth', '-f', authority, 'add', display, '.', secrets.token_hex(16)],
                           check=True, capture_output=True)
            env = dict(environment(outer_dir), DISPLAY=display, XAUTHORITY=authority,
                       LUMA_GESTURE_TEST_HOST='1')
            xvfb = launch(stack, run/'xvfb.log', ['Xvfb', display, '-screen', '0', '1600x960x24',
                          '-nolisten', 'tcp', '-auth', authority, '-noreset'], env, pass_fds=(lease.fd,))
            wait_xserver(xvfb, lease.number)
            snapshot = snapshot_xserver_paths(xvfb, lease.number)

            def cleanup_xvfb():
                stop(xvfb)
                result['display_cleanup'] = cleanup_xserver_paths(xvfb, snapshot)
            stack.callback(cleanup_xvfb)
            host_log = run/'outer.log'
            outer = launch(stack, host_log, [args.host.resolve()], env, stdin=True)
            host_socket = outer_dir/ready(outer, host_log)
            outer_control = stack.enter_context(ControlClient(outer_dir))
            outer_windows = WindowAdmission(outer_control, env)
            host_window = subprocess.check_output(['xdotool', 'search', '--pid', str(outer.pid)], env=env).strip()
            subprocess.run(['xdotool', 'windowsize', '--sync', host_window, '1600', '960'], env=env, check=True)
            wait(lambda: outer_control.state()['state']['outputs'][0]['width'] == 1600,
                 'larger outer canvas')
            layout = inner_dir/'workspaces.json'
            layout.touch(mode=0o600)
            layout.write_text(json.dumps(dict(version=1, active=1, ids=[1, 2, 3], next=4)))
            env = dict(environment(inner_dir), WAYLAND_DISPLAY=str(host_socket),
                       LUMA_WORKSPACE_LAYOUT_PATH=str(layout), WAYLAND_DEBUG='client')
            guest_log = run/'inner.log'
            inner = launch(stack, guest_log, [core], env)
            guest_socket = ready(inner, guest_log)
            guest_control = stack.enter_context(ControlClient(inner_dir))
            inner_windows = WindowAdmission(guest_control, env)
            host_target = outer_windows.window(inner.pid, 'Luma Desktop')
            clients = []
            for _ in range(2):
                app_log = run/f'probe-{len(clients)}.log'
                child = launch(stack, app_log, [probe],
                               dict(env, WAYLAND_DISPLAY=guest_socket, WAYLAND_DEBUG='0'))
                clients.append((inner_windows.window(child.pid, 'Gesture Probe'), app_log))

            def state():
                return guest_control.state()['state']['workspaces']

            assert state()['active'] == '1' and len(state()['entries']) == 3
            sequence = 0

            def send(operation, **fields):
                nonlocal sequence
                sequence += 1
                outer.stdin.write((json.dumps(dict(operation=operation, **fields))+'\n').encode())
                outer.stdin.flush()
                wait(lambda: host_log.read_text().count('GESTURE_TEST_ACK') >= sequence, operation+' host dispatch')

            def move(x, y):
                offset = host_target['geometry_offset']
                send('move', x=host_target['x']-offset['x']+x, y=host_target['y']-offset['y']+y)

            def destination(window):
                move(window['x']+window['width']/2, window['y']+window['height']/2)
                wait(lambda: guest_control.request('metrics')['pointer_window'] == window['id'], 'client pointer focus')

            def begin(kind, fingers):
                send('begin', kind=kind, fingers=fingers)

            def end(kind, cancelled=False):
                send('end', kind=kind, cancelled=cancelled)

            def expect(log, *lines):
                expected = '\n'.join(lines)+'\n'
                wait(lambda: expected in log.read_text(), 'receiving '+expected.rstrip())

            _, first_log = clients[0]
            second, second_log = clients[1]
            destination(second)
            begin('swipe', 3)
            send('swipe', x=-95.5, y=8.25)
            send('swipe', x=50.0, y=-1.25)
            end('swipe')
            expect(second_log, 'swipe begin 3', 'swipe update -95.500 8.250',
                   'swipe update 50.000 -1.250', 'swipe end 0')
            assert not first_log.read_text() and state()['active'] == '1'
            record('three-finger swipe over an app keeps begin, reversal and end with the focused client')

            begin('pinch', 2)
            send('pinch', x=4.25, y=-2.5, scale=1.375, rotation=6.5)
            send('pinch', x=-2.0, y=2.0, scale=.625, rotation=-7.5)
            end('pinch', cancelled=True)
            begin('hold', 2)
            end('hold')
            expect(second_log, 'pinch begin 2', 'pinch update 4.250 -2.500 1.375 6.500',
                   'pinch update -2.000 2.000 0.625 -7.500', 'pinch end 1', 'hold begin 2', 'hold end 0')
            assert not first_log.read_text()
            record('pinch preserves absolute scale, signed rotation, translation and cancellation; hold also routes')

            begin('swipe', 4)
            send('swipe', x=12, y=0)
            move(8, 100)
            wait(lambda: guest_control.request('metrics')['pointer_window'] is None, 'pointer leaves the app')
            end('swipe')
            expect(second_log, 'swipe begin 4', 'swipe update 12.000 0.000', 'swipe end 1')
            record('leaving the application cancels its stream and does not leak the subsequent end')

            def desktop_swipe(updates, *, cancelled=False):
                begin('swipe', 3)
                for x, y in updates:
                    send('swipe', x=x, y=y)
                end('swipe', cancelled=cancelled)

            revision = int(state()['revision'])
            desktop_swipe([(-120, 10)], cancelled=True)
            desktop_swipe([(-155, 10), (100, 0)])
            desktop_swipe([(-90, 110)])
            desktop_swipe([(150, 5)])
            desktop_swipe([(-130, 8)])
            wait(lambda: state()['active'] == '2', 'desktop left swipe selects next after end')
            assert int(state()['revision']) == revision + 1 and state()['entries'][1]['active']
            wait(lambda: json.loads(layout.read_text())['active'] == 2, 'first switch persists')
            record('desktop swipe commits the adjacent workspace with net horizontal displacement and no wrap')
            desktop_swipe([(-140, 3)])
            wait(lambda: state()['active'] == '3', 'further left swipe selects third')
            desktop_swipe([(-140, 3)])
            desktop_swipe([(130, -2)])
            wait(lambda: state()['active'] == '2', 'right swipe selects previous')
            desktop_swipe([(130, -2)])
            wait(lambda: state()['active'] == '1', 'right swipe returns to original')
            assert int(state()['revision']) == revision + 4
            wait(lambda: json.loads(layout.read_text())['active'] == 1, 'normal workspace storage drains')
            assert not first_log.read_text()
            assert second_log.read_text().count('swipe begin') == 2
            record('desktop gesture actions use existing workspace rendering and persistence without app delivery')

            destination(second)
            begin('pinch', 2)
            send('pinch', x=1, y=0, scale=1.125, rotation=0)
            expect(second_log, 'pinch begin 2', 'pinch update 1.000 0.000 1.125 0.000')
            send('move', x=1490, y=80)
            expect(second_log, 'pinch begin 2', 'pinch update 1.000 0.000 1.125 0.000', 'pinch end 1')
            end('pinch')
            record('leaving the nested host surface cancels a pinch in the original guest application')

            stop(inner)
            profile = run/'profile'
            lease_profile = SessionProfile(profile)
            try:
                published_layout = profile/'state/workspaces.json'
                published_layout.touch(mode=0o600)
                published_layout.write_text(json.dumps(dict(version=1, active=1, ids=[1, 2], next=3)))
            finally:
                lease_profile.close()
            session_path = run/'session'
            session_log = run/'session.log'
            session = launch(stack, session_log, [ROOT/'scripts/run-session.sh', '--host-wayland',
                             host_socket, '--with-demo', '--session-profile', profile,
                             '--output-dir', session_path], environment(inner_dir))

            def manifest():
                if session.poll() is not None:
                    raise AssertionError(f'normal session exited, see {session_log}')
                try:
                    return json.loads((session_path/'session.json').read_text())
                except (FileNotFoundError, json.JSONDecodeError):
                    return None

            model = wait(manifest, 'normal host Wayland session')
            assert model['host_backend'] == 'wayland' and model['display'] is None
            assert model['host_window'] is None and model['remote'] is None
            assert model['compositor_build']['sha256'] == result['binaries']['product_core']
            guest_control = stack.enter_context(ControlClient(model['runtime']))
            host_target = outer_windows.window(model['compositor_pid'], 'Luma Desktop')
            note = wait(lambda: next((w for w in guest_control.state()['state']['windows']
                                      if w['pid'] == model['demo_pid'] and w['visible']), None),
                        'real Notes is visible in the normal session')

            def visible_notes():
                return next(w['visible'] for w in guest_control.state()['state']['windows'] if w['id'] == note['id'])

            move(8, 150)
            desktop_swipe([(-120, 3)])
            wait(lambda: state()['active'] == '2' and not visible_notes(),
                 'native swipe changes desktop and hides the real Notes window')
            desktop_swipe([(120, 3)])
            wait(lambda: state()['active'] == '1' and visible_notes(),
                 'opposite native swipe restores the real Notes window')
            assert not (session_path/'backend-display.json').exists()
            record('the standard launcher nests directly on Wayland and gestures switch the real desktop with Notes')

        assert before == [path_identity(path) for path in reference]
        assert all(digest(ROOT/name) == value for name, value in result['source_sha256'].items())
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (run/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
