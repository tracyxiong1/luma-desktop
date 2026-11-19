#!/usr/bin/env python3
"""Deterministic private XWM RandR pause and shutdown checks.

A real primary-output change is observed by an independent Xlib client while
the compositor is stopped. XWayland is then stopped, and a debugger backtrace
must prove the compositor's reader reached the RandR reply before measurement.
Each invocation owns one session. The shutdown case never calls Xlib after
termination begins, since Xlib's fatal I/O handler would bypass Python cleanup.
"""
import argparse
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import threading
import time
import traceback

from application_model import process_start
from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window
from x11_selection_client import Event, X11Selection

ROOT = Path(__file__).resolve().parents[1]
CONTROL_LIMIT_SECONDS = .3
SHUTDOWN_LIMIT_SECONDS = 2


class OutputChange(C.Structure):
    _fields_ = [('type', C.c_int), ('serial', C.c_ulong), ('send_event', C.c_int),
                ('display', C.c_void_p), ('window', C.c_ulong), ('subtype', C.c_int),
                ('output', C.c_ulong), ('crtc', C.c_ulong), ('mode', C.c_ulong),
                ('rotation', C.c_ushort), ('connection', C.c_ushort), ('subpixel_order', C.c_ushort)]


class ClientMessage(C.Structure):
    _fields_ = [('type', C.c_int), ('serial', C.c_ulong), ('send_event', C.c_int),
                ('display', C.c_void_p), ('window', C.c_ulong), ('message_type', C.c_ulong),
                ('format', C.c_int), ('data', C.c_long * 5)]


