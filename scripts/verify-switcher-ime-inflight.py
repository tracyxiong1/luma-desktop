#!/usr/bin/env python3
"""Check an ordinary key already sent to paused Fcitx across W09 confirmation.

The private compositor and Fcitx protocol logs, plus Fcitx's Wayland socket
receive queue, distinguish this fault from Luma's unsent IME pending queue.
Only this session's Fcitx is stopped; both real Qt editors remain running.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
import traceback

from application_model import process_start
from capture import capture
from control_client import ControlClient
from validation import unix_socket_inode, verifier_session_env, wait
from validation_dock import activate_window_menu

ROOT = Path(__file__).resolve().parents[1]
KEY = 'x'
EVDEV_KEY = 45
GRAB_KEY = re.compile(r'-> zwp_input_method_keyboard_grab_v2@(\d+)\.key\('
                      r'(\d+),\s*(\d+),\s*(\d+),\s*(\d+)\)')
VIRTUAL_KEY = re.compile(r'-> zwp_virtual_keyboard_v1@(\d+)\.key\('
                         r'(\d+),\s*(\d+),\s*(\d+)\)')
GRAB_MODIFIERS = re.compile(r'-> zwp_input_method_keyboard_grab_v2@(\d+)\.modifiers\('
                            r'(\d+),\s*(\d+),\s*(\d+),\s*(\d+),\s*(\d+)\)')
VIRTUAL_MODIFIERS = re.compile(r'-> zwp_virtual_keyboard_v1@(\d+)\.modifiers\('
                               r'(\d+),\s*(\d+),\s*(\d+),\s*(\d+)\)')


def grab_modifiers(trace):
    return [dict(grab=int(m[1]), serial=int(m[2]), depressed=int(m[3]), latched=int(m[4]),
                 locked=int(m[5]), group=int(m[6]), line=m[0]) for m in GRAB_MODIFIERS.finditer(trace)]


def virtual_boundary(trace, events, modifiers, confirmed, resumed):
    """Only the paused input method's old grab, before any new keymap."""
    grab, = {event['grab'] for event in events + modifiers}
    release = re.search(rf'<- zwp_input_method_keyboard_grab_v2@{grab}\.release,', trace)
    fresh = re.search(r'<- zwp_input_method_v2@\d+\.grab_keyboard,', trace)
    assert release and fresh and release.start() < fresh.start(), 'missing old release or fresh grab'
    old = trace[:release.start()]
    incoming = list(re.finditer(r'<- zwp_virtual_keyboard_v1@(\d+)\.(key|modifiers),\s*\(([\d, ]+)\)', old))
    assert incoming and len({m[1] for m in incoming}) == 1, 'ambiguous old virtual keyboard'
    first = incoming[0].start()
    assert re.search(r'-> wl_keyboard@\d+\.enter\(', old[:first]), 'no destination focus before echo'
    # Keys and masks can match separately even if Shift changes too late.
    sent = re.findall(rf'-> zwp_input_method_keyboard_grab_v2@{grab}\.(key|modifiers)\(', old[:first])
    assert sent == [m[2] for m in incoming], 'virtual keys and modifiers changed order'
    keys = [tuple(map(int, m[3].split(','))) for m in incoming if m[2] == 'key']
    masks = [tuple(map(int, m[3].split(','))) for m in incoming if m[2] == 'modifiers']
    assert keys == [(e['time'], e['key'], e['state']) for e in events], 'incomplete old key echo'
    assert masks == [(m['depressed'], m['latched'], m['locked'], m['group']) for m in modifiers], (
        'missing old modifier change before grab release')
    # A fresh zero mask after the new grab could hide a transient earlier delivery.
    assert not re.search(r'-> wl_keyboard@\d+\.(keymap|key|modifiers)\(', old[first:]), (
        'client received keyboard data during old virtual input')
    before, after = [stage['metrics']['ime_gate']['counters'] for stage in (confirmed, resumed)]
    for key, count in [('virtual_keys_blocked', len(keys)), ('virtual_modifiers_blocked', len(masks))]:
        assert after[key] - before[key] == count, f'unmatched {key}'
    return dict(old_keys=len(keys), old_masks=len(masks), delivered_during_old_echo=0)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def hashes():
    paths = [Path(__file__).resolve(), ROOT/'Cargo.toml', ROOT/'Cargo.lock',
             ROOT/'scripts/run-session.sh', ROOT/'scripts/run-session.py', ROOT/'scripts/env.sh',
             ROOT/'scripts/launch-ime.py', ROOT/'scripts/application_model.py',
             ROOT/'scripts/application_service.py', ROOT/'scripts/application_process.py',
             ROOT/'scripts/desktop_catalog.py', ROOT/'scripts/display_lease.py',
             ROOT/'scripts/control_client.py', ROOT/'scripts/validation.py', ROOT/'scripts/validation_dock.py',
             ROOT/'scripts/capture.py',
             ROOT/'scripts/qt_runtime.py', ROOT/'shell/main.py', ROOT/'shell/Probe.qml', ROOT/'shell/Shell.qml',
             ROOT/'dependencies/ime-host-packages.tsv', ROOT/'dependencies/smithay/source.json',
             *sorted((ROOT/'dependencies/smithay').glob('*.patch')),
             *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    return {str(path.relative_to(ROOT)): digest(path) for path in paths}


def path_identity(path):
    try:
        value = path.stat()
        return [value.st_dev, value.st_ino, value.st_uid]
    except FileNotFoundError:
        return None


def tail(path, offset):
    with path.open('rb') as file:
        file.seek(offset)
        return file.read().decode(errors='replace')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--expected-compositor-sha256')
    parser.add_argument('--case', choices=('ordinary', 'shift'), default='ordinary',
                        help='each invocation owns a new private session; shift adds delayed modifier press/release')
    parser.add_argument('--check-virtual-boundary', action='store_true',
                        help='match blocked Fcitx echoes and client events before the old grab is released')
    args = parser.parse_args()
    run = (args.output_dir or ROOT/'.local/verification'/
           f'switcher-ime-inflight-{args.case}-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}').resolve()
    if run.exists():
        raise FileExistsError(run)
    references = {str(pid): process_start(pid) for pid in (4011, 4870)}
    result = dict(scope='English key sent to paused owned Fcitx before W09 changes real Qt focus', test_case=args.case,
                  source_sha256=hashes(), reference_process_start=references,
                  gpu_validation=False, stages=[], checks=[], inflight_proven=False,
                  limitations=['One ordinary US-layout key and the pinned Fcitx/Qt builds',
                               'Protocol debugging is enabled; timings are not a performance result',
                               'Consumed IME keys, composition commits, and arbitrary input methods are outside this case'])
    process = other = session = control = None
    supervisor_fd = ime_fd = None
    paused = False
    held = set()
    display_paths = {}
    current_check = 'private session startup'

    def save():
        (run/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')

    def record(name, passed=True, **details):
        result['checks'].append(dict(name=name, passed=passed, **details))
        save()
        print(f'{"PASS" if passed else "FAIL"}: {name}', flush=True)

    try:
        environment = dict(os.environ, WAYLAND_DEBUG='server', LUMA_IME_WAYLAND_DEBUG='client')
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--with-demo', '--with-ime',
                                    '--output-dir', str(run)], cwd=ROOT, env=verifier_session_env(environment),
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)

        def session_ready():
            if process.poll() is not None:
                raise RuntimeError('Session exited before readiness: '+process.communicate()[0].decode(errors='replace'))
            return (run/'session.json').exists()

        wait(session_ready, 'private inflight IME session', 40)
        session = read_json(run/'session.json')
        assert session['display'] != ':1'
        assert session['ime_pid'] not in (4011, 4870)
        result.update(compositor_build=session['compositor_build'], qt_build=session['qt_build'],
                      ime_versions=session['ime_versions'],
                      running_compositor_sha256=digest(Path('/proc', str(session['compositor_pid']), 'exe')),
                      running_ime_sha256=digest(Path('/proc', str(session['ime_pid']), 'exe')))
        assert result['running_compositor_sha256'] == session['compositor_build']['sha256']
        if args.expected_compositor_sha256:
            assert result['running_compositor_sha256'] == args.expected_compositor_sha256
        supervisor_fd = os.pidfd_open(session['session_pid'])
        ime_fd = os.pidfd_open(session['ime_pid'])
        number = session['display'].split(':', 1)[1].split('.', 1)[0]
        for path in (Path('/tmp/.X11-unix', 'X'+number), Path('/tmp', '.X'+number+'-lock')):
            if (identity := path_identity(path)) is not None:
                display_paths[path] = identity
        (run/'verification-script.py').write_bytes(Path(__file__).read_bytes())
        control = ControlClient(session['runtime'])

        def state():
            return control.state()['state']

        def metrics():
            return control.request('metrics')

        def note(second=False):
            return read_json(run/('other-ime.json' if second else 'qt-ime.json'))

        def window(pid):
            return next((w for w in state()['windows'] if w['pid'] == pid and w['mapped'] and w['buffer']), None)

        def activate(pid):
            value = wait(lambda: window(pid), 'owned editable window')
            if not value['active']:
                activate_window_menu(control, run, value['id'], ev)
            target = wait(lambda: w if (w := window(pid)) and w['active'] else None, 'core focus changed')
            ev('mousemove', target['x']+100, target['y']+180, 'click', 1)

        def ime_ready():
            value = metrics()
            gate = value['ime_gate']
            return (state()['input_method_keyboard_grabbed'] and gate['pending_keys'] == 0
                    and gate['grab_generation'] >= gate['required_grab_generation'] and value)

        def ev(*values):
            with (run/'input.jsonl').open('a') as log:
                log.write(json.dumps(dict(time_ns=time.monotonic_ns(), args=list(values)))+'\n')
            subprocess.run(['xdotool', *map(str, values)], check=True, capture_output=True, timeout=5,
                           env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))

        def down(key):
            ev('keydown', key)
            held.add(key)

        def up(key):
            ev('keyup', key)
            held.discard(key)

        def tap(key):
            down(key)
            up(key)

        def clean():
            def check():
                value = metrics()
                gate, system = value['ime_gate'], value['system_keys']
                return (gate['pending_keys'] == gate['suppressed_keys'] == value['keyboard_pressed_count']
                        == system['physical_keys'] == system['consumed_keys'] == system['pending_prefix'] == 0
                        and not system['gesture'] and not system['passthrough'] and value)
            return wait(check, 'seat/IME/system key state clear', 5)

        def ime_socket():
            # Retain only this owned process's socket to the private Wayland
            # server. Its other sockets include the grant/control connection.
            output = subprocess.check_output(['ss', '-xnpH'], text=True, timeout=5)
            server = str(Path(session['runtime'])/session['wayland_display'])
            owned = [line for line in output.splitlines()
                     if any(f'pid={pid},' in line for pid in (session['ime_pid'], session['compositor_pid']))]
            server_inodes = {unix_socket_inode(parts[5]) for line in owned if len(parts := line.split()) >= 8
                             and parts[4] == server and f'pid={session["compositor_pid"]},' in line}
            rows = []
            for line in owned:
                parts = line.split()
                if (len(parts) >= 8 and f'pid={session["ime_pid"]},' in line
                        and (parts[6] == server or unix_socket_inode(parts[7]) in server_inodes)):
                    rows.append(dict(recv_queue=int(parts[2]), send_queue=int(parts[3]),
                                     inode=unix_socket_inode(parts[5]), peer_inode=unix_socket_inode(parts[7]),
                                     line=line.strip()))
            if len(rows) != 1:
                (run/'socket-identification-failure.json').write_text(json.dumps(dict(server=server, owned=owned), indent=2)+'\n')
                raise AssertionError(f'Expected exactly one owned Fcitx Wayland socket; found {len(rows)}')
            return rows[0]

        def stage(name):
            value = dict(name=name, time_ns=time.monotonic_ns(), state=state(), metrics=metrics(),
                         origin=note(), destination=note(True), ime_socket=ime_socket(),
                         ime_process_state=Path('/proc', str(session['ime_pid']), 'status').read_text().split('State:', 1)[1].splitlines()[0].strip(),
                         core_log_offset=(run/'compositor.log').stat().st_size,
                         ime_log_offset=(run/'ime.log').stat().st_size)
            result['stages'].append(value)
            save()
            return value

        wait(lambda: state()['shell_connected'] and any(w['app_id'] == 'org.luma.Shell' and w['mapped'] and w['buffer']
                                                     for w in state()['windows']), 'mapped connected Shell')
        ev('windowfocus', '--sync', session['host_window'])
        activate(session['demo_pid'])
        wait(lambda: note().get('focused'), 'original Notes editor')
        wait(ime_ready, 'original IME keyboard grab')
        environment = dict(item.split('=', 1) for item in Path('/proc', str(session['demo_pid']), 'environ')
                           .read_text().split('\0') if '=' in item)
        environment.update(LUMA_IME_STATE_LOG=str(run/'other-ime.json'),
                           LUMA_TEST_INPUT_LOG=str(run/'other-input.txt'), WAYLAND_DEBUG='client')
        with (run/'other.log').open('wb') as log:
            other = subprocess.Popen([str(ROOT/'.local/venv/bin/python'), 'shell/main.py', '--demo'],
                                     cwd=ROOT, env=environment, stdout=log, stderr=log, start_new_session=True)
        result['other_pid'] = other.pid
        activate(other.pid)
        wait(lambda: note(True).get('focused'), 'second actual editor')
        wait(ime_ready, 'destination IME ready')
        ev('type', '--delay', 20, '--', 'destination')
        wait(lambda: note(True)['text'] == 'destination' and not note(True)['preedit'], 'destination English calibration')
        activate(session['demo_pid'])
        wait(lambda: note()['focused'] and ime_ready(), 'origin IME ready')
        ev('type', '--delay', 20, '--', 'origin')
        wait(lambda: note()['text'] == 'origin' and not note()['preedit'], 'origin English calibration')
        clean()
        wait(lambda: ime_socket()['recv_queue'] == 0, 'Fcitx Wayland input drained')
        stage('calibrated editable origin and destination; original grab ready')

        current_check = 'prove the ordinary key is in Fcitx transport and absent from core pending'
        signal.pidfd_send_signal(ime_fd, signal.SIGSTOP)
        paused = True
        wait(lambda: '\nState:\tT' in Path('/proc', str(session['ime_pid']), 'status').read_text(), 'owned Fcitx stopped', 3)
        stopped = stage('owned Fcitx stopped before ordinary key')
        assert stopped['ime_socket']['recv_queue'] == 0, stopped['ime_socket']
        if args.case == 'shift':
            down('Shift_L')
        tap(KEY)
        if args.case == 'shift':
            up('Shift_L')
        expected_keys = ([(42, 1), (EVDEV_KEY, 1), (EVDEV_KEY, 0), (42, 0)] if args.case == 'shift'
                         else [(EVDEV_KEY, 1), (EVDEV_KEY, 0)])

        def sent_pair():
            text = tail(run/'compositor.log', stopped['core_log_offset'])
            events = [dict(grab=int(m[1]), serial=int(m[2]), time=int(m[3]), key=int(m[4]), state=int(m[5]), line=m[0])
                      for m in GRAB_KEY.finditer(text)]
            return events if [(e['key'], e['state']) for e in events] == expected_keys else None

        events = wait(sent_pair, 'server sent exact ordinary key press/release to IME grab', 3)
        wait(lambda: ime_socket()['recv_queue'] > stopped['ime_socket']['recv_queue'], 'key bytes in stopped Fcitx receive queue', 3)
        sent = stage('ordinary key on Fcitx socket before focus switch')
        assert sent['metrics']['ime_gate']['pending_keys'] == 0, sent['metrics']
        assert sent['metrics']['ime_gate']['counters'] == stopped['metrics']['ime_gate']['counters']
        assert sent['origin']['text'] == 'origin' and sent['destination']['text'] == 'destination'
        assert sent['ime_log_offset'] == stopped['ime_log_offset'], 'Stopped Fcitx must not dispatch or echo the key'
        assert sent['ime_process_state'].startswith('T')
        before_switch = tail(run/'compositor.log', stopped['core_log_offset'])
        modifiers = grab_modifiers(before_switch)
        if args.case == 'shift':
            assert [m['depressed'] for m in modifiers] == [1, 0], modifiers
        result.update(inflight_proven=True, sent_grab_key_events=events, sent_grab_modifiers=modifiers)
        (run/'core-before-switch.log').write_text(before_switch)
        record('ordinary press/release reached stopped Fcitx socket; Luma pending remains zero',
               events=events, recv_queue_before=stopped['ime_socket']['recv_queue'],
               recv_queue_after=sent['ime_socket']['recv_queue'])

        current_check = 'W09 confirms another actual editor while Fcitx is still stopped'
        down('Super_L')
        tap('Tab')
        preview = wait(lambda: (s := state()['switcher'])['active'] and s, 'W09 preview while Fcitx stopped', 1)
        selected = next(e for e in preview['entries'] if e['id'] == preview['selected'])
        assert selected['window'] == window(other.pid)['id'], preview
        assert window(session['demo_pid'])['active'] and note()['focused']
        stage('W09 preview retains original editor')
        up('Super_L')
        wait(lambda: window(other.pid)['active'] and note(True)['focused'] and not note()['focused']
             and not state()['switcher']['active'], 'W09 confirms destination editor', 1)
        confirmed = stage('W09 confirmed destination while Fcitx stopped')
        assert confirmed['metrics']['ime_gate']['pending_keys'] == 0
        assert confirmed['origin']['text'] == 'origin' and confirmed['destination']['text'] == 'destination'
        assert confirmed['ime_process_state'].startswith('T')
        assert confirmed['ime_log_offset'] == stopped['ime_log_offset']
        clean()
        (run/'core-before-resume.log').write_text(tail(run/'compositor.log', stopped['core_log_offset']))
        capture(session['display'], session['xauthority'], run/'before-resume.png', session['host_window'])
        record('W09 changes real editor focus without waiting for the stopped Fcitx')

        current_check = 'late virtual ordinary key must not enter the new editor'
        resumed_ns = time.monotonic_ns()
        signal.pidfd_send_signal(ime_fd, signal.SIGCONT)
        paused = False
        result['resume_time_ns'] = resumed_ns
        wait(ime_ready, 'new context input-method grab after resume', 5)
        time.sleep(.3)
        resumed = stage('Fcitx resumed and new editor grab ready')
        ime_trace = tail(run/'ime.log', stopped['ime_log_offset'])
        core_trace = tail(run/'compositor.log', stopped['core_log_offset'])
        (run/'ime-resumed.log').write_text(ime_trace)
        (run/'core-inflight.log').write_text(core_trace)
        echoes = [dict(virtual_keyboard=int(m[1]), time=int(m[2]), key=int(m[3]), state=int(m[4]), line=m[0])
                  for m in VIRTUAL_KEY.finditer(ime_trace)]
        result['resumed_virtual_key_events'] = echoes
        result['resumed_virtual_modifiers'] = [dict(virtual_keyboard=int(m[1]), depressed=int(m[2]),
                                                     latched=int(m[3]), locked=int(m[4]), group=int(m[5]), line=m[0])
                                                for m in VIRTUAL_MODIFIERS.finditer(ime_trace)]
        result['core_protocol_order'] = [dict(line=index, message=line) for index, line in enumerate(core_trace.splitlines(), 1)
                                         if (('zwp_virtual_keyboard_v1@' in line and ('.key,' in line or '.modifiers,' in line))
                                             or ('zwp_input_method_v2@' in line and '.grab_keyboard,' in line)
                                             or ('zwp_input_method_keyboard_grab_v2@' in line and '.release,' in line)
                                             or ('-> wl_keyboard@' in line and any(event in line for event in ('.key(', '.modifiers(', '.enter(', '.leave('))))]
        assert ([(e['time'], e['key'], e['state']) for e in echoes if e['key'] == EVDEV_KEY]
                == [(e['time'], e['key'], e['state']) for e in events if e['key'] == EVDEV_KEY]), echoes
        if args.case == 'shift':
            assert any(m['depressed'] == 1 for m in result['resumed_virtual_modifiers']), result['resumed_virtual_modifiers']
            assert result['resumed_virtual_modifiers'][-1]['depressed'] == 0, result['resumed_virtual_modifiers']
        final_metrics = clean()
        old_character = KEY.upper() if args.case == 'shift' else KEY
        result['outcome'] = ('leaked_to_destination' if resumed['destination']['text'] != 'destination'
                             else 'retained_in_origin' if resumed['origin']['text'] == 'origin'+old_character
                             else 'discarded_after_focus_change' if resumed['origin']['text'] == 'origin'
                             else 'unexpected_origin_change')
        no_leak = resumed['destination']['text'] == 'destination' and not resumed['destination']['preedit']
        origin_valid = resumed['origin']['text'] in ('origin', 'origin'+old_character) and not resumed['origin']['preedit']
        record('late IME virtual key cannot edit the new focus', passed=no_leak and origin_valid,
               origin=resumed['origin'], destination=resumed['destination'], echoes=echoes,
               final_metrics=final_metrics, outcome=result['outcome'], observation_after_ready_ms=300)
        # Check fresh input even if the old character leaked, to distinguish a
        # focus-epoch error from a dead input method or stuck key state.
        current_check = 'fresh ordinary input remains usable after the late return'
        destination_text = note(True)['text']
        ev('type', '--delay', 20, '--', 'fresh')
        wait(lambda: note(True)['text'] == destination_text+'fresh' and not note(True)['preedit'], 'new focus fresh text')
        record('fresh text works and seat/IME/system state clears', final_metrics=clean(), destination=note(True))
        if args.check_virtual_boundary:
            current_check = 'old IME echoes stay off client keyboards until old grab release'
            result['virtual_boundary'] = virtual_boundary(core_trace, events, modifiers, confirmed, resumed)
        capture(session['display'], session['xauthority'], run/'after-resume.png', session['host_window'])
        result['passed'] = all(check['passed'] for check in result['checks'])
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
        if paused and ime_fd is not None:
            try:
                signal.pidfd_send_signal(ime_fd, signal.SIGCONT)
            except ProcessLookupError:
                pass
        if session:
            for key in list(held):
                try:
                    up(key)
                except Exception:
                    pass
        if control:
            control.close()
        if other and other.poll() is None:
            other.terminate()
            try:
                other.wait(timeout=5)
            except subprocess.TimeoutExpired:
                other.kill()
                other.wait(timeout=3)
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
        for fd in (ime_fd, supervisor_fd):
            if fd is not None:
                os.close(fd)
        if session:
            pids = [value for key, value in session.items() if key.endswith('_pid') and isinstance(value, int)]
            pids += [process.pid]+([other.pid] if other else [])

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
        ending_hashes = hashes()
        result['source_sha256_end'] = ending_hashes
        result['sources_unchanged'] = ending_hashes == result['source_sha256']
        result['reference_processes_unchanged'] = {str(pid): process_start(pid) for pid in (4011, 4870)} == references
        result['passed'] = (result.get('passed', False) and result['cleanup'] and result['sources_unchanged']
                            and result['reference_processes_unchanged'])
        run.mkdir(parents=True, exist_ok=True)
        save()
    print(json.dumps(dict(run=str(run), passed=result['passed'], checks=len(result['checks']),
                          inflight_proven=result['inflight_proven'], outcome=result.get('outcome'),
                          failed_check=result.get('failed_check'), cleanup=result['cleanup'])), flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
