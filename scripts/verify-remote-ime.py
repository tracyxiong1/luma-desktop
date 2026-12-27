#!/usr/bin/env python3
"""Real Fcitx in-flight keys/text across a core remote-input lease boundary.

One private run-session owns Qt, GTK, Fcitx, and Xvfb. Only Fcitx is stopped.
Protocol sends and its actual Wayland socket receive queue establish in-flight
input; replacement grab generations and exact fresh application text establish
recovery. This is not an exporter/gateway/browser end-to-end verification.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import time
import traceback

from capture import capture
from control_client import ControlClient
from validation import path_identity, unix_socket_inode
from validation_dock import activate_window

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


native = load('luma_remote_native_helpers', ROOT / 'scripts/verify-remote-input.py')
inflight = load('luma_ime_inflight_helpers', ROOT / 'scripts/verify-switcher-ime-inflight.py')
Input, digest, wait = native.Input, native.digest, native.wait
GRAB_KEY, VIRTUAL_KEY = inflight.GRAB_KEY, inflight.VIRTUAL_KEY
COMMIT = re.compile(r'-> zwp_input_method_v2@(\d+)\.commit_string\("(.*?)"\)')


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return {}


def identity(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()
        return {'pid': pid, 'start_ticks': fields[19], 'state': fields[0]}
    except FileNotFoundError:
        return None


def source_hashes():
    names = ['scripts/verify-remote-ime.py', 'scripts/verify-remote-input.py',
             'scripts/verify-switcher-ime-inflight.py', 'scripts/run-session.py', 'scripts/run-session.sh',
             'scripts/env.sh', 'scripts/launch-ime.py', 'scripts/application_model.py',
             'scripts/application_service.py', 'scripts/application_process.py', 'scripts/desktop_catalog.py',
             'scripts/control_client.py', 'scripts/display_lease.py', 'scripts/qt_runtime.py', 'scripts/capture.py',
             'scripts/validation.py', 'scripts/validation_dock.py',
             'scripts/remote_exporter.py', 'remote/input_state.py',
             'shell/main.py', 'shell/Probe.qml', 'shell/Shell.qml', 'tests/clients/gtk_probe.py',
             'Cargo.toml', 'Cargo.lock', 'dependencies/ime-host-packages.tsv', 'dependencies/smithay/source.json']
    paths = [ROOT / name for name in names]
    paths += sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs'))
    paths += sorted((ROOT / 'dependencies/smithay').glob('*.patch'))
    paths += sorted(p for p in (ROOT / 'dependencies/qt-wayland').iterdir() if p.is_file())
    return {str(path.relative_to(ROOT)): digest(path) for path in paths}


def qt_mapping(pid, expected):
    paths = {line.split(maxsplit=5)[-1] for line in Path(f'/proc/{pid}/maps').read_text().splitlines()
             if '/libQt6WaylandClient.so.' in line}
    assert paths and not any(path.endswith(' (deleted)') for path in paths), paths
    values = {path: digest(path) for path in paths}
    assert all(value == expected for value in values.values()), values
    return {'pid': pid, 'library_sha256': values}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--expected-compositor-sha256')
    parser.add_argument('--check-virtual-boundary', action='store_true',
                        help='check late Shift echoes across lease retirement before the new grab')
    args = parser.parse_args()
    run = (args.output_dir or ROOT / '.local/verification' /
           f'remote-ime-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}').resolve()
    if run.exists():
        raise FileExistsError(run)
    script_bytes = Path(__file__).read_bytes()
    source = os.urandom(16).hex()
    reference_display = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    reference_identities = [path_identity(path) for path in reference_display]
    result = {'scope': __doc__, 'command': ['.local/venv/bin/python', *os.sys.argv],
              'source_sha256': source_hashes(), 'source_epoch': source, 'checks': [], 'stages': [],
              'gpu_validation': False, 'gateway_validation': False, 'inflight_cases': [],
              'limitations': ['Private native Qt/GTK and pinned real Fcitx, US layout, one software output',
                              'No exporter, gateway, browser, or performance acceptance',
                              'Only a shifted Latin key pair and a queued Pinyin commit are exercised'],
              'reference_display': dict(zip(map(str, reference_display), reference_identities))}
    process = session = observer = owner = injection = None
    paused = False
    owned, pidfds, display_paths = {}, {}, {}
    owner_generation = 0
    lease = None
    stage_name = 'session startup'

    def save():
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')

    def event(name, **values):
        with (run / 'operations.jsonl').open('a') as log:
            log.write(json.dumps(dict(event=name, monotonic_ns=time.monotonic_ns(), **values), ensure_ascii=False) + '\n')

    def record(name, **values):
        result['checks'].append(dict(name=name, passed=True, **values)); save(); print(name, flush=True)

    def gather(pid):
        if pid not in pidfds and (found := identity(pid)):
            pidfds[pid] = os.pidfd_open(pid)
            owned[pid] = dict(found, command=Path(f'/proc/{pid}/cmdline').read_bytes().decode(errors='replace').rstrip('\0').split('\0'))
        try:
            children = Path(f'/proc/{pid}/task/{pid}/children').read_text().split()
        except FileNotFoundError:
            return
        for child in children:
            gather(int(child))

    def request(peer, command, **values):
        reply = peer.request(command, **values)
        event('control', command=command, values=values, reply=reply)
        return reply

    try:
        environment = dict(os.environ)
        for name in list(environment):
            if name == 'LUMA_QT_RUNTIME_PREFIX':
                continue
            if name.startswith(('LUMA_', 'DBUS_', 'AT_SPI_')) or name in ('DISPLAY', 'XAUTHORITY', 'WAYLAND_DISPLAY', 'SESSION_MANAGER'):
                environment.pop(name, None)
        environment.update(WAYLAND_DEBUG='server', LUMA_IME_WAYLAND_DEBUG='client')
        command = [str(ROOT / 'scripts/run-session.sh'), '--with-demo', '--with-gtk', '--with-ime',
                   '--remote-input-source', source, '--output-dir', str(run)]
        result['session_command'] = command
        process = subprocess.Popen(command, env=environment, cwd=ROOT, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        def ready():
            # run-session must create this directory itself. Preserve the bytes
            # captured before launch as soon as it exists, including failed runs.
            if run.is_dir() and not (run / 'verification-script.py').exists():
                (run / 'verification-script.py').write_bytes(script_bytes)
            if process.poll() is not None:
                raise RuntimeError('Session exited before manifest: ' + process.communicate()[0].decode(errors='replace'))
            return (run / 'session.json').exists()
        wait(ready, 'private Fcitx session manifest', 40)
        session = read_json(run / 'session.json')
        assert session['display'] != ':1'
        gather(process.pid)
        assert session['ime_pid'] in pidfds, 'Only the private, supervisor-owned Fcitx is eligible for suspension'
        result['session'] = {name: session[name] for name in ('session_pid', 'display', 'runtime', 'compositor_pid',
                             'shell_pid', 'demo_pid', 'gtk_pid', 'ime_pid', 'ime_versions', 'qt_build')}
        result['running_core_sha256'] = digest(f"/proc/{session['compositor_pid']}/exe")
        result['running_ime_sha256'] = digest(f"/proc/{session['ime_pid']}/exe")
        assert result['running_core_sha256'] == session['compositor_build']['sha256']
        if args.expected_compositor_sha256:
            assert result['running_core_sha256'] == args.expected_compositor_sha256
        result['qt_mappings'] = [qt_mapping(session[name], session['qt_build']['library_sha256']) for name in ('shell_pid', 'demo_pid')]
        number = session['display'][1:]
        for path in (Path('/tmp/.X11-unix/X' + number), Path('/tmp/.X' + number + '-lock')):
            info = path.stat(); display_paths[path] = (info.st_dev, info.st_ino, info.st_uid)
        host_environment = dict(environment, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])
        injection = Input(session['display'], session['xauthority'], event)
        injection.focus(session['host_window'])
        assert injection.code('F23') == 201
        observer, owner = ControlClient(session['runtime']), ControlClient(session['runtime'])
        state = lambda: observer.state()['state']
        metrics = lambda: observer.request('metrics')
        remote = lambda: observer.request('remote_input_status')['remote_input']
        clients = lambda: {'qt': read_json(run / 'qt-ime.json'), 'gtk': read_json(run / 'gtk-state.json')}
        def window(kind):
            pid = session['demo_pid' if kind == 'qt' else 'gtk_pid']
            return next((w for w in state()['windows'] if w['pid'] == pid and w['mapped'] and w['buffer']), None)
        wait(lambda: window('qt') and window('gtk') and (run / 'gtk-geometry.json').exists(), 'both real application windows')
        initial = remote()
        assert initial['phase'] == 'fenced' and not initial['allows_input'] and initial['terminal_count'] == 0
        assert initial['source_epoch'] == source == session['remote_input_source']
        assert initial['supervisor_required'] and initial['supervisor_pid'] == session['session_pid']
        registration = request(owner, 'register_remote_owner', source_epoch=source)
        assert registration['status'] == 'accepted'
        owner_generation = registration['remote_input']['owner_generation']

        def acquire(previous, name):
            nonlocal lease
            reply = request(owner, 'remote_input_acquire', source_epoch=source, owner_generation=owner_generation,
                            previous_terminal=previous, browser_lease=name)
            assert reply['status'] == 'accepted' and reply['remote_input']['phase'] == 'active'
            lease = reply['remote_input']
            assert lease['expected_terminal'] == previous + 1
            return lease

        def retire():
            reply = request(owner, 'remote_input_begin_retire', source_epoch=source, owner_generation=owner_generation,
                            lease_generation=lease['lease_generation'], browser_lease=lease['browser_lease'])
            assert reply['status'] == 'accepted' and reply['remote_input']['phase'] == 'draining'
            return reply

        def terminal():
            injection.raw_key(201, True); injection.raw_key(201, False)
            return wait(lambda: (value if (value := remote())['phase'] == 'fenced' and
                                value['terminal_count'] == lease['expected_terminal'] else None), 'core terminal checkpoint')

        def ime_ready(newer_than=None):
            value = metrics(); gate = value['ime_gate']
            return value if (state()['input_method_keyboard_grabbed'] and gate['pending_keys'] == 0 and
                             gate['grab_generation'] >= gate['required_grab_generation'] and
                             (newer_than is None or gate['grab_generation'] > newer_than)) else None

        def clean():
            def check():
                value = metrics(); gate, system, mods = value['ime_gate'], value['system_keys'], value['keyboard_modifiers']
                names = ('keyboard_pressed_count', 'keyboard_forwarded_pressed_count', 'pointer_buttons_pressed', 'pointer_internal_pressed_count')
                return value if (not any(value[name] for name in names) and not value['pointer_grabbed'] and
                                 not gate['pending_keys'] and not gate['suppressed_keys'] and
                                 not any(system[name] for name in ('physical_keys', 'consumed_keys', 'pending_prefix', 'gesture', 'passthrough')) and
                                 not any(mods[name] for name in ('ctrl', 'alt', 'shift', 'logo', 'caps_lock', 'num_lock')) and
                                 not any(mods['serialized'].values())) else None
            return wait(check, 'neutral core key/pointer/IME state')

        def chord(modifier, key):
            injection.key(modifier, True); injection.key(key); injection.key(modifier, False)

        def type_text(text):
            for character in text:
                assert character.isascii() and character.isalpha()
                injection.key(character)

        def dock_input(*values):
            subprocess.run(['xdotool', *map(str, values)], env=host_environment,
                           check=True, capture_output=True, timeout=5)

        def activate(kind):
            target = window(kind)
            if not target['active']:
                event('dock_activation', **activate_window(observer, run, target['id'], dock_input))
                target = window(kind)
            if kind == 'gtk':
                box = read_json(run / 'gtk-geometry.json')['entry']
                x = target['x'] - target['geometry_offset']['x'] + box[0] + box[2] // 2
                y = target['y'] - target['geometry_offset']['y'] + box[1] + box[3] // 2
            else:
                x, y = target['x'] + 100, target['y'] + 180
            injection.motion(x, y); injection.button()
            if kind == 'qt':
                wait(lambda: clients()['qt'].get('focused'), 'actual Qt editor focus')

        # The read-only mode query is explicitly restricted to this session bus.
        bus_environment = dict(host_environment, DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
                               XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'])
        def mode():
            reply = subprocess.check_output(['/usr/bin/fcitx5-remote'], env=bus_environment, text=True, timeout=3).strip()
            assert reply in ('1', '2'), reply
            return int(reply)

        def select_mode(chinese):
            desired = 2 if chinese else 1
            before = mode()
            if before != desired:
                chord('Control_L', 'space')
                wait(lambda: mode() == desired, 'actual Ctrl+Space selects requested mode')
            wait(lambda: ime_ready(), 'mode input-method readiness')
            event('ime_mode', before=before, after=desired)

        def latin(kind, text):
            select_mode(False)
            before = clients()[kind]['text']
            chord('Control_L', 'End')
            type_text(text)
            wait(lambda: clients()[kind]['text'] == before + text and not clients()[kind].get('preedit'),
                 kind + ' exact fresh Latin text')
            clean()
            return before + text

        def pinyin(kind, label):
            select_mode(True)
            before = clients()[kind]['text']
            type_text('nihao')
            wait(lambda: clients()[kind].get('preedit', '').replace(' ', '') == 'nihao', kind + ' real Pinyin preedit')
            observed = clients()[kind]
            injection.key('space')
            wait(lambda: clients()[kind]['text'] == before + '你好' and not clients()[kind].get('preedit'),
                 kind + ' exact Chinese commit')
            latin(kind, 'v')
            record(label, preedit=observed, final=clients()[kind], metrics=clean())

        def ime_socket():
            output = subprocess.check_output(['ss', '-xnpH'], text=True, timeout=5)
            server = str(Path(session['runtime']) / session['wayland_display'])
            own = [line for line in output.splitlines() if any(f'pid={pid},' in line for pid in (session['ime_pid'], session['compositor_pid']))]
            server_inodes = {unix_socket_inode(fields[5]) for line in own if len(fields := line.split()) >= 8 and
                             fields[4] == server and f'pid={session["compositor_pid"]},' in line}
            rows = []
            for line in own:
                fields = line.split()
                if len(fields) >= 8 and f'pid={session["ime_pid"]},' in line and (fields[6] == server or unix_socket_inode(fields[7]) in server_inodes):
                    fd = int(re.search(r'pid=' + str(session['ime_pid']) + r',fd=(\d+)', line)[1])
                    inode = unix_socket_inode(fields[5])
                    assert os.readlink(f'/proc/{session["ime_pid"]}/fd/{fd}') == f'socket:[{inode}]'
                    rows.append({'recv_queue': int(fields[2]), 'send_queue': int(fields[3]), 'fd': fd,
                                 'inode': inode, 'peer_inode': unix_socket_inode(fields[7]), 'ss': line.strip()})
            assert len(rows) == 1, own
            return rows[0]

        def stage(name):
            value = {'name': name, 'time_ns': time.monotonic_ns(), 'state': state(), 'metrics': metrics(),
                     'clients': clients(), 'ime_socket': ime_socket(), 'ime_process': identity(session['ime_pid']),
                     'core_log_offset': (run / 'compositor.log').stat().st_size,
                     'ime_log_offset': (run / 'ime.log').stat().st_size}
            result['stages'].append(value); save(); return value

        acquire(0, 'initial-native-ime')
        record('session starts fenced and an authenticated owner explicitly acquires the first lease', initial=initial, lease=lease)
        for kind in ('qt', 'gtk'):
            activate(kind); wait(lambda: ime_ready(), kind + ' initial real grab')
            latin(kind, kind)
            pinyin(kind, kind + ' acquired lease supports real Chinese preedit/commit and Latin')

        for kind, origin, destination in [('shift', 'qt', 'gtk'), ('commit', 'gtk', 'qt')]:
            stage_name = kind + ' in-flight input'
            activate(origin); wait(lambda: ime_ready(), origin + ' pre-fault grab')
            select_mode(kind == 'commit')
            before = clients()
            assert all(not value.get('preedit') for value in before.values())
            clean()
            wait(lambda: ime_socket()['recv_queue'] == 0, 'Fcitx private Wayland receive queue drained')
            signal.pidfd_send_signal(pidfds[session['ime_pid']], signal.SIGSTOP); paused = True
            wait(lambda: identity(session['ime_pid'])['state'] == 'T', 'only private Fcitx stopped')
            stopped = stage(kind + '-stopped')
            assert stopped['ime_socket']['recv_queue'] == 0
            expected = []
            if kind == 'shift':
                expected.append((injection.key('Shift_L', True), 1))
                x = injection.key('x'); expected += [(x, 1), (x, 0)]
            else:
                for key in ['n', 'i', 'h', 'a', 'o', 'space']:
                    code = injection.key(key); expected += [(code, 1), (code, 0)]
            def sent():
                text = inflight.tail(run / 'compositor.log', stopped['core_log_offset'])
                rows = [{'grab': int(match[1]), 'serial': int(match[2]), 'time': int(match[3]),
                         'key': int(match[4]), 'state': int(match[5]), 'line': match[0]} for match in GRAB_KEY.finditer(text)]
                return rows if [(row['key'], row['state']) for row in rows] == expected else None
            sent_rows = wait(sent, kind + ' exact keys sent to stopped Fcitx grab')
            wait(lambda: ime_socket()['recv_queue'] > 0, 'actual stopped Fcitx socket has key bytes')
            queued = stage(kind + '-inflight-proven')
            assert queued['metrics']['ime_gate']['pending_keys'] == 0
            assert queued['ime_log_offset'] == stopped['ime_log_offset']
            assert queued['ime_process']['state'] == 'T'
            assert {k: v['text'] for k, v in queued['clients'].items()} == {k: v['text'] for k, v in before.items()}
            evidence = {'case': kind, 'origin': origin, 'destination': destination, 'grab_events': sent_rows,
                        'recv_before': stopped['ime_socket'], 'recv_after': queued['ime_socket']}
            result['inflight_cases'].append(evidence)
            record(kind + ' keys reached the frozen real Fcitx socket while Luma pending stayed empty', **evidence)

            old_grab = queued['metrics']['ime_gate']['grab_generation']
            if args.check_virtual_boundary and kind == 'shift':
                # The physical Shift release comes after retirement, outside the old grab.
                modifiers = inflight.grab_modifiers(inflight.tail(run / 'compositor.log', stopped['core_log_offset']))
                assert [m['depressed'] for m in modifiers] == [1], modifiers
            retire_offset = (run / 'compositor.log').stat().st_size
            reply = retire(); clean()
            def focus_withdrawn():
                current = state()
                protocol = inflight.tail(run / 'compositor.log', retire_offset)
                leaves = re.findall(r'-> wl_keyboard@\d+\.leave\([^\n]*', protocol)
                deactivations = re.findall(r'-> zwp_input_method_v2@\d+\.deactivate\([^\n]*', protocol)
                return {'keyboard_leave': leaves, 'ime_deactivate': deactivations,
                        'remote_grab_resource_exists': current['input_method_keyboard_grabbed']} if (
                    not any(window['active'] for window in current['windows']) and
                    not clients()['qt'].get('focused') and leaves and deactivations) else None
            # The stopped Fcitx still owns its protocol grab resource. The real
            # seat focus, leave/deactivate messages and neutral state are the
            # retirement contract; remote object destruction requires resume.
            withdrawn = wait(focus_withdrawn, 'retirement withdraws seat focus and sends IME deactivation')
            retired = stage(kind + '-retired')
            assert retired['ime_process']['state'] == 'T'
            if kind == 'shift':
                injection.key('Shift_L', False)
            fenced = terminal()
            record(kind + ' retirement withdraws focus and clears held state before same-connection F23 terminal',
                   reply=reply, focus_evidence=withdrawn, remote_input=fenced, metrics=retired['metrics'])
            acquire(fenced['terminal_count'], 'after-' + kind)
            activate(destination)
            pending = wait(lambda: (value if (value := metrics())['ime_gate']['required_grab_generation'] >
                                    value['ime_gate']['grab_generation'] else None), 'replacement focus requires newer Fcitx grab')
            before_resume = stage(kind + '-before-resume')
            assert before_resume['ime_process']['state'] == 'T'
            assert before_resume['ime_log_offset'] == stopped['ime_log_offset']
            assert {k: v['text'] for k, v in before_resume['clients'].items()} == {k: v['text'] for k, v in before.items()}
            stage_name = kind + ' resume and late-input exclusion'
            signal.pidfd_send_signal(pidfds[session['ime_pid']], signal.SIGCONT); paused = False
            event('fcitx_resumed', case=kind, pid=session['ime_pid'])
            def returned():
                text = inflight.tail(run / 'ime.log', stopped['ime_log_offset'])
                if kind == 'shift':
                    rows = [{'time': int(m[2]), 'key': int(m[3]), 'state': int(m[4]), 'line': m[0]}
                            for m in VIRTUAL_KEY.finditer(text) if int(m[3]) == 45]
                    expected_rows = [(row['time'], row['key'], row['state']) for row in sent_rows if row['key'] == 45]
                    return rows if [(row['time'], row['key'], row['state']) for row in rows] == expected_rows else None
                rows = [{'object': int(m[1]), 'text': m[2], 'line': m[0]} for m in COMMIT.finditer(text)]
                return rows if any(row['text'] == '你好' for row in rows) else None
            late = wait(returned, kind + ' old input actually returned from resumed Fcitx')
            ready_metrics = wait(lambda: ime_ready(old_grab), 'replacement grab generation after actual Fcitx resume')
            counter = 'virtual_keys_blocked' if kind == 'shift' else 'remote_text_blocked'
            assert ready_metrics['ime_gate']['counters'][counter] > queued['metrics']['ime_gate']['counters'][counter]
            resumed = stage(kind + '-new-grab-ready')
            assert {k: v['text'] for k, v in resumed['clients'].items()} == {k: v['text'] for k, v in before.items()}
            assert all(not v.get('preedit') for v in resumed['clients'].values())
            core_trace = inflight.tail(run / 'compositor.log', stopped['core_log_offset'])
            (run / (kind + '-core-inflight.log')).write_text(core_trace)
            (run / (kind + '-ime-resumed.log')).write_text(inflight.tail(run / 'ime.log', stopped['ime_log_offset']))
            if args.check_virtual_boundary and kind == 'shift':
                result['virtual_boundary'] = inflight.virtual_boundary(
                    core_trace, sent_rows, modifiers, before_resume, resumed)
            fresh = latin(destination, 'fresh')
            assert fresh == before[destination]['text'] + 'fresh'
            assert clients()[origin]['text'] == before[origin]['text'] and not clients()[origin].get('preedit')
            record(kind + ' late Fcitx output is fenced; new grab accepts exact fresh text across toolkit focus',
                   old_output=late, pending_new_grab=pending['ime_gate'], ready=ready_metrics['ime_gate'],
                   clients=clients(), metrics=clean())
            pinyin(destination, kind + ' recovery preserves real Chinese and Latin input')
            capture(session['display'], session['xauthority'], run / (kind + '-recovered.png'), session['host_window'])

        retire(); final = terminal(); clean()
        assert injection.held() == []
        record('final lease ends fenced with no held host, seat or IME keys', remote_input=final, metrics=metrics())
        result['passed'] = True
    except BaseException:
        result.update(passed=False, failed_stage=stage_name, error=traceback.format_exc())
        print(result['error'], flush=True)
        if observer:
            try:
                result['failure_state'] = observer.state()['state']; result['failure_metrics'] = observer.request('metrics')
                result['failure_clients'] = clients()
            except Exception as error:
                result['failure_snapshot_error'] = repr(error)
        if session:
            try:
                capture(session['display'], session['xauthority'], run / 'failure.png', session['host_window'])
            except Exception as error:
                result['capture_error'] = repr(error)
    finally:
        run.mkdir(parents=True, exist_ok=True)
        if not (run / 'verification-script.py').exists():
            (run / 'verification-script.py').write_bytes(script_bytes)
        if paused and session:
            try:
                signal.pidfd_send_signal(pidfds[session['ime_pid']], signal.SIGCONT)
            except ProcessLookupError:
                pass
        if injection:
            injection.close()
        for peer in (owner, observer):
            if peer:
                peer.close()
        if process and process.poll() is None:
            gather(process.pid)
            if session:
                signal.pidfd_send_signal(pidfds[session['session_pid']], signal.SIGTERM)
            else:
                process.terminate()
        if process:
            try:
                output, _ = process.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill(); output, _ = process.communicate(timeout=3)
                result['supervisor_forced'] = True
            run.mkdir(parents=True, exist_ok=True)
            (run / 'supervisor.log').write_bytes(output)
        forced = []
        for pid, fd in pidfds.items():
            if not select.select([fd], [], [], 0)[0]:
                forced.append(pid); signal.pidfd_send_signal(fd, signal.SIGTERM)
        deadline = time.monotonic() + 3
        while any(not select.select([fd], [], [], 0)[0] for fd in pidfds.values()) and time.monotonic() < deadline:
            time.sleep(.02)
        for pid, fd in pidfds.items():
            if not select.select([fd], [], [], 0)[0]:
                signal.pidfd_send_signal(fd, signal.SIGKILL); select.select([fd], [], [], 2)
        remaining = [pid for pid, fd in pidfds.items() if not select.select([fd], [], [], 0)[0]]
        for fd in pidfds.values():
            os.close(fd)
        result['owned_processes'] = list(owned.values())
        result['cleanup'] = {'supervisor_exit': process.returncode if process else None, 'forced_processes': forced,
                             'remaining_processes': remaining,
                             'runtime_removed': not session or not Path(session['runtime']).exists(),
                             'display_paths_removed': all(not path.exists() for path in display_paths)}
        result['source_sha256_end'] = source_hashes()
        result['sources_unchanged'] = result['source_sha256'] == result['source_sha256_end']
        result['reference_display_unchanged'] = reference_identities == [
            path_identity(path) for path in reference_display]
        if session:
            result['core_artifact_unchanged'] = digest(ROOT / 'target/debug/luma-compositor') == result.get('running_core_sha256')
            mappings = result.get('qt_mappings', [])
            result['qt_library_unchanged'] = bool(mappings) and all(
                digest(path) == expected for mapping in mappings
                for path, expected in mapping['library_sha256'].items())
        result['passed'] = (result.get('passed', False) and result['sources_unchanged'] and result['reference_display_unchanged']
                            and result.get('core_artifact_unchanged', False) and result.get('qt_library_unchanged', False)
                            and not remaining and result['cleanup']['runtime_removed'] and result['cleanup']['display_paths_removed'])
        save()
        print(json.dumps({'directory': str(run), 'passed': result['passed'], 'checks': len(result['checks']),
                          'inflight_cases': len(result['inflight_cases']), 'sources_unchanged': result['sources_unchanged'],
                          'cleanup': result['cleanup']}, indent=2))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
