#!/usr/bin/env python3
"""Gracefully close a private compositor with paused XWayland and active INCR.

The native clipboard fixture and server belong to this test session. Each
child stops using Xlib before shutdown, observes the reader join and transfer
cleanup, then verifies that the session supervisor reclaims its processes.
"""
import argparse
import array
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import select
import subprocess
import sys
import termios
import time
import traceback

from application_model import process_start
from control_client import ControlClient
from selection_fixture import SelectionFixture, build_client
from validation import wait
from validation_dock import activate_window
from validation_xwm_shutdown import observe_xwm_shutdown
from x11_selection_client import X11Selection

ROOT = Path(__file__).resolve().parents[1]


def live(pid):
    try:
        return Path('/proc', str(pid), 'stat').read_text().rsplit(') ', 1)[1].split()[0] != 'Z'
    except FileNotFoundError:
        return False


def read_state(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def pipe_pending(pid):
    """Observe our fixture's read pipes without consuming any selection bytes."""
    values = []
    for path in Path('/proc', str(pid), 'fd').iterdir():
        try:
            identity = os.readlink(path)
            if not identity.startswith('pipe:'):
                continue
            info = Path('/proc', str(pid), 'fdinfo', path.name).read_text()
            flags = int(next(line.split()[1] for line in info.splitlines() if line.startswith('flags:')), 8)
            if flags & os.O_ACCMODE != os.O_RDONLY:
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                count = array.array('i', [0])
                fcntl.ioctl(fd, termios.FIONREAD, count, True)
                if count[0]:
                    values.append(dict(fd=int(path.name), pipe=identity, bytes=count[0]))
            finally:
                os.close(fd)
        except FileNotFoundError:
            continue
    return values


def case_main(args):
    run = args.output_dir.resolve()
    result = dict(case=args.case, scope='graceful compositor close with stopped XWayland and active clipboard FD', checks=[])
    session = process = control = raw = fixture = None
    fault_sent = False
    server_pidfd = supervisor_pidfd = core_pidfd = None
    server_paused = False
    display_paths = {}

    def record(name, passed, **values):
        result['checks'].append(dict(name=name, passed=bool(passed), **values))

    try:
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--with-demo', '--with-x11',
            '--output-dir', str(run)], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError('Session exited before its manifest: '+process.communicate()[0].decode(errors='replace'))
            return (run/'session.json').exists()
        wait(ready, 'private session', 40)
        session = read_state(run/'session.json')
        result['compositor_build'] = session['compositor_build']
        if args.expected_compositor_sha256:
            assert session['compositor_build']['sha256'] == args.expected_compositor_sha256, session['compositor_build']
        server_pidfd = os.pidfd_open(session['xwayland_pid'])
        core_pidfd = os.pidfd_open(session['compositor_pid'])
        result['running_compositor_sha256'] = hashlib.sha256(Path('/proc', str(session['compositor_pid']), 'exe').read_bytes()).hexdigest()
        assert result['running_compositor_sha256'] == session['compositor_build']['sha256']
        supervisor_pidfd = os.pidfd_open(session['session_pid'])
        for key in ('display', 'xwayland_display'):
            number = session[key].split(':',1)[1].split('.',1)[0]
            for path in (Path('/tmp/.X11-unix','X'+number), Path('/tmp','.X'+number+'-lock')):
                stat = path.stat()
                display_paths[path] = (stat.st_dev, stat.st_ino, stat.st_uid)
        control = ControlClient(session['runtime'])
        def windows():
            return control.state()['state']['windows']
        def window(title):
            return next((w for w in windows() if w['title']==title and w['mapped'] and w['buffer']), None)
        def ev(*values):
            subprocess.run(['xdotool', *map(str, values)], env=dict(os.environ, DISPLAY=session['display'],
                XAUTHORITY=session['xauthority']), check=True, capture_output=True, timeout=5)
        def activate(value):
            result.setdefault('dock_input', []).append(activate_window(control, run, value['id'], ev))
        def requested(target):
            atom = raw.atom(target)
            return wait(lambda:raw.take(30, lambda value:value.target==atom), 'selection request '+target)
        x11 = wait(lambda:window('Luma X11 Probe'), 'mapped X11 window')
        ev('windowfocus', '--sync', session['host_window'])
        raw = X11Selection(session['xwayland_display'], session['xwayland_authority'])
        fixture = SelectionFixture(args.binary, session, run)
        result['fixture_pid'] = fixture.process.pid
        native = wait(lambda:window('Luma Selection Probe'), 'mapped native clipboard fixture')
        mime = 'application/x-luma-selection-crash'

        if args.case == 'incoming':
            owner = raw.create('Crash test selection owner')
            activate(x11)
            generation = control.request('metrics')['clipboard_generation']
            raw.own(owner)
            raw.targets(requested('TARGETS'), [mime])
            wait(lambda:control.request('metrics')['clipboard_generation']>generation, 'X11 offer')
            activate(native)
            wait(lambda:mime in fixture.state().get('mimes', []), 'native offer')
            destination = run/'partial.bin'
            fixture.command('receive', mime, destination, 1)
            request = requested(mime)
            capacity = fixture.state()['receive']['pipe_capacity']
            payload = b'q'*max(65536, capacity*2)
            raw.start_incr(request, len(payload)+1)
            wait(lambda:raw.deleted(request), 'initial INCR header acknowledgement')
            raw.change(request.requestor, request.property, request.target, payload)
            pending = wait(lambda:pipe_pending(fixture.process.pid), 'bytes waiting in paused native pipe')
            time.sleep(.1)
            assert not raw.deleted(request), 'Owner was acknowledged before the native consumer resumed'
            before = fixture.state()
            assert before['receive']['bytes']==0 and not before['receive']['reading']
            record('incoming INCR is active with bytes in the paused native pipe and no chunk acknowledgement',
                   True, pipe_capacity=capacity, pipe_pending=pending, chunk_bytes=len(payload))
        else:
            source = run/'source.bin'
            source.write_bytes(bytes(range(256))*4096)
            activate(native)
            ev('key', 'a')
            wait(lambda:fixture.state().get('input_serial', 0)>0, 'real source input serial')
            generation = control.request('metrics')['clipboard_generation']
            fixture.command('offer', mime, source)
            wait(lambda:control.request('metrics')['clipboard_generation']>generation, 'native offer publication')
            requestor = raw.create('Crash test selection requestor')
            activate(x11)
            raw.convert(requestor, mime)
            response = wait(lambda:raw.take(31, lambda value:value.requestor==requestor and value.target==raw.atom(mime)),
                            'outgoing selection response')
            assert response.property
            type_, format_, _ = raw.property_value(requestor, response.property)
            assert type_==raw.atom('INCR') and format_==32
            wait(lambda:fixture.state()['send']['blocked'], 'source backpressure while X11 withholds ACK')
            before = fixture.state()
            time.sleep(.1)
            assert fixture.state()['send']['bytes']==before['send']['bytes'] < source.stat().st_size
            record('outgoing INCR is active and the native source is blocked while X11 withholds its acknowledgement',
                   True, source_bytes=source.stat().st_size, sent_bytes=before['send']['bytes'])

        result['before_shutdown'] = before
        signal.pidfd_send_signal(server_pidfd, signal.SIGSTOP)
        server_paused = True
        wait(lambda: Path('/proc', str(session['xwayland_pid']), 'stat').read_text()
             .rsplit(') ', 1)[1].split()[0] == 'T', 'owned XWayland stopped', 3)
        fault_sent = True  # No more Xlib calls, even during error cleanup.
        with observe_xwm_shutdown(session['compositor_pid'], session['xwayland_pid'],
                                  run/'xwm-shutdown-threads.log') as evidence:
            started = time.monotonic()
            signal.pidfd_send_signal(core_pidfd, signal.SIGTERM)
            exited = bool(select.select([core_pidfd], [], [], 2)[0])
            elapsed = time.monotonic()-started
            workers = evidence() if exited else None
        # Core now retires its owned XWayland after joining the XWM workers.
        # A paused process can disappear between the Core exit and this sample.
        try:
            server_state = Path('/proc', str(session['xwayland_pid']), 'stat').read_text().rsplit(') ', 1)[1].split()[0]
        except FileNotFoundError:
            assert select.select([server_pidfd], [], [], 0)[0], 'the original XWayland must actually be gone'
            server_state = 'retired'
        result['fault'] = dict(core_signal='SIGTERM', server_signal='SIGSTOP',
                               core_pid=session['compositor_pid'], server_pid=session['xwayland_pid'], pidfd=True)
        record('core exits within two seconds without resuming its paused X11 server',
               exited and server_state in ('T', 'Z', 'X', 'retired'), seconds=elapsed, server_state=server_state)
        assert exited, 'Compositor did not finish local XWM shutdown within 2 seconds'
        log = (run/'compositor.log').read_text()
        passed = workers.pop('passed')
        record('both XWM lifecycle workers are absent at the live Core shutdown breakpoint',
               passed and 'panicked at' not in log, **workers)
        output, _ = process.communicate(timeout=12)
        (run/'launcher.log').write_bytes(output)
        # Direct SIGTERM to the core is an unexpected child exit for the
        # supervisor. It reports failure after cleanup even when core exits 0.
        expected_exit = f"Core process {ROOT/'target/debug/luma-compositor'} exited: 0"
        core_exit_zero = expected_exit in output.decode(errors='replace')
        record('session supervisor reclaims the still-stopped XWayland',
               not Path('/proc', str(session['xwayland_pid'])).exists() and process.returncode == 1 and core_exit_zero,
               seconds=time.monotonic()-started, session_exit_code=process.returncode,
               supervisor_observed_core_exit_zero=core_exit_zero)
        result['passed'] = all(check['passed'] for check in result['checks'])
    except Exception as error:
        result.update(passed=False, error=repr(error), traceback=traceback.format_exc())
    finally:
        if server_paused and server_pidfd is not None:
            try:
                signal.pidfd_send_signal(server_pidfd, signal.SIGCONT)
            except ProcessLookupError:
                pass
        if core_pidfd is not None:
            os.close(core_pidfd)
        if control:
            try:
                control.close()
            except OSError:
                pass
        if fixture:
            result['fixture_exit_code'] = fixture.close()
        if raw and not fault_sent:
            raw.close()
        result['xlib_calls_stopped_before_shutdown'] = fault_sent
        if process:
            # A core crash already sends the supervisor into its finally block.
            # Let that finish, and never kill its D-Bus group during cleanup.
            if process.poll() is None and (session is None or live(session['compositor_pid'])):
                if supervisor_pidfd is not None:
                    try:
                        signal.pidfd_send_signal(supervisor_pidfd, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                else:
                    os.killpg(process.pid, signal.SIGTERM)
            try:
                output, _ = process.communicate(timeout=20)
                result['session_exit_code'] = process.returncode
                result['supervisor_output'] = output.decode(errors='replace')[-8192:]
            except subprocess.TimeoutExpired:
                result['cleanup_error'] = 'Session supervisor did not finish within 20 seconds'
                result['passed'] = False
        if server_pidfd is not None:
            os.close(server_pidfd)
        if supervisor_pidfd is not None:
            os.close(supervisor_pidfd)
        if session:
            pids = [value for key,value in session.items() if key.endswith('_pid') and isinstance(value,int)]
            if fixture:
                pids.append(fixture.process.pid)
            def owned_path_exists(path, identity):
                try:
                    stat = path.stat()
                    return (stat.st_dev, stat.st_ino, stat.st_uid)==identity
                except FileNotFoundError:
                    return False
            def cleaned():
                return (not Path(session['runtime']).exists()
                    and all(not Path('/proc',str(pid)).exists() for pid in pids)
                    and all(not owned_path_exists(path, identity) for path,identity in display_paths.items()))
            deadline = time.monotonic()+2
            while not cleaned() and time.monotonic() < deadline:
                time.sleep(.02)
            result['cleanup'] = cleaned()
            result['owned_pids'] = pids
            result['remaining_pids'] = [pid for pid in pids if Path('/proc',str(pid)).exists()]
            result['remaining_owned_display_paths'] = [str(path) for path,identity in display_paths.items() if owned_path_exists(path,identity)]
            # The client reports transport loss when its Wayland compositor exits.
            result['passed'] = (result.get('passed',False) and result['cleanup']
                                and result.get('fixture_exit_code') in (0, 5, 7, 8))
        log = run/'compositor.log'
        if log.exists():
            result['compositor_tail'] = '\n'.join(line[:1000] for line in log.read_text(errors='replace').splitlines()[-80:])[-12000:]
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps({key:result.get(key) for key in ('case','passed','checks','error','post_crash_error','cleanup')}, indent=2), flush=True)
    return 0 if result.get('passed') else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=('incoming','outgoing'))
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--binary', type=Path)
    parser.add_argument('--expected-compositor-sha256')
    args = parser.parse_args()
    if args.case:
        if not args.output_dir or not args.binary:
            parser.error('--case requires --output-dir and --binary')
        return case_main(args)
    run = args.output_dir or ROOT/'.local/verification'/f'xwm-shutdown-transfer-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True, exist_ok=False, mode=0o700)
    build = run/'client-build'
    paths = [Path(__file__), ROOT/'scripts/x11_selection_client.py', ROOT/'scripts/x11_test_client.py',
             ROOT/'scripts/selection_fixture.py', ROOT/'scripts/validation_dock.py',
             ROOT/'scripts/validation_xwm_shutdown.py',
             ROOT/'tests/clients/selection_protocol.c',
             ROOT/'scripts/run-session.py', ROOT/'scripts/application_service.py',
             ROOT/'scripts/application_process.py', ROOT/'scripts/application_model.py',
             ROOT/'scripts/desktop_catalog.py', ROOT/'shell/main.py', ROOT/'shell/Shell.qml',
             ROOT/'dependencies/smithay/source.json',
             *sorted((ROOT/'dependencies/smithay').glob('*.patch')),
             *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    hashes = lambda:{str(path.relative_to(ROOT)):hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    result = dict(scope='incoming and outgoing active INCR during local compositor shutdown with stopped XWayland',
                  source_sha256=hashes(), cases=[])
    reference_start = {str(pid):process_start(pid) for pid in (4011, 4870)}
    result['reference_process_start'] = reference_start
    (run/'verification-script.py').write_bytes(Path(__file__).read_bytes())
    binary = build_client(build)
    result['client_build'] = read_state(build/'selection-build.json')
    print(str(run), flush=True)
    for case in ('incoming','outgoing'):
        command = [sys.executable, str(Path(__file__).resolve()), '--case', case, '--output-dir', str(run/case), '--binary', str(binary)]
        if args.expected_compositor_sha256:
            command += ['--expected-compositor-sha256', args.expected_compositor_sha256]
        with (run/f'{case}-driver.log').open('wb') as output:
            child = subprocess.run(command, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT)
        state = read_state(run/case/'result.json')
        result['cases'].append(dict(case=case, returncode=child.returncode, result=str(run/case/'result.json'),
                                   passed=state.get('passed',False), cleanup=state.get('cleanup',False)))
        print(json.dumps(result['cases'][-1]), flush=True)
    result['sources_unchanged'] = hashes()==result['source_sha256']
    result['reference_processes_unchanged'] = {str(pid):process_start(pid) for pid in (4011, 4870)} == reference_start
    result['passed'] = (all(case['passed'] for case in result['cases']) and result['sources_unchanged']
                        and result['reference_processes_unchanged'])
    (run/'result.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2), flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
