#!/usr/bin/env python3
"""Kill only owned XWayland during active clipboard transfers; verify native survival.

Each case runs in a separate process. After the server dies that process makes
no further Xlib calls, including XCloseDisplay: Xlib's fatal I/O handler would
otherwise prevent recording the compositor failure and completing cleanup.
"""
import argparse
import array
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import termios
import time
import traceback

from control_client import ControlClient
from selection_fixture import SelectionFixture, build_client
from validation import wait
from validation_dock import activate_window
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
    result = dict(case=args.case, scope='owned XWayland crash with an active clipboard FD', checks=[])
    session = process = control = raw = fixture = None
    fault_sent = False
    server_pidfd = supervisor_pidfd = None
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
        notes = wait(lambda:window('Luma Notes'), 'mapped native Notes')
        ev('windowfocus', '--sync', session['host_window'])
        raw = X11Selection(session['xwayland_display'], session['xwayland_authority'])
        fixture = SelectionFixture(args.binary, session, run)
        result['fixture_pid'] = fixture.process.pid
        native = wait(lambda:window('Luma Selection Probe'), 'mapped native clipboard fixture')
        wait(lambda: (run/'shell-state.json').is_file(), 'Shell has published its Dock state')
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

        result['before_crash'] = before
        # Keep the raw owner/requestor connection alive until the actual crash.
        # Closing it here would send DestroyNotify and test ordinary cleanup.
        signal.pidfd_send_signal(server_pidfd, signal.SIGKILL)
        fault_sent = True
        result['fault'] = dict(signal='SIGKILL', pid=session['xwayland_pid'], pidfd=True)
        wait(lambda:not live(session['xwayland_pid']), 'owned XWayland exit', 5)
        wait(lambda:'XWayland disconnected' in (run/'compositor.log').read_text()
             or not live(session['compositor_pid']), 'XWM disconnect callback', 5)
        result['core_alive_before_resume'] = live(session['compositor_pid'])
        if args.case == 'incoming':
            try:
                fixture.command('read', timeout=2)
            except Exception as error:
                result['resume_error'] = repr(error)
        deadline = time.monotonic()+2
        while time.monotonic() < deadline:
            after = read_state(fixture.path)
            ended = (after.get('receive', {}).get('eof', False) if args.case=='incoming'
                     else after.get('send', {}).get('active', 1)==0)
            if ended or not live(session['compositor_pid']) or fixture.process.poll() is not None:
                break
            time.sleep(.02)
        result['after_crash'] = read_state(fixture.path)
        result['core_alive_after_resume'] = live(session['compositor_pid'])
        record('native clipboard FD terminates after the X11 server disappears', ended,
               native_state=result['after_crash'].get('receive' if args.case=='incoming' else 'send'))
        if args.case == 'incoming' and (run/'partial.bin').exists():
            data = (run/'partial.bin').read_bytes()
            result['partial_data'] = dict(bytes=len(data), sha256=hashlib.sha256(data).hexdigest(),
                                          prefix_matches=data==payload[:len(data)])
        try:
            started = time.monotonic()
            control.state()
            elapsed = time.monotonic()-started
            control_ok = elapsed < .3 and live(session['compositor_pid'])
            record('compositor control still responds after transfer cleanup', control_ok, seconds=elapsed)
            activate(notes)
            ev('mousemove', notes['x']+100, notes['y']+180, 'click', 1, 'key', 'ctrl+End')
            ev('type', '--clearmodifiers', 'after-xwm-crash')
            wait(lambda:(run/'input.txt').exists() and (run/'input.txt').read_text()=='after-xwm-crash',
                 'real native keyboard input after XWayland crash', 2)
            record('native Notes accepts real keyboard input after XWayland and clipboard cleanup', True)
        except Exception as error:
            result['post_crash_error'] = repr(error)
            record('compositor and real native input survive the XWayland transfer crash', False, error=repr(error))
        result['passed'] = all(check['passed'] for check in result['checks'])
    except Exception as error:
        result.update(passed=False, error=repr(error), traceback=traceback.format_exc())
    finally:
        if control:
            try:
                control.close()
            except OSError:
                pass
        if fixture:
            result['fixture_exit_code'] = fixture.close()
        if raw and not fault_sent:
            raw.close()
        result['xlib_close_skipped_after_server_death'] = fault_sent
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
            result['passed'] = result.get('passed',False) and result['cleanup'] and result.get('fixture_exit_code')==0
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
    run = args.output_dir or ROOT/'.local/verification'/f'xwm-selection-crash-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True, exist_ok=False, mode=0o700)
    build = run/'client-build'
    paths = [Path(__file__), ROOT/'scripts/x11_selection_client.py', ROOT/'scripts/x11_test_client.py',
             ROOT/'scripts/selection_fixture.py', ROOT/'scripts/validation_dock.py', ROOT/'tests/clients/selection_protocol.c',
             ROOT/'scripts/run-session.py', ROOT/'scripts/application_service.py',
             ROOT/'scripts/application_process.py', ROOT/'scripts/application_model.py',
             ROOT/'scripts/desktop_catalog.py', ROOT/'shell/main.py', ROOT/'shell/Shell.qml',
             ROOT/'dependencies/smithay/source.json',
             *sorted((ROOT/'dependencies/smithay').glob('*.patch')),
             *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    hashes = lambda:{str(path.relative_to(ROOT)):hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    result = dict(scope='incoming and outgoing active INCR during owned XWayland SIGKILL',
                  source_sha256=hashes(), cases=[])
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
    result['passed'] = all(case['passed'] for case in result['cases']) and result['sources_unchanged']
    (run/'result.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2), flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