class RandrPeer(X11Selection):
    def __init__(self, display, authority):
        super().__init__(display, authority)
        self.randr = C.CDLL('libXrandr.so.2')
        signatures = {
            'XRRQueryExtension': ([C.c_void_p, C.POINTER(C.c_int), C.POINTER(C.c_int)], C.c_int),
            'XRRSelectInput': ([C.c_void_p, C.c_ulong, C.c_int], None),
            'XRRGetOutputPrimary': ([C.c_void_p, C.c_ulong], C.c_ulong),
            'XRRSetOutputPrimary': ([C.c_void_p, C.c_ulong, C.c_ulong], None),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.randr, name)
            function.argtypes, function.restype = arguments, result
        event = C.c_int()
        error = C.c_int()
        assert self.randr.XRRQueryExtension(self.display, C.byref(event), C.byref(error))
        self.event_base = event.value
        self.randr.XRRSelectInput(self.display, self.root, 1 << 2)  # RROutputChangeNotifyMask
        self.sync()

    def primary(self):
        return self.randr.XRRGetOutputPrimary(self.display, self.root)

    def set_primary(self, output):
        self.randr.XRRSetOutputPrimary(self.display, self.root, output)
        self.sync()

    def output_events(self):
        result = []
        while self.x.XPending(self.display):
            event = Event()
            self.x.XNextEvent(self.display, C.byref(event))
            if event.type == self.event_base + 1:  # RRNotify
                output = OutputChange.from_buffer_copy(event)
                if output.subtype == 1:  # RRNotify_OutputChange
                    result.append(dict(type=output.type, serial=output.serial,
                                       synthetic=bool(output.send_event), window=output.window,
                                       subtype=output.subtype, output=output.output))
        return result

    def trigger(self, window, atom, count):
        for index in range(count):
            value = ClientMessage(33, 0, 1, self.display, window, atom, 32, (C.c_long * 5)(index, 0, 0, 0, 0))
            event = Event()
            C.memmove(C.byref(event), C.byref(value), C.sizeof(value))
            assert self.x.XSendEvent(self.display, window, 0, 0, C.byref(event))
        self.sync()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def hashes():
    paths = [Path(__file__).resolve(), ROOT/'Cargo.toml', ROOT/'Cargo.lock',
             ROOT/'scripts/run-session.sh', ROOT/'scripts/run-session.py', ROOT/'scripts/env.sh',
             ROOT/'scripts/application_model.py', ROOT/'scripts/application_service.py',
             ROOT/'scripts/application_process.py', ROOT/'scripts/desktop_catalog.py',
             ROOT/'scripts/display_lease.py', ROOT/'scripts/control_client.py', ROOT/'scripts/validation.py',
             ROOT/'scripts/validation_dock.py',
             ROOT/'scripts/capture.py', ROOT/'scripts/x11_test_client.py', ROOT/'scripts/x11_selection_client.py',
             ROOT/'scripts/compat-bin/Xwayland', ROOT/'scripts/qt_runtime.py',
             ROOT/'shell/main.py', ROOT/'shell/Probe.qml', ROOT/'shell/Shell.qml',
             ROOT/'tests/clients/gtk_probe.py', ROOT/'tests/clients/x11_source_drop.rs',
             ROOT/'dependencies/smithay/source.json',
             *sorted((ROOT/'dependencies/smithay').glob('*.patch')),
             *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    return {str(path.relative_to(ROOT)): digest(path) for path in paths}


def path_identity(path):
    try:
        value = path.stat()
        return [value.st_dev, value.st_ino, value.st_uid]
    except FileNotFoundError:
        return None


def proc_state(pid):
    try:
        return Path('/proc', str(pid), 'stat').read_text().rsplit(') ', 1)[1].split()[0]
    except FileNotFoundError:
        return None


def build_drop_fixture(directory):
    """Resolve the current executable's exact Cargo dependency, not latest mtime."""
    executable = ROOT/'target/debug/luma-compositor'
    artifacts = [path for path in (ROOT/'target/debug/deps').glob('luma_compositor-*')
                 if path.is_file() and path.samefile(executable)]
    assert len(artifacts) == 1, 'Cannot identify current core artifact by inode'
    artifact_id = artifacts[0].name.rsplit('-', 1)[1]
    fingerprint = ROOT/'target/debug/.fingerprint'/f'luma-compositor-{artifact_id}'/'bin-luma-compositor.json'
    metadata = json.loads(fingerprint.read_text())
    dependency_hash = next(dep[3] for dep in metadata['deps'] if dep[1] == 'smithay')
    dependencies = []
    for path in (ROOT/'target/debug/.fingerprint').glob('smithay-*/lib-smithay'):
        if int.from_bytes(bytes.fromhex(path.read_text()), 'little') == dependency_hash:
            suffix = path.parent.name.rsplit('-', 1)[1]
            library = ROOT/'target/debug/deps'/f'libsmithay-{suffix}.rlib'
            if library.is_file():
                dependencies.append(library)
    assert len(dependencies) == 1, 'Cannot identify exact linked Smithay rlib'
    library = dependencies[0]
    directory.mkdir(parents=True)
    binary = directory/'x11-source-drop'
    command = ['bash', '-c', 'source "$1"; shift; exec rustc "$@"', 'luma-fixture-build', str(ROOT/'scripts/env.sh'),
               '--edition=2021', '-g', '--crate-name', 'luma_x11_source_drop',
               str(ROOT/'tests/clients/x11_source_drop.rs'), '--extern', f'smithay={library}',
               '-L', f'dependency={ROOT}/target/debug/deps', '-L', f'native={ROOT}/.local/sysroot/usr/lib/x86_64-linux-gnu',
               '-o', str(binary)]
    completed = subprocess.run(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
    (directory/'build.log').write_bytes(completed.stdout)
    assert completed.returncode == 0, f'Independent fixture build failed; see {directory}/build.log'
    return binary, dict(binary=str(binary), sha256=digest(binary), smithay_rlib=str(library.relative_to(ROOT)),
                        smithay_rlib_sha256=digest(library), core_fingerprint=str(fingerprint.relative_to(ROOT)),
                        core_fingerprint_sha256=digest(fingerprint), build_command=command)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=('randr', 'shutdown', 'source-drop'), default='randr')
    parser.add_argument('--drop-policy', choices=('legacy', 'shutdown'), default='shutdown')
    parser.add_argument('--reader-state', choices=('event', 'reply', 'channel-full'), default='event')
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--expected-compositor-sha256')
    args = parser.parse_args()
    suffix = f'-{args.drop_policy}-{args.reader_state}' if args.case == 'source-drop' else ''
    run = (args.output_dir or ROOT/'.local/verification'/
           f'xwm-{args.case}{suffix}-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}').resolve()
    if run.exists():
        raise FileExistsError(run)
    references = {str(pid): process_start(pid) for pid in (4011, 4870)}
    result = dict(case=args.case, scope=__doc__, source_sha256=hashes(), reference_process_start=references,
                  gpu_validation=False, checks=[], stages=[], randr_read_proven=False,
                  control_limit_seconds=CONTROL_LIMIT_SECONDS, shutdown_limit_seconds=SHUTDOWN_LIMIT_SECONDS,
                  limitations=['The RandR notification path; public cursor/RandR APIs are outside this check',
                               'Private Xvfb/Mesa software output; debugger timings are excluded from response timings'])
    if args.case == 'source-drop':
        result.update(drop_policy=args.drop_policy, reader_state=args.reader_state)
    process = session = control = raw = fixture = None
    supervisor_fd = core_fd = server_fd = fixture_fd = None
    timer = None
    timer_fired = threading.Event()
    display_paths = {}
    shutdown_started = False
    current_check = 'private session startup'

    def save():
        (run/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')

    def record(name, passed=True, **values):
        result['checks'].append(dict(name=name, passed=bool(passed), **values))
        save()
        print(f'{"PASS" if passed else "FAIL"}: {name}', flush=True)

    def send(fd, value):
        try:
            signal.pidfd_send_signal(fd, value)
            return True
        except ProcessLookupError:
            return False

    def disarm():
        nonlocal timer
        if timer:
            timer.cancel()
            timer.join()
            timer = None

    def arm(seconds):
        nonlocal timer
        disarm()

        def rescue():
            timer_fired.set()
            for fd in (server_fd, core_fd, fixture_fd):
                if fd is not None:
                    send(fd, signal.SIGCONT)

        timer = threading.Timer(seconds, rescue)
        timer.start()

    try:
        if args.case == 'source-drop':
            binary, result['drop_fixture_build'] = build_drop_fixture(ROOT/'.local'/('build-'+run.name))
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--with-demo', '--with-x11',
                                    '--output-dir', str(run)], cwd=ROOT, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, start_new_session=True)

        def ready():
            if process.poll() is not None:
                raise RuntimeError('Session exited before manifest: '+process.communicate()[0].decode(errors='replace'))
            return (run/'session.json').exists()

        wait(ready, 'owned XWayland session', 40)
        session = json.loads((run/'session.json').read_text())
        assert session['display'] != ':1' and session['xwayland_display'] != ':1'
        assert not {session['compositor_pid'], session['xwayland_pid']} & {4011, 4870}
        result.update(compositor_build=session['compositor_build'], qt_build=session['qt_build'],
                      running_compositor_sha256=digest(Path('/proc', str(session['compositor_pid']), 'exe')),
                      running_xwayland_sha256=digest(Path('/proc', str(session['xwayland_pid']), 'exe')))
        assert result['running_compositor_sha256'] == session['compositor_build']['sha256']
        if args.expected_compositor_sha256:
            assert result['running_compositor_sha256'] == args.expected_compositor_sha256
        supervisor_fd = os.pidfd_open(session['session_pid'])
        core_fd = os.pidfd_open(session['compositor_pid'])
        server_fd = os.pidfd_open(session['xwayland_pid'])
        for key in ('display', 'xwayland_display'):
            number = session[key].split(':', 1)[1].split('.', 1)[0]
            for path in (Path('/tmp/.X11-unix', 'X'+number), Path('/tmp', '.X'+number+'-lock')):
                if (identity := path_identity(path)) is not None:
                    display_paths[path] = identity
        (run/'verification-script.py').write_bytes(Path(__file__).read_bytes())
        if args.case == 'source-drop':
            (run/'x11_source_drop.rs').write_bytes((ROOT/'tests/clients/x11_source_drop.rs').read_bytes())
        control = ControlClient(session['runtime'])

        def state():
            return control.state()['state']

        def window(pid):
            return next((w for w in state()['windows'] if w['pid'] == pid and w['mapped'] and w['buffer']), None)

        def ev(*values):
            with (run/'input.jsonl').open('a') as log:
                log.write(json.dumps(dict(time_ns=time.monotonic_ns(), args=list(values)))+'\n')
            subprocess.run(['xdotool', *map(str, values)], check=True, capture_output=True, timeout=5,
                           env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))

        def note():
            try:
                return json.loads((run/'qt-ime.json').read_text())
            except FileNotFoundError:
                return {}

        def mark(name, **values):
            result['stages'].append(dict(name=name, time_ns=time.monotonic_ns(),
                                         core_state=proc_state(session['compositor_pid']),
                                         server_state=proc_state(session['xwayland_pid']), **values))
            save()

        def stack(name, pid=None):
            pid = pid or session['compositor_pid']
            started = time.monotonic()
            completed = subprocess.run(['gdb', '-q', '-nx', '-nh', '-batch',
                                        '-iex', 'set debuginfod enabled off',
                                        '-iex', 'set auto-load python-scripts off',
                                        '-ex', 'set pagination off', '-ex', 'set print frame-arguments none',
                                        '-p', str(pid), '-ex', 'thread apply all bt 30',
                                        '-ex', 'detach'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       timeout=10, check=False)
            value = completed.stdout.decode(errors='replace')
            (run/name).write_text(value)
            mark('debugger snapshot', file=name, pid=pid, seconds=time.monotonic()-started, returncode=completed.returncode)
            assert completed.returncode == 0, f'gdb failed; see {name}'
            return value

        x11 = wait(lambda: window(session['x11_pid']), 'mapped X11 fixture')
        notes = wait(lambda: window(session['demo_pid']), 'mapped Notes')
        ev('windowfocus', '--sync', session['host_window'])
        if not notes['active']:
            result['dock_input'] = activate_window(control, run, notes['id'], ev)
        notes = window(session['demo_pid'])
        ev('mousemove', notes['x'] + 90, notes['y'] + 180, 'click', 1)
        wait(lambda: note().get('focused') and window(session['demo_pid'])['active'], 'editable native focus')
        ev('type', '--delay', 20, '--', 'native')
        wait(lambda: note()['text'] == 'native', 'real native input calibration')
        raw = RandrPeer(session['xwayland_display'], session['xwayland_authority'])
        xenv = dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
        if args.case == 'source-drop':
            environment = dict(item.split('=', 1) for item in Path('/proc', str(session['compositor_pid']), 'environ')
                               .read_text().split('\0') if '=' in item)
            environment.update(DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
            environment['LUMA_SOURCE_DROP_STATE_LOG'] = str(run/'source-drop-state.json')
            environment.pop('LUMA_CONTROL_TOKEN', None)
            with (run/'source-drop.stderr').open('wb') as log:
                fixture = subprocess.Popen([str(binary), args.drop_policy, args.reader_state], cwd=ROOT,
                                           env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=log, start_new_session=True, text=True)
            fixture_fd = os.pidfd_open(fixture.pid)
            result['drop_fixture_pid'] = fixture.pid
            result['running_drop_fixture_sha256'] = digest(Path('/proc', str(fixture.pid), 'exe'))

            def fixture_message():
                assert select.select([fixture.stdout], [], [], 3)[0], 'Drop fixture message timeout'
                line = fixture.stdout.readline()
                assert line, f'Drop fixture exited: {fixture.poll()}'
                with (run/'source-drop.jsonl').open('a') as log:
                    log.write(line)
                return json.loads(line)

            fixture_ready = fixture_message()
            assert fixture_ready['phase'] == 'ready'
            result['drop_fixture_ready'] = fixture_ready
        listing = subprocess.check_output(['xrandr', '--query'], env=xenv, text=True, timeout=5)
        (run/'xrandr-initial.txt').write_text(listing)
        outputs = re.findall(r'^(\S+) connected\b', listing, re.MULTILINE)
        assert outputs, listing
        subprocess.run(['xrandr', '--output', outputs[0], '--primary'], env=xenv, capture_output=True, check=True, timeout=5)
        target = raw.primary()
        assert target != 0
        raw.set_primary(0)
        assert raw.primary() == 0
        title = f'RandR pre-fault barrier {os.getpid()}'
        raw.change(x11['x11_id'], raw.atom('_NET_WM_NAME'), raw.atom('UTF8_STRING'), title.encode())
        wait(lambda: window(session['x11_pid'])['title'] == title, 'main loop consumed earlier XWM events')
        raw.output_events()
        result.update(randr_output_name=outputs[0], randr_output_id=target, randr_event_base=raw.event_base)
        mark('primary unset; later title consumed by XWM main loop')

        current_check = 'RandR event queued before paused server; reader stack proves target reply'
        arm(15)
        send(core_fd, signal.SIGSTOP)
        wait(lambda: proc_state(session['compositor_pid']) == 'T', 'owned compositor stopped', 3)
        if fixture:
            send(fixture_fd, signal.SIGSTOP)
            wait(lambda: proc_state(fixture.pid) == 'T', 'owned source fixture stopped', 3)
        raw.set_primary(target)
        events = wait(raw.output_events, 'real RandR OUTPUT_CHANGE observed after XSync', 3)
        assert any(e['output'] == target and not e['synthetic'] for e in events), events
        assert raw.primary() == target
        if fixture and args.reader_state != 'event':
            count = 6 if args.reader_state == 'channel-full' else 1
            raw.trigger(fixture_ready['window'], fixture_ready['trigger_atom'], count)
            mark('fixture trigger events queued while its process is stopped', events=count)
        mark('real primary-output change queued with compositor stopped', observer_events=events)
        send(server_fd, signal.SIGSTOP)
        wait(lambda: proc_state(session['xwayland_pid']) == 'T', 'owned XWayland stopped', 3)
        send(core_fd, signal.SIGCONT)
        if fixture:
            send(fixture_fd, signal.SIGCONT)
        backtrace = stack('randr-reader-stack.txt')
        blocks = re.split(r'\n(?=Thread \d+ )', backtrace)
        worker = next((block for block in blocks if 'xwayland::xwm::prepared::prepare' in block
                       and 'GetOutputPrimaryReply' in block), None)
        assert worker, 'No proven RandR reply in reader stack; timing alone is not acceptance'
        assert proc_state(session['xwayland_pid']) == 'T' and not timer_fired.is_set()
        result.update(randr_read_proven=True, randr_reader_stack=worker)
        record('real RandR notification reaches GetOutputPrimary reply on reader while XWayland is stopped',
               observer_events=events, stack_file='randr-reader-stack.txt')

        if args.case == 'randr':
            current_check = 'native core and input remain responsive during confirmed RandR reply wait'
            arm(1.2)
            started = time.monotonic()
            snapshot = state()
            elapsed = time.monotonic()-started
            still_stopped = proc_state(session['xwayland_pid']) == 'T'
            ok = elapsed < CONTROL_LIMIT_SECONDS and still_stopped and not timer_fired.is_set()
            record('control response during confirmed RandR reply wait', passed=ok, seconds=elapsed,
                   still_stopped=still_stopped, safety_timer_fired=timer_fired.is_set())
            assert ok, result['checks'][-1]
            assert next(w for w in snapshot['windows'] if w['id'] == notes['id'])['active']
            ev('type', '--delay', 0, '--', 'x')
            wait(lambda: note()['text'] == 'nativex', 'exact native input while RandR read waits', .5)
            assert proc_state(session['xwayland_pid']) == 'T' and not timer_fired.is_set()
            record('real Notes input completes while XWayland remains stopped', note=note())
            send(server_fd, signal.SIGCONT)
            disarm()
            title = f'RandR post-recovery barrier {os.getpid()}'
            raw.change(x11['x11_id'], raw.atom('_NET_WM_NAME'), raw.atom('UTF8_STRING'), title.encode())
            wait(lambda: window(session['x11_pid'])['title'] == title, 'main loop passed RandR after recovery')
            assert raw.primary() == target
            record('later XWM title reaches model after RandR resumes', primary=target)
            capture(session['display'], session['xauthority'], run/'randr-recovered.png', session['host_window'])
        elif args.case == 'shutdown':
            current_check = 'graceful compositor shutdown with XWayland indefinitely paused'
            arm(15)
            mark('request compositor SIGTERM while server remains stopped')
            shutdown_started = True
            started = time.monotonic()
            send(core_fd, signal.SIGTERM)
            exited = bool(select.select([core_fd], [], [], SHUTDOWN_LIMIT_SECONDS)[0])
            elapsed = time.monotonic()-started
            stopped = proc_state(session['xwayland_pid']) == 'T'
            record('compositor exits within shutdown budget without resuming XWayland',
                   passed=exited and stopped and not timer_fired.is_set(), seconds=elapsed,
                   core_exited=exited, server_still_stopped=stopped, safety_timer_fired=timer_fired.is_set())
            if not exited:
                stack('shutdown-blocked-stack.txt')
                result['shutdown_blocked'] = True
                send(server_fd, signal.SIGCONT)
                recovered = bool(select.select([core_fd], [], [], 5)[0])
                mark('server resumed after bounded shutdown failure', core_exited=recovered)
            else:
                log = (run/'compositor.log').read_text()
                join_marker = log.find('XWM_LIFECYCLE_WORKERS_JOINED')
                complete_marker = log.find('LUMA_XWM_SHUTDOWN_COMPLETE')
                join_line = next((line for line in log.splitlines() if 'XWM_LIFECYCLE_WORKERS_JOINED' in line), '')
                actual_join = 0 <= join_marker < complete_marker
                record('core shutdown logs prove both lifecycle workers joined before XWM cleanup returns',
                       passed=actual_join, join_marker=join_line,
                       complete_marker=next((line for line in log.splitlines() if 'LUMA_XWM_SHUTDOWN_COMPLETE' in line), ''))
                # Keep the server stopped. The existing session supervisor must
                # bound its own waits and reclaim this unresponsive child.
                output, _ = process.communicate(timeout=12)
                (run/'launcher.log').write_bytes(output)
                record('session supervisor reclaims the still-paused XWayland within bounded cleanup',
                       passed=not Path('/proc', str(session['xwayland_pid'])).exists() and not timer_fired.is_set(),
                       elapsed_seconds=time.monotonic()-started, session_exit_code=process.returncode,
                       safety_timer_fired=timer_fired.is_set())
            disarm()
        else:
            current_check = 'actual X11Source Drop cannot join while its peer is indefinitely paused'
            arm(15)
            before_drop = stack('source-before-drop-stack.txt', fixture.pid)
            fixture_state = json.loads((run/'source-drop-state.json').read_text())
            if args.reader_state == 'event':
                blocked_at_target = 'wait_for_event' in before_drop and 'run_event_thread' in before_drop
            elif args.reader_state == 'reply':
                blocked_at_target = ('GetInputFocusReply' in before_drop and 'prepare_event' in before_drop
                                     and 'run_event_thread' in before_drop and fixture_state['prepared'] == 1)
            else:
                blocked_at_target = ('SyncSender' in before_drop and '::send' in before_drop
                                     and 'run_event_thread' in before_drop and fixture_state['prepared'] == 6)
            assert blocked_at_target, f'{args.reader_state} reader state was not established: {fixture_state}'
            record('direct source reader is in the requested blocking state before drop',
                   reader_state=args.reader_state, fixture_state=fixture_state,
                   stack_file='source-before-drop-stack.txt')
            arm(15)
            fixture.stdin.write('drop\n')
            fixture.stdin.flush()
            assert fixture_message()['phase'] == 'dropping'
            started = time.monotonic()
            try:
                fixture.wait(timeout=SHUTDOWN_LIMIT_SECONDS)
                exited = True
            except subprocess.TimeoutExpired:
                exited = False
            elapsed = time.monotonic()-started
            stopped = proc_state(session['xwayland_pid']) == 'T'
            record('direct X11Source drop returns without waiting for paused XWayland',
                   passed=exited and stopped and not timer_fired.is_set(), seconds=elapsed,
                   fixture_exited=exited, server_still_stopped=stopped, safety_timer_fired=timer_fired.is_set())
            if not exited:
                blocked = stack('source-drop-blocked-stack.txt', fixture.pid)
                result['drop_join_proven'] = ('X11Source' in blocked and '::drop' in blocked
                                               and ('::join' in blocked or 'pthread_clockjoin_ex' in blocked)
                                               and 'run_event_thread' in blocked)
                assert result['drop_join_proven'], 'Fixture wait did not prove the expected Drop/join stack'
                send(server_fd, signal.SIGCONT)
                fixture.wait(timeout=5)
                assert fixture_message()['phase'] == 'dropped'
                record('blocked drop finishes after only the owned XWayland is resumed',
                       fixture_exit_code=fixture.returncode, elapsed_seconds=time.monotonic()-started)
                assert fixture.returncode == 0
            else:
                assert fixture_message()['phase'] == 'dropped'
                fixture_state = json.loads((run/'source-drop-state.json').read_text())
                assert fixture_state['phase'] == 'dropped' and fixture.returncode == 0
                if args.reader_state == 'reply' and args.drop_policy == 'shutdown':
                    assert fixture_state['reply_errors'] == 1, fixture_state
                record('explicit drop completed on the caller and joined its worker',
                       fixture_state=fixture_state, fixture_exit_code=fixture.returncode,
                       server_still_stopped=proc_state(session['xwayland_pid']) == 'T')
            disarm()
        result['passed'] = all(check['passed'] for check in result['checks'])
    except (Exception, KeyboardInterrupt) as error:
        result.update(passed=False, failed_check=current_check, error=str(error), traceback=traceback.format_exc())
    finally:
        disarm()
        for fd in (server_fd, core_fd, fixture_fd):
            if fd is not None:
                send(fd, signal.SIGCONT)
        if fixture:
            if fixture.poll() is None:
                fixture.terminate()
                try:
                    fixture.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    fixture.kill()
                    fixture.wait(timeout=3)
            fixture.stdin.close()
            fixture.stdout.close()
        if raw and not shutdown_started:
            raw.close()
        if control:
            control.close()
        if process:
            if process.poll() is None:
                if supervisor_fd is not None:
                    send(supervisor_fd, signal.SIGTERM)
                else:
                    process.terminate()
            try:
                output, _ = process.communicate(timeout=20)
                result['session_exit_code'] = process.returncode
                run.mkdir(parents=True, exist_ok=True)
                if not (run/'launcher.log').exists():
                    (run/'launcher.log').write_bytes(output)
            except subprocess.TimeoutExpired:
                result['cleanup_error'] = 'Session supervisor exceeded 20-second cleanup deadline'
        for fd in (server_fd, core_fd, supervisor_fd, fixture_fd):
            if fd is not None:
                os.close(fd)
        if session:
            pids = [value for key, value in session.items() if key.endswith('_pid') and isinstance(value, int)]
            pids.append(process.pid)
            if fixture:
                pids.append(fixture.pid)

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
        result['safety_timer_fired'] = timer_fired.is_set()
        result['source_sha256_end'] = hashes()
        result['sources_unchanged'] = result['source_sha256_end'] == result['source_sha256']
        result['reference_processes_unchanged'] = {str(pid): process_start(pid) for pid in (4011, 4870)} == references
        result['passed'] = (result.get('passed', False) and result['cleanup'] and result['sources_unchanged']
                            and result['reference_processes_unchanged'] and not timer_fired.is_set())
        run.mkdir(parents=True, exist_ok=True)
        save()
    print(json.dumps(dict(run=str(run), case=args.case, passed=result['passed'], checks=len(result['checks']),
                          randr_read_proven=result['randr_read_proven'], failed_check=result.get('failed_check'),
                          cleanup=result['cleanup'])), flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
